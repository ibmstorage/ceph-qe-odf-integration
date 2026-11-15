#!/usr/bin/env python3
"""
RGW Test Suite Runner

Runs all test_rgw_*.py tests and generates a comprehensive test report.
Supports parallel execution, detailed logging, and HTML/JSON report generation.

Usage:
    ./run_rgw_test_suite.py --endpoint-url https://rgw.example.com --access-key KEY --secret-key SECRET
    ./run_rgw_test_suite.py --config config.json --parallel --html-report report.html
"""

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "tests"))
from oc_utils import configure_kubeconfig, oc_cmd

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)


class TestResult:
    """Container for individual test results."""

    def __init__(self, test_name, script_path):
        self.test_name = test_name
        self.script_path = script_path
        self.start_time = None
        self.end_time = None
        self.duration = 0
        self.exit_code = None
        self.stdout = ""
        self.stderr = ""
        self.passed = False
        self.error_message = ""
        self.test_stats = {}

    def mark_started(self):
        """Mark test as started."""
        self.start_time = time.time()

    def mark_completed(self, exit_code, stdout, stderr):
        """Mark test as completed with results."""
        self.end_time = time.time()
        self.duration = self.end_time - self.start_time
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.passed = exit_code == 0
        self._parse_test_output()

    def _parse_test_output(self):
        """Parse test output for statistics."""
        output = self.stdout + self.stderr
        lines = output.split("\n")

        # Track different test result indicators
        test_pass_count = 0
        test_fail_count = 0

        for line in lines:
            # Look for test summary lines (various formats)
            if "Total tests:" in line or "Total:" in line or "Total operations:" in line:
                try:
                    # Extract number after colon
                    value = line.split(":")[-1].strip()
                    # Handle cases like "Total: 15" or "Total tests: 15"
                    self.test_stats["total"] = int(value)
                except (ValueError, IndexError):
                    pass

            elif "Passed:" in line or line.strip().startswith("Passed:"):
                try:
                    value = line.split(":")[-1].strip()
                    self.test_stats["passed"] = int(value)
                except (ValueError, IndexError):
                    pass

            elif "Failed:" in line or line.strip().startswith("Failed:"):
                try:
                    value = line.split(":")[-1].strip()
                    self.test_stats["failed"] = int(value)
                except (ValueError, IndexError):
                    pass

            elif "Success rate:" in line or "Success Rate:" in line:
                try:
                    self.test_stats["success_rate"] = line.split(":")[-1].strip()
                except (ValueError, IndexError):
                    pass

            # Count individual test results (✓ PASS, ✗ FAIL, TEST PASSED, TEST FAILED)
            elif "✓ TEST PASSED" in line or "TEST PASSED:" in line:
                test_pass_count += 1
            elif "✗ TEST FAILED" in line or "TEST FAILED:" in line:
                test_fail_count += 1
                if not self.error_message:
                    self.error_message = line.strip()

            # Capture first error message
            elif ("ERROR" in line or "Error:" in line or "FAILED" in line) and not self.error_message:
                # Avoid capturing log level indicators
                if not line.strip().startswith("ERROR") or ":" in line[6:]:
                    self.error_message = line.strip()

        # If we counted individual test results but don't have summary stats, use the counts
        if test_pass_count > 0 or test_fail_count > 0:
            if "total" not in self.test_stats:
                self.test_stats["total"] = test_pass_count + test_fail_count
            if "passed" not in self.test_stats:
                self.test_stats["passed"] = test_pass_count
            if "failed" not in self.test_stats:
                self.test_stats["failed"] = test_fail_count

        # Calculate success rate if we have the data but it wasn't in output
        if "success_rate" not in self.test_stats and "total" in self.test_stats and self.test_stats["total"] > 0:
            passed = self.test_stats.get("passed", 0)
            total = self.test_stats["total"]
            self.test_stats["success_rate"] = f"{(passed / total * 100):.1f}%"

    def to_dict(self):
        """Convert to dictionary for JSON serialization."""
        return {
            "test_name": self.test_name,
            "script_path": str(self.script_path),
            "start_time": datetime.fromtimestamp(self.start_time).isoformat() if self.start_time else None,
            "end_time": datetime.fromtimestamp(self.end_time).isoformat() if self.end_time else None,
            "duration_seconds": round(self.duration, 2),
            "exit_code": self.exit_code,
            "passed": self.passed,
            "error_message": self.error_message,
            "test_stats": self.test_stats,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


class TestSuiteRunner:
    """Main test suite runner."""

    def __init__(self, config):
        self.config = config
        self.results = []
        self.start_time = None
        self.end_time = None
        root = Path(__file__).parent
        legacy = root / "legacy"
        self.script_dir = legacy if legacy.is_dir() else root / "tests"
        log.info(self.script_dir)

    def discover_tests(self):
        """Discover all test_rgw_*.py and rgw operation scripts."""
        # Find standard test_rgw_*.py scripts
        test_scripts = sorted(self.script_dir.glob("test_rgw_*.py"))

        # Add additional RGW operation scripts
        additional_scripts = [
            "rgw_account_operations.py",
            "rgw_versioned_operations.py",
            "rgw_operations.py"
        ]

        for script_name in additional_scripts:
            script_path = self.script_dir / script_name
            if script_path.exists():
                test_scripts.append(script_path)

        # Sort all scripts
        test_scripts = sorted(test_scripts, key=lambda p: p.name)

        # Filter tests if specific tests are requested
        if self.config.get("tests"):
            requested = set(self.config["tests"])
            test_scripts = [
                script for script in test_scripts
                if script.stem in requested or script.name in requested
            ]

        log.info(f"Discovered {len(test_scripts)} test scripts:")
        for script in test_scripts:
            log.info(f"  - {script.name}")

        return test_scripts

    def build_test_command(self, script_path):
        """Build command to run a test script."""
        cmd = [sys.executable, str(script_path)]
        script_name = script_path.name

        # Check if use_ocp mode is enabled (runs ALL tests on OCP)
        use_ocp = self.config.get("use_ocp", False)

        # Check if this is an OCP-focused script
        is_ocp_script = script_name in [
            "rgw_account_operations.py",
            "rgw_versioned_operations.py",
            "rgw_operations.py",
            "test_rgw_bucket_policy.py",
            "test_rgw_account_iam_policies.py",
            "test_rgw_object_lock.py"
        ]

        # Handle OCP-specific scripts differently
        if is_ocp_script:
            return self._build_ocp_test_command(script_path)

        # If use_ocp is enabled, run standard tests on OCP
        if use_ocp:
            return self._build_ocp_standard_test_command(script_path)

        # Standard test_rgw_*.py scripts (non-OCP mode)
        # Add common arguments
        if self.config.get("endpoint_url"):
            cmd.extend(["--endpoint-url", self.config["endpoint_url"]])

        if self.config.get("access_key"):
            cmd.extend(["--access-key", self.config["access_key"]])

        if self.config.get("secret_key"):
            cmd.extend(["--secret-key", self.config["secret_key"]])

        if self.config.get("region"):
            cmd.extend(["--region", self.config["region"]])

        if self.config.get("no_verify_ssl"):
            cmd.append("--no-verify-ssl")

        if self.config.get("log_level"):
            cmd.extend(["--log-level", self.config["log_level"]])

        # Add cleanup flag
        if self.config.get("no_cleanup"):
            cmd.append("--no-cleanup")
        elif self.config.get("cleanup", True):
            if "--cleanup" in self._get_script_args(script_path):
                cmd.append("--cleanup")

        # Add bucket name prefix for isolation
        if "--bucket-name" in self._get_script_args(script_path):
            bucket_prefix = self.config.get("bucket_prefix", "test")
            test_name = script_path.stem.replace("test_rgw_", "").replace("rgw_", "")
            cmd.extend(["--bucket-name", self._bucket_name(bucket_prefix, test_name)])

        self._extend_rgw_admin_args(cmd, script_path)
        log.info(cmd)

        return cmd

    def _extend_rgw_admin_args(self, cmd, script_path):
        """Append RGW zone/realm flags when configured and supported by the script."""
        help_text = self._get_script_args(script_path)
        if self.config.get("rgw_zonegroup") and "--rgw-zonegroup" in help_text:
            cmd.extend(["--rgw-zonegroup", self.config["rgw_zonegroup"]])
        if self.config.get("rgw_zone") and "--rgw-zone" in help_text:
            cmd.extend(["--rgw-zone", self.config["rgw_zone"]])
        if self.config.get("rgw_realm") and "--rgw-realm" in help_text:
            cmd.extend(["--rgw-realm", self.config["rgw_realm"]])
        if self.config.get("kubeconfig") and "--kubeconfig" in help_text:
            cmd.extend(["--kubeconfig", self.config["kubeconfig"]])

    def _build_ocp_test_command(self, script_path):
        """Build command for OCP-focused scripts (rgw_account_operations.py, rgw_versioned_operations.py)."""
        # All children share the same mode, endpoint, credential and site handling.
        cmd = self._build_ocp_standard_test_command(script_path)
        supported = set(re.findall(r"--[a-zA-Z0-9][a-zA-Z0-9-]*", self._get_script_args(script_path)))
        for name in ("account_name", "num_users", "num_buckets", "pod_name", "version_count"):
            option = "--" + name.replace("_", "-")
            value = self.config.get(name)
            if option in supported and value is not None:
                cmd.extend([option, str(value)])
        return cmd

    def _build_ocp_standard_test_command(self, script_path):
        """
        Build command for standard test_rgw_*.py scripts to run on OCP.

        This method is used when use_ocp=True is set, which runs ALL tests
        on OCP by auto-discovering RGW endpoint and creating users via radosgw-admin.
        """
        cmd = [sys.executable, str(script_path)]
        script_name = script_path.name

        log.info(f"Building OCP command for standard test: {script_name}")

        # Match complete option names: --namespace must not match --ocp-namespace.
        script_args = set(re.findall(r"--[a-zA-Z0-9][a-zA-Z0-9-]*", self._get_script_args(script_path)))
        has_credentials = all(self.config.get(name) for name in
                              ("endpoint_url", "access_key", "secret_key"))
        native_ocp = "--ocp-mode" in script_args and (
            self.config.get("use_ocp") or self.config.get("ocp_mode") or not has_credentials
        )
        if native_ocp:
            cmd.append("--ocp-mode")
            namespace_flag = next(
                (flag for flag in ("--namespace", "--ocp-namespace") if flag in script_args), None
            )
            if namespace_flag and self.config.get("namespace"):
                cmd.extend([namespace_flag, self.config["namespace"]])
            # Native scripts need a user even when credentials were discovered centrally.
            if "--create-user" in script_args:
                cmd.append("--create-user")

        values = {
            "--access-key": self.config.get("ocp_access_key") or self.config.get("access_key"),
            "--secret-key": self.config.get("ocp_secret_key") or self.config.get("secret_key"),
            "--region": self.config.get("region"),
            "--log-level": self.config.get("log_level"),
        }
        endpoint = self.config.get("ocp_rgw_endpoint") or self.config.get("endpoint_url")
        endpoint_flag = next(
            (flag for flag in ("--endpoint-url", "--rgw-endpoint") if flag in script_args), None
        )
        if endpoint_flag and endpoint:
            values[endpoint_flag] = endpoint
        for flag, value in values.items():
            if flag in script_args and value:
                cmd.extend([flag, value])
        if self.config.get("no_verify_ssl") and "--no-verify-ssl" in script_args:
            cmd.append("--no-verify-ssl")
        if self.config.get("no_cleanup") and "--no-cleanup" in script_args:
            cmd.append("--no-cleanup")
        elif self.config.get("cleanup", True) and "--cleanup" in script_args:
            cmd.append("--cleanup")

        # Add bucket name prefix for isolation
        if "--bucket-name" in script_args:
            bucket_prefix = self.config.get("bucket_prefix", "test-ocp")
            test_name = script_path.stem.replace("test_rgw_", "")
            cmd.extend(["--bucket-name", self._bucket_name(bucket_prefix, test_name)])

        self._extend_rgw_admin_args(cmd, script_path)
        return cmd

    @staticmethod
    def _bucket_name(prefix, test_name):
        # Keep generated names DNS compatible, including user-supplied prefixes.
        raw = f"{prefix}-{test_name}-bucket"
        name = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
        if name.startswith(("xn--", "sthree-", "amzn-s3-demo-")):
            name = "interop-" + name
        if len(name) > 63:
            digest = hashlib.sha256(raw.encode()).hexdigest()[:8]
            name = name[:54].rstrip("-") + "-" + digest
        return name

    @staticmethod
    def _child_env():
        # Invoking a venv Python directly does not activate its console scripts.
        env = os.environ.copy()
        bin_dir = str(Path(sys.executable).absolute().parent)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        return env

    def _get_script_args(self, script_path):
        """Get supported arguments from a script by running it with --help."""
        try:
            result = subprocess.run(
                [sys.executable, str(script_path), "--help"],
                capture_output=True,
                text=True,
                timeout=10,
                env=self._child_env(),
            )
            return result.stdout
        except Exception:
            return ""

    def _discover_site_config(self, toolbox_pod, namespace):
        """Resolve missing site options before creating any suite or child users."""
        endpoint = self.config.get("endpoint_url", "")
        for kind, key in (("realm", "realms"), ("zonegroup", "zonegroups"), ("zone", "zones")):
            if self.config.get(f"rgw_{kind}"):
                continue
            result = subprocess.run(
                oc_cmd("exec", "-n", namespace, toolbox_pod, "--",
                       "radosgw-admin", kind, "list"),
                capture_output=True, text=True, check=True, timeout=60,
            )
            names = json.loads(result.stdout).get(key) or []
            # Prefer the site named by the selected endpoint. Do not guess between stores.
            matches = [name for name in names if name in endpoint]
            candidates = matches or [name for name in names if name not in {"default", "ocs-rgw"}] or names
            if len(candidates) > 1:
                raise ValueError(f"Ambiguous RGW {kind}: {candidates}; specify --rgw-{kind}")
            if candidates:
                self.config[f"rgw_{kind}"] = candidates[0]
            elif kind != "realm":
                raise ValueError(f"No RGW {kind} discovered; specify --rgw-{kind}")

    def discover_ocp_rgw(self):
        """
        Auto-discover RGW endpoint and create test user on OCP.

        This is called when use_ocp=True to setup credentials for all tests.
        """
        log.info("Auto-discovering RGW on OCP...")

        namespace = self.config.get("namespace", "openshift-storage")

        try:
            # Try to get RGW route
            result = subprocess.run(
                oc_cmd("get", "route", "-n", namespace, "-o", "json"),
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode == 0:
                import json
                routes = json.loads(result.stdout)

                # Find RGW route
                for item in routes.get("items", []):
                    route_name = item.get("metadata", {}).get("name", "")
                    if any(word in (route_name + " " + item.get("spec", {}).get("to", {}).get("name", "")).lower()
                           for word in ("rgw", "cephobjectstore", "objectstore")):
                        host = item.get("spec", {}).get("host", "")
                        if host:
                            scheme = "https" if item.get("spec", {}).get("tls") else "http"
                            endpoint_url = self.config.get("endpoint_url") or f"{scheme}://{host}"
                            log.info(f"Discovered RGW endpoint: {endpoint_url}")
                            self.config["ocp_rgw_endpoint"] = endpoint_url
                            self.config["endpoint_url"] = endpoint_url
                            break

            if not self.config.get("endpoint_url"):
                raise ValueError("No RGW endpoint discovered; specify --endpoint-url")

            # Create test user via radosgw-admin
            log.info("Creating test user via radosgw-admin...")
            user_id = f"test-user-{int(time.time())}"

            # Find ceph-tools pod
            result = subprocess.run(
                oc_cmd(
                    "get", "pods", "-n", namespace, "-l", "app=rook-ceph-tools",
                    "-o", "jsonpath={.items[0].metadata.name}"
                ),
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode == 0 and result.stdout.strip():
                toolbox_pod = result.stdout.strip()
                log.info(f"Found toolbox pod: {toolbox_pod}")

                self._discover_site_config(toolbox_pod, namespace)

                # Create RGW user
                create_user_cmd = oc_cmd(
                    "exec", "-n", namespace, toolbox_pod, "--",
                    "radosgw-admin", "user", "create",
                    "--uid", user_id,
                    "--display-name", "Test Suite User",
                    "--access-key", f"test-{user_id}",
                    "--secret-key", f"secret-{user_id}"
                )

                for option in ("realm", "zonegroup", "zone"):
                    value = self.config.get(f"rgw_{option}")
                    if value:
                        create_user_cmd.extend([f"--rgw-{option}", value])

                result = subprocess.run(
                    create_user_cmd,
                    capture_output=True,
                    text=True,
                    timeout=60
                )

                if result.returncode == 0:
                    # Parse user info from output
                    import json
                    user_info = json.loads(result.stdout)

                    # Get keys
                    if user_info.get("keys"):
                        access_key = user_info["keys"][0]["access_key"]
                        secret_key = user_info["keys"][0]["secret_key"]

                        log.info(f"Created test user: {user_id}")
                        log.info(f"  Access Key: {access_key}")

                        self.config["ocp_access_key"] = access_key
                        self.config["ocp_secret_key"] = secret_key
                        self.config["access_key"] = access_key
                        self.config["secret_key"] = secret_key

                        return True
                else:
                    log.warning(f"Failed to create user: {result.stderr}")

        except Exception as e:
            log.error(f"OCP discovery failed: {e}")

        log.error("OCP auto-discovery incomplete")
        return False

    def run_test(self, script_path):
        """Run a single test script."""
        test_name = script_path.stem
        result = TestResult(test_name, script_path)

        log.info(f"Starting test: {test_name}")
        result.mark_started()

        cmd = self.build_test_command(script_path)
        log.debug(f"Command: {' '.join(cmd)}")

        try:
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.get("test_timeout", 600),
                env=self._child_env(),
            )
            result.mark_completed(process.returncode, process.stdout, process.stderr)

            if result.passed:
                log.info(f"✓ Test PASSED: {test_name} ({result.duration:.1f}s)")
            else:
                log.error(f"✗ Test FAILED: {test_name} (exit code: {result.exit_code})")
                if result.error_message:
                    log.error(f"  Error: {result.error_message}")
                if process.stderr:
                    log.error("Child stderr for %s:\n%s", test_name, process.stderr)

        except subprocess.TimeoutExpired:
            result.mark_completed(-1, "", f"Test timed out after {self.config.get('test_timeout', 600)}s")
            log.error(f"✗ Test TIMEOUT: {test_name}")

        except Exception as e:
            result.mark_completed(-1, "", str(e))
            log.error(f"✗ Test ERROR: {test_name} - {e}")

        return result

    def run_tests_sequential(self, test_scripts):
        """Run tests sequentially."""
        log.info(f"Running {len(test_scripts)} tests sequentially...")

        for script in test_scripts:
            result = self.run_test(script)
            self.results.append(result)

            # Add delay between tests if configured
            if self.config.get("test_delay"):
                time.sleep(self.config["test_delay"])

    def run_tests_parallel(self, test_scripts):
        """Run tests in parallel."""
        max_workers = self.config.get("max_parallel", 4)
        log.info(f"Running {len(test_scripts)} tests in parallel (max {max_workers} workers)...")

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_script = {
                executor.submit(self.run_test, script): script
                for script in test_scripts
            }

            for future in as_completed(future_to_script):
                result = future.result()
                self.results.append(result)

    def run(self):
        """Run the test suite."""
        self.start_time = time.time()

        # If use_ocp is enabled, auto-discover RGW and create test user
        if self.config.get("use_ocp"):
            log.info("=" * 60)
            log.info("OCP MODE ENABLED - Auto-discovering RGW and creating test user")
            log.info("=" * 60)
            if not self.discover_ocp_rgw():
                raise RuntimeError("RGW discovery failed; refusing to run with incomplete site or credentials")

        # Discover tests
        test_scripts = self.discover_tests()
        if not test_scripts:
            log.warning("No test scripts found")
            return

        # Run tests
        if self.config.get("parallel"):
            self.run_tests_parallel(test_scripts)
        else:
            self.run_tests_sequential(test_scripts)

        self.end_time = time.time()

        # Sort results by test name for consistent reporting
        self.results.sort(key=lambda r: r.test_name)

    def generate_summary(self):
        """Generate test summary statistics."""
        total_tests = len(self.results)
        passed_tests = sum(1 for r in self.results if r.passed)
        failed_tests = total_tests - passed_tests
        total_duration = self.end_time - self.start_time

        # Aggregate test stats
        total_test_cases = sum(r.test_stats.get("total", 0) for r in self.results)
        passed_test_cases = sum(r.test_stats.get("passed", 0) for r in self.results)
        failed_test_cases = sum(r.test_stats.get("failed", 0) for r in self.results)

        summary = {
            "start_time": datetime.fromtimestamp(self.start_time).isoformat(),
            "end_time": datetime.fromtimestamp(self.end_time).isoformat(),
            "total_duration_seconds": round(total_duration, 2),
            "test_scripts": {
                "total": total_tests,
                "passed": passed_tests,
                "failed": failed_tests,
                "success_rate": f"{(passed_tests / total_tests * 100):.1f}%" if total_tests > 0 else "0%",
            },
            "test_cases": {
                "total": total_test_cases,
                "passed": passed_test_cases,
                "failed": failed_test_cases,
                "success_rate": f"{(passed_test_cases / total_test_cases * 100):.1f}%" if total_test_cases > 0 else "0%",
            },
            "tests": [r.to_dict() for r in self.results],
        }

        return summary

    def print_summary(self):
        """Print summary to console."""
        summary = self.generate_summary()

        print("\n" + "=" * 80)
        print("RGW TEST SUITE SUMMARY")
        print("=" * 80)
        print(f"Start Time:      {summary['start_time']}")
        print(f"End Time:        {summary['end_time']}")
        print(f"Total Duration:  {summary['total_duration_seconds']:.2f}s ({summary['total_duration_seconds']/60:.1f} minutes)")
        print()
        print("TEST SCRIPTS:")
        print(f"  Total:         {summary['test_scripts']['total']}")
        print(f"  Passed:        {summary['test_scripts']['passed']} ({'✓' if summary['test_scripts']['passed'] == summary['test_scripts']['total'] else '⚠'})")
        print(f"  Failed:        {summary['test_scripts']['failed']} ({'✓' if summary['test_scripts']['failed'] == 0 else '✗'})")
        print(f"  Success Rate:  {summary['test_scripts']['success_rate']}")
        print()
        print("TEST CASES:")
        print(f"  Total:         {summary['test_cases']['total']}")
        print(f"  Passed:        {summary['test_cases']['passed']} ({'✓' if summary['test_cases']['passed'] == summary['test_cases']['total'] else '⚠'})")
        print(f"  Failed:        {summary['test_cases']['failed']} ({'✓' if summary['test_cases']['failed'] == 0 else '✗'})")
        print(f"  Success Rate:  {summary['test_cases']['success_rate']}")

        # Show breakdown of test cases with/without stats
        scripts_with_stats = sum(1 for r in self.results if r.test_stats.get('total', 0) > 0)
        scripts_without_stats = len(self.results) - scripts_with_stats
        if scripts_without_stats > 0:
            print(f"  Note:          {scripts_without_stats} script(s) did not report detailed test case statistics")

        print()
        print("DETAILED RESULTS:")
        print("-" * 80)
        print(f"{'Status':<8} {'Test Name':<45} {'Duration':<10} {'Test Cases':<15} {'Rate'}")
        print("-" * 80)

        for result in self.results:
            status = "✓ PASS" if result.passed else "✗ FAIL"
            test_name = result.test_name[:44]  # Truncate long names
            duration_str = f"{result.duration:.1f}s"

            # Format test cases info
            if result.test_stats and "total" in result.test_stats:
                stats = result.test_stats
                total = stats.get('total', 0)
                passed = stats.get('passed', 0)
                failed = stats.get('failed', 0)
                cases_str = f"{passed}/{total}"
                rate_str = stats.get('success_rate', f"{(passed/total*100):.1f}%" if total > 0 else "N/A")
            else:
                cases_str = "N/A"
                rate_str = "N/A"

            print(f"{status:<8} {test_name:<45} {duration_str:<10} {cases_str:<15} {rate_str}")

            # Show additional details for failed tests
            if not result.passed:
                if result.test_stats and "total" in result.test_stats:
                    stats = result.test_stats
                    failed = stats.get('failed', 0)
                    if failed > 0:
                        print(f"         └─ {failed} test case(s) failed")
                if result.error_message:
                    # Truncate long error messages
                    error_msg = result.error_message[:70] + "..." if len(result.error_message) > 70 else result.error_message
                    print(f"         └─ Error: {error_msg}")

        print("=" * 80)

        # Print additional summary for failed tests
        if summary['test_scripts']['failed'] > 0:
            print("\nFAILED TESTS SUMMARY:")
            print("-" * 80)
            for result in self.results:
                if not result.passed:
                    print(f"  • {result.test_name}")
                    if result.test_stats and "total" in result.test_stats:
                        stats = result.test_stats
                        print(f"    - Cases: {stats.get('passed', 0)}/{stats.get('total', 0)} passed, {stats.get('failed', 0)} failed")
                    if result.error_message:
                        print(f"    - Error: {result.error_message[:80]}")
            print("=" * 80)

    def save_json_report(self, output_path):
        """Save test report as JSON."""
        summary = self.generate_summary()

        with open(output_path, "w") as f:
            json.dump(summary, f, indent=2)

        log.info(f"JSON report saved to: {output_path}")

    def save_html_report(self, output_path):
        """Save test report as HTML."""
        summary = self.generate_summary()

        html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>RGW Test Suite Report</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            margin: 20px;
            background-color: #f5f5f5;
        }}
        .container {{
            max-width: 1200px;
            margin: 0 auto;
            background-color: white;
            padding: 30px;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        h1 {{
            color: #333;
            border-bottom: 3px solid #007acc;
            padding-bottom: 10px;
        }}
        h2 {{
            color: #555;
            margin-top: 30px;
        }}
        .summary {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
            gap: 20px;
            margin: 20px 0;
        }}
        .summary-card {{
            background-color: #f9f9f9;
            padding: 20px;
            border-radius: 6px;
            border-left: 4px solid #007acc;
        }}
        .summary-card h3 {{
            margin: 0 0 10px 0;
            color: #666;
            font-size: 14px;
            text-transform: uppercase;
        }}
        .summary-card .value {{
            font-size: 24px;
            font-weight: bold;
            color: #333;
        }}
        .summary-card .subvalue {{
            font-size: 14px;
            color: #666;
            margin-top: 5px;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            margin: 20px 0;
        }}
        th, td {{
            padding: 12px;
            text-align: left;
            border-bottom: 1px solid #ddd;
        }}
        th {{
            background-color: #007acc;
            color: white;
            font-weight: 600;
        }}
        tr:hover {{
            background-color: #f5f5f5;
        }}
        .status-pass {{
            color: #28a745;
            font-weight: bold;
        }}
        .status-fail {{
            color: #dc3545;
            font-weight: bold;
        }}
        .progress-bar {{
            width: 100%;
            height: 30px;
            background-color: #e0e0e0;
            border-radius: 4px;
            overflow: hidden;
            margin: 10px 0;
        }}
        .progress-fill {{
            height: 100%;
            background-color: #28a745;
            display: flex;
            align-items: center;
            justify-content: center;
            color: white;
            font-weight: bold;
            transition: width 0.3s ease;
        }}
        .details {{
            background-color: #f9f9f9;
            padding: 10px;
            border-radius: 4px;
            font-family: monospace;
            font-size: 12px;
            white-space: pre-wrap;
            max-height: 300px;
            overflow-y: auto;
        }}
        .timestamp {{
            color: #666;
            font-size: 14px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>RGW Test Suite Report</h1>

        <div class="timestamp">
            <strong>Report Generated:</strong> {summary['end_time']}<br>
            <strong>Total Duration:</strong> {summary['total_duration_seconds']:.2f} seconds
        </div>

        <h2>Summary</h2>
        <div class="summary">
            <div class="summary-card">
                <h3>Test Scripts</h3>
                <div class="value">{summary['test_scripts']['passed']}/{summary['test_scripts']['total']}</div>
                <div class="subvalue">Success Rate: {summary['test_scripts']['success_rate']}</div>
                <div class="subvalue">Failed: {summary['test_scripts']['failed']}</div>
            </div>
            <div class="summary-card">
                <h3>Test Cases</h3>
                <div class="value">{summary['test_cases']['passed']}/{summary['test_cases']['total']}</div>
                <div class="subvalue">Success Rate: {summary['test_cases']['success_rate']}</div>
                <div class="subvalue">Failed: {summary['test_cases']['failed']}</div>
            </div>
            <div class="summary-card">
                <h3>Duration</h3>
                <div class="value">{summary['total_duration_seconds']/60:.1f}m</div>
                <div class="subvalue">{summary['total_duration_seconds']:.1f} seconds</div>
                <div class="subvalue">Avg: {summary['total_duration_seconds']/summary['test_scripts']['total']:.1f}s per script</div>
            </div>
            <div class="summary-card">
                <h3>Overall Status</h3>
                <div class="value" style="color: {'#28a745' if summary['test_scripts']['failed'] == 0 else '#dc3545'}">
                    {'✓ ALL PASSED' if summary['test_scripts']['failed'] == 0 else f"✗ {summary['test_scripts']['failed']} FAILED"}
                </div>
                <div class="subvalue">{'Perfect run!' if summary['test_cases']['failed'] == 0 else f"{summary['test_cases']['failed']} test case(s) failed"}</div>
            </div>
        </div>

        <div class="progress-bar">
            <div class="progress-fill" style="width: {summary['test_scripts']['success_rate'].rstrip('%')}%">
                Scripts: {summary['test_scripts']['success_rate']}
            </div>
        </div>

        <div class="progress-bar">
            <div class="progress-fill" style="width: {summary['test_cases']['success_rate'].rstrip('%') if summary['test_cases']['total'] > 0 else '0'}%">
                Test Cases: {summary['test_cases']['success_rate'] if summary['test_cases']['total'] > 0 else 'N/A'}
            </div>
        </div>

        <h2>Test Results</h2>
        <table>
            <thead>
                <tr>
                    <th>Status</th>
                    <th>Test Name</th>
                    <th>Duration (s)</th>
                    <th>Test Cases</th>
                    <th>Passed</th>
                    <th>Failed</th>
                    <th>Success Rate</th>
                </tr>
            </thead>
            <tbody>
"""

        for test in summary['tests']:
            status_class = "status-pass" if test['passed'] else "status-fail"
            status_text = "✓ PASS" if test['passed'] else "✗ FAIL"

            # Extract test case statistics
            total = test['test_stats'].get('total', 0)
            passed = test['test_stats'].get('passed', 0)
            failed = test['test_stats'].get('failed', 0)

            test_cases_text = f"{total}" if total > 0 else "-"
            passed_text = f"{passed}" if total > 0 else "-"
            failed_text = f"{failed}" if total > 0 else "-"
            success_rate_text = test['test_stats'].get('success_rate', '-')

            # Color code failed count
            failed_color = '#dc3545' if failed > 0 else '#28a745'

            html += f"""
                <tr>
                    <td class="{status_class}">{status_text}</td>
                    <td>{test['test_name']}</td>
                    <td>{test['duration_seconds']:.1f}</td>
                    <td>{test_cases_text}</td>
                    <td>{passed_text}</td>
                    <td style="color: {failed_color}; font-weight: {'bold' if failed > 0 else 'normal'};">{failed_text}</td>
                    <td>{success_rate_text}</td>
                </tr>
"""

        html += """
            </tbody>
        </table>

        <h2>Detailed Output</h2>
"""

        for test in summary['tests']:
            status_class = "status-pass" if test['passed'] else "status-fail"
            status_text = "✓ PASS" if test['passed'] else "✗ FAIL"

            # Build statistics summary
            stats_summary = ""
            if test['test_stats'].get('total', 0) > 0:
                stats = test['test_stats']
                stats_summary = f"""
Test Cases: {stats.get('total', 0)} total, {stats.get('passed', 0)} passed, {stats.get('failed', 0)} failed
Success Rate: {stats.get('success_rate', 'N/A')}
"""

            html += f"""
        <h3 class="{status_class}">{status_text} - {test['test_name']}</h3>
        <div class="details">
Exit Code: {test['exit_code']}
Duration: {test['duration_seconds']:.2f}s
{stats_summary}"""
            if test['error_message']:
                html += f"Error: {test['error_message']}\n"

            if test['stdout']:
                html += f"\n--- STDOUT ---\n{test['stdout'][:2000]}"
                if len(test['stdout']) > 2000:
                    html += "\n... (truncated)"

            if test['stderr']:
                html += f"\n\n--- STDERR ---\n{test['stderr'][:1000]}"
                if len(test['stderr']) > 1000:
                    html += "\n... (truncated)"

            html += """
        </div>
"""

        html += """
    </div>
</body>
</html>
"""

        with open(output_path, "w") as f:
            f.write(html)

        log.info(f"HTML report saved to: {output_path}")


def load_config_file(config_path):
    """Load configuration from JSON file."""
    with open(config_path, "r") as f:
        return json.load(f)


PYTEST_MODULE_MAP = {
    "test_rgw_bucket_policy": "test_bucket_policy",
    "test_rgw_lifecycle": "test_lifecycle",
    "test_rgw_cors": "test_cors",
    "test_rgw_object_lock": "test_object_lock",
    "test_rgw_quota": "test_quota",
    "test_rgw_sse_s3_vault": "test_sse_s3_vault",
    "test_rgw_sts_assume_role": "test_sts_assume_role",
    "test_rgw_account_iam_policies": "test_account_iam_policies",
    "rgw_operations": "test_rgw_operations",
    "rgw_account_operations": "test_rgw_account_operations",
    "rgw_versioned_operations": "test_rgw_versioned_operations",
}


def build_pytest_command(config, json_report=None, html_report=None, junit_report=None):
    """Build pytest argv from suite configuration."""
    repo_root = Path(__file__).resolve().parent
    integration_dir = repo_root / "tests" / "integration" / "rgw"
    # Resolve selectors before adding options so --tests keeps connection/site flags.
    requested = config.get("tests") or []
    modules = []
    for name in requested:
        stem = Path(name).stem
        mapped = PYTEST_MODULE_MAP.get(stem, stem)
        modules.append(str(integration_dir / f"{mapped}.py"))
    # Jenkins checks out ceph-interop beside this repository. Its root conftest
    # registers both plugins below; neither may load into this suite because
    # their tests/helpers/framework packages collide with integration imports.
    cmd = [sys.executable, "-m", "pytest", "-c", str(repo_root / "pytest.ini"),
           "--confcutdir", str(repo_root), "-p", "no:tests.interop_plugin",
           "-p", "no:framework.fixtures",
           *(modules or [str(integration_dir)]), "-v"]
    if config.get("log_level"):
        cmd.extend(["--log-cli-level", config["log_level"]])

    if config.get("endpoint_url"):
        cmd.extend(["--rgw-endpoint", config["endpoint_url"]])
    if config.get("access_key"):
        cmd.extend(["--access-key", config["access_key"]])
    if config.get("secret_key"):
        cmd.extend(["--secret-key", config["secret_key"]])
    if config.get("region"):
        cmd.extend(["--region", config["region"]])
    if config.get("no_verify_ssl"):
        cmd.append("--no-verify-ssl")
    if config.get("kubeconfig"):
        cmd.extend(["--kubeconfig", config["kubeconfig"]])
    if config.get("rgw_zonegroup"):
        cmd.extend(["--rgw-zonegroup", config["rgw_zonegroup"]])
    if config.get("rgw_zone"):
        cmd.extend(["--rgw-zone", config["rgw_zone"]])
    if config.get("rgw_realm"):
        cmd.extend(["--rgw-realm", config["rgw_realm"]])
    if config.get("namespace"):
        cmd.extend(["--namespace", config["namespace"]])
    if config.get("bucket_prefix"):
        cmd.extend(["--bucket-prefix", config["bucket_prefix"]])
    if config.get("no_cleanup") or config.get("cleanup") is False:
        cmd.append("--no-cleanup")
    if config.get("use_ocp") or config.get("ocp_mode"):
        cmd.append("--ocp-mode")
        cmd.append("--create-user")


    for option in ("setup_vault_on_ocp", "teardown_vault"):
        if config.get(option):
            cmd.append("--" + option.replace("_", "-"))
    if junit_report:
        cmd.extend(["--junitxml", junit_report])
    if config.get("parallel"):
        workers = config.get("max_parallel", 4)
        cmd.extend(["-n", str(workers)])

    if html_report:
        cmd.extend(["--html", html_report, "--self-contained-html"])
    if json_report:
        cmd.extend(["--json-report", f"--json-report-file={json_report}"])

    return cmd


def run_pytest_suite(config, json_report=None, html_report=None, junit_report=None):
    """Run pytest integration suite and return exit code."""
    cmd = build_pytest_command(config, json_report=json_report, html_report=html_report,
                               junit_report=junit_report)
    safe_cmd = list(cmd)
    for option in ("--access-key", "--secret-key"):
        if option in safe_cmd:
            safe_cmd[safe_cmd.index(option) + 1] = "<redacted>"
    log.info("Running pytest engine: %s", " ".join(safe_cmd))
    env = TestSuiteRunner._child_env()
    # This engine owns plugin/config selection; do not inherit another suite's
    # Python path, plugin list, or pytest options. Keep PATH and KUBECONFIG.
    for name in ("PYTHONPATH", "PYTEST_PLUGINS", "PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        env.pop(name, None)
    result = subprocess.run(cmd, cwd=Path(__file__).resolve().parent, env=env)
    return result.returncode


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Run RGW test suite and generate reports",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run all tests with credentials
  %(prog)s --endpoint-url https://rgw.example.com --access-key KEY --secret-key SECRET

  # Run specific tests in parallel
  %(prog)s --config config.json --tests test_rgw_cors test_rgw_lifecycle --parallel

  # Generate HTML report
  %(prog)s --config config.json --html-report report.html --json-report results.json
        """
    )

    # Configuration source
    parser.add_argument(
        "--config", "-c",
        help="JSON configuration file (alternative to CLI arguments)"
    )

    # RGW connection parameters
    parser.add_argument("--endpoint-url", "-e", help="RGW endpoint URL")
    parser.add_argument("--access-key", "-a", help="Access key")
    parser.add_argument("--secret-key", "-k", help="Secret key")
    parser.add_argument("--region", "-r", default="us-east-1", help="AWS region (default: us-east-1)")
    parser.add_argument("--no-verify-ssl", action="store_true", help="Disable SSL verification")

    parser.add_argument(
        "--engine",
        choices=["legacy", "pytest"],
        default="legacy",
        help="Test runner engine: legacy subprocess scripts or pytest (default: legacy)",
    )

    # Test execution options
    parser.add_argument(
        "--tests", "-t",
        nargs="+",
        help="Specific tests to run (default: all test_rgw_*.py scripts)"
    )
    parser.add_argument(
        "--parallel", "-p",
        action="store_true",
        help="Run tests in parallel"
    )
    parser.add_argument(
        "--max-parallel",
        type=int,
        default=4,
        help="Maximum parallel workers (default: 4)"
    )
    parser.add_argument(
        "--test-timeout",
        type=int,
        default=600,
        help="Timeout for each test in seconds (default: 600)"
    )
    parser.add_argument(
        "--test-delay",
        type=float,
        help="Delay between sequential tests in seconds"
    )

    # Test configuration
    parser.add_argument(
        "--bucket-prefix",
        default="test",
        help="Prefix for test bucket names (default: test)"
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        default=True,
        help="Clean up test resources (default: True)"
    )
    parser.add_argument(
        "--no-cleanup",
        dest="cleanup",
        action="store_false",
        help="Do not clean up test resources"
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Log level (default: INFO)"
    )

    # OCP/OpenShift options
    parser.add_argument(
        "--use-ocp",
        action="store_true",
        help="Run ALL tests on OCP with auto-discovery (discovers RGW endpoint and creates test user)"
    )
    parser.add_argument(
        "--ocp-mode",
        action="store_true",
        help="Enable OCP/OpenShift mode for compatible tests (deprecated, use --use-ocp)"
    )
    parser.add_argument(
        "--namespace", "-n",
        help="OCP namespace (default: openshift-storage for use-ocp mode)"
    )
    parser.add_argument(
        "--rgw-zonegroup",
        help="RGW zonegroup for radosgw-admin commands (passed to test scripts)"
    )
    parser.add_argument(
        "--rgw-zone",
        help="RGW zone for radosgw-admin commands (passed to test scripts)"
    )
    parser.add_argument(
        "--rgw-realm",
        help="RGW realm for radosgw-admin commands (passed to test scripts)"
    )
    parser.add_argument(
        "--kubeconfig",
        help="Path to kubeconfig file for oc commands (passed to test scripts)"
    )
    parser.add_argument(
        "--pod-name",
        help="Specific ceph-tools pod name"
    )
    parser.add_argument(
        "--account-name",
        help="RGW account name (for rgw_account_operations.py)"
    )
    parser.add_argument(
        "--num-users",
        type=int,
        help="Number of users to create (for rgw_account_operations.py)"
    )
    parser.add_argument(
        "--num-buckets",
        type=int,
        help="Number of buckets to create (for rgw_account_operations.py)"
    )
    parser.add_argument(
        "--version-count",
        type=int,
        help="Number of object versions (for rgw_versioned_operations.py)"
    )

    # Report generation
    parser.add_argument(
        "--json-report",
        help="Path to save JSON report"
    )
    parser.add_argument(
        "--html-report",
        help="Path to save HTML report"
    )
    parser.add_argument(
        "--no-summary",
        action="store_true",
        help="Do not print summary to console"
    )

    parser.add_argument("--junit-report", help="JUnit XML report path (pytest engine)")
    parser.add_argument("--setup-vault-on-ocp", action="store_true",
                        help="Deploy Vault for pytest SSE-S3 tests")
    parser.add_argument("--teardown-vault", action="store_true",
                        help="Remove the pytest Vault stack after the suite")
    args = parser.parse_args()

    # Set log level
    log.setLevel(getattr(logging, args.log_level))

    # Build configuration
    config = {}

    if args.config:
        config = load_config_file(args.config)
        log.info(f"Loaded configuration from: {args.config}")

    # Override with CLI arguments
    if args.endpoint_url:
        config["endpoint_url"] = args.endpoint_url
    if args.access_key:
        config["access_key"] = args.access_key
    if args.secret_key:
        config["secret_key"] = args.secret_key
    if args.region:
        config["region"] = args.region
    if args.no_verify_ssl:
        config["no_verify_ssl"] = True
    if args.tests:
        config["tests"] = args.tests
    if args.parallel:
        config["parallel"] = True
    if args.max_parallel:
        config["max_parallel"] = args.max_parallel
    if args.test_timeout:
        config["test_timeout"] = args.test_timeout
    if args.test_delay:
        config["test_delay"] = args.test_delay
    if args.bucket_prefix:
        config["bucket_prefix"] = args.bucket_prefix
    config["cleanup"] = args.cleanup
    config["no_cleanup"] = not args.cleanup
    if args.log_level:
        config["log_level"] = args.log_level

    # OCP/OpenShift options
    if args.use_ocp:
        config["use_ocp"] = True
        # Set default namespace if not specified
        if not config.get("namespace"):
            config["namespace"] = "openshift-storage"
    if args.ocp_mode:
        config["ocp_mode"] = True
    if args.namespace:
        config["namespace"] = args.namespace
    if args.rgw_zonegroup:
        config["rgw_zonegroup"] = args.rgw_zonegroup
    if args.rgw_zone:
        config["rgw_zone"] = args.rgw_zone
    if args.rgw_realm:
        config["rgw_realm"] = args.rgw_realm
    if args.kubeconfig:
        config["kubeconfig"] = args.kubeconfig
    if args.pod_name:
        config["pod_name"] = args.pod_name
    if args.account_name:
        config["account_name"] = args.account_name
    if args.num_users:
        config["num_users"] = args.num_users
    if args.num_buckets:
        config["num_buckets"] = args.num_buckets
    if args.version_count:
        config["version_count"] = args.version_count

    if args.engine:
        config["engine"] = args.engine

    for option in ("setup_vault_on_ocp", "teardown_vault"):
        if getattr(args, option):
            config[option] = True

    # Validate required configuration
    # Note: endpoint_url, access_key, secret_key are optional for OCP mode tests
    use_ocp = config.get("use_ocp", False)
    ocp_mode = config.get("ocp_mode", False)
    has_ocp_tests = config.get("tests") and any(
        test in ["rgw_account_operations", "rgw_versioned_operations"]
        for test in config.get("tests", [])
    )

    # Require credentials unless running in use_ocp mode or only OCP-specific tests
    if not use_ocp and not ocp_mode and not has_ocp_tests:
        if not config.get("endpoint_url"):
            log.error("Error: --endpoint-url is required (or specify in config file, or use --use-ocp)")
            sys.exit(1)
        if not config.get("access_key"):
            log.error("Error: --access-key is required (or specify in config file, or use --use-ocp)")
            sys.exit(1)
        if not config.get("secret_key"):
            log.error("Error: --secret-key is required (or specify in config file, or use --use-ocp)")
            sys.exit(1)

    # Run test suite
    log.info("Starting RGW Test Suite Runner")
    if config.get("use_ocp"):
        log.info(f"Mode: OCP (Auto-Discovery)")
        log.info(f"Namespace: {config.get('namespace', 'openshift-storage')}")
    else:
        log.info(f"Mode: Standard")
        log.info(f"Endpoint: {config.get('endpoint_url', 'Not specified')}")
    log.info(f"Region: {config.get('region', 'us-east-1')}")
    log.info(f"Parallel: {config.get('parallel', False)}")
    log.info(f"Cleanup: {config.get('cleanup', True)}")

    if config.get("kubeconfig"):
        try:
            configure_kubeconfig(config["kubeconfig"])
        except FileNotFoundError as e:
            log.error(e)
            sys.exit(1)

    if config.get("engine") == "pytest":
        log.info("Engine: pytest (tests/integration/rgw)")
        exit_code = run_pytest_suite(
            config,
            json_report=args.json_report,
            html_report=args.html_report,
            junit_report=args.junit_report,
        )
        if exit_code != 0:
            log.error("Pytest suite completed with failures")
        else:
            log.info("Pytest suite completed successfully")
        sys.exit(exit_code)

    runner = TestSuiteRunner(config)

    try:
        runner.run()

        # Print summary
        if not args.no_summary:
            runner.print_summary()

        # Save reports
        if args.json_report:
            runner.save_json_report(args.json_report)

        if args.html_report:
            runner.save_html_report(args.html_report)

        # Exit with appropriate code
        summary = runner.generate_summary()
        if summary['test_scripts']['failed'] > 0:
            log.error(f"Test suite completed with {summary['test_scripts']['failed']} failed test(s)")
            sys.exit(1)
        else:
            log.info("Test suite completed successfully!")
            sys.exit(0)

    except KeyboardInterrupt:
        log.warning("Test suite interrupted by user")
        sys.exit(130)
    except Exception as e:
        log.error(f"Unexpected error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
