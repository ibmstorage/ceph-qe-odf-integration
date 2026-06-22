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
import json
import logging
import os
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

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

        for line in lines:
            # Look for test summary lines
            if "Total tests:" in line or "Total:" in line:
                try:
                    self.test_stats["total"] = int(line.split(":")[-1].strip())
                except (ValueError, IndexError):
                    pass
            elif "Passed:" in line:
                try:
                    self.test_stats["passed"] = int(line.split(":")[-1].strip())
                except (ValueError, IndexError):
                    pass
            elif "Failed:" in line:
                try:
                    self.test_stats["failed"] = int(line.split(":")[-1].strip())
                except (ValueError, IndexError):
                    pass
            elif "Success rate:" in line:
                try:
                    self.test_stats["success_rate"] = line.split(":")[-1].strip()
                except (ValueError, IndexError):
                    pass
            elif "ERROR" in line and not self.error_message:
                self.error_message = line.strip()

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
        self.script_dir = Path(__file__).parent

    def discover_tests(self):
        """Discover all test_rgw_*.py and rgw operation scripts."""
        # Find standard test_rgw_*.py scripts
        test_scripts = sorted(self.script_dir.glob("test_rgw_*.py"))

        # Add additional RGW operation scripts
        additional_scripts = [
            "rgw_account_operations.py",
            "rgw_versioned_operations.py",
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

        # Check if this is an OCP-focused script
        is_ocp_script = script_name in [
            "rgw_account_operations.py",
            "rgw_versioned_operations.py"
        ]

        # Handle OCP-specific scripts differently
        if is_ocp_script:
            return self._build_ocp_test_command(script_path)

        # Standard test_rgw_*.py scripts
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
            cmd.extend(["--bucket-name", f"{bucket_prefix}-{test_name}-bucket"])

        return cmd

    def _build_ocp_test_command(self, script_path):
        """Build command for OCP-focused scripts (rgw_account_operations.py, rgw_versioned_operations.py)."""
        cmd = [sys.executable, str(script_path)]
        script_name = script_path.name

        # Check if OCP mode is requested or if we have credentials
        has_credentials = (
            self.config.get("access_key") and
            self.config.get("secret_key") and
            self.config.get("endpoint_url")
        )
        ocp_mode = self.config.get("ocp_mode", False)

        if script_name == "rgw_account_operations.py":
            # This script is primarily for OCP auto-discovery
            # But can also work with explicit credentials
            if has_credentials:
                cmd.extend(["--endpoint-url", self.config["endpoint_url"]])
                # Note: This script creates its own users via radosgw-admin
                # It doesn't take access-key/secret-key as inputs

            if self.config.get("namespace"):
                cmd.extend(["--namespace", self.config["namespace"]])

            if self.config.get("account_name"):
                cmd.extend(["--account-name", self.config["account_name"]])

            # Add test scale parameters
            if self.config.get("num_users"):
                cmd.extend(["--num-users", str(self.config["num_users"])])

            if self.config.get("num_buckets"):
                cmd.extend(["--num-buckets", str(self.config["num_buckets"])])

        elif script_name == "rgw_versioned_operations.py":
            # This script can work in OCP mode or with credentials
            if ocp_mode or not has_credentials:
                cmd.append("--ocp-mode")
                cmd.append("--create-user")

                if self.config.get("namespace"):
                    cmd.extend(["--namespace", self.config["namespace"]])

                if self.config.get("pod_name"):
                    cmd.extend(["--pod-name", self.config["pod_name"]])
            else:
                # Use provided credentials
                cmd.extend(["--endpoint-url", self.config["endpoint_url"]])
                cmd.extend(["--access-key", self.config["access_key"]])
                cmd.extend(["--secret-key", self.config["secret_key"]])

            if self.config.get("region"):
                cmd.extend(["--region", self.config["region"]])

            if self.config.get("no_verify_ssl"):
                cmd.append("--no-verify-ssl")

            # Add bucket name prefix for isolation
            bucket_prefix = self.config.get("bucket_prefix", "test")
            cmd.extend(["--bucket-name", f"{bucket_prefix}-versioned-bucket"])

            # Add version count if specified
            if self.config.get("version_count"):
                cmd.extend(["--version-count", str(self.config["version_count"])])

        return cmd

    def _get_script_args(self, script_path):
        """Get supported arguments from a script by running it with --help."""
        try:
            result = subprocess.run(
                [sys.executable, str(script_path), "--help"],
                capture_output=True,
                text=True,
                timeout=10
            )
            return result.stdout
        except Exception:
            return ""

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
                timeout=self.config.get("test_timeout", 600)
            )
            result.mark_completed(process.returncode, process.stdout, process.stderr)

            if result.passed:
                log.info(f"✓ Test PASSED: {test_name} ({result.duration:.1f}s)")
            else:
                log.error(f"✗ Test FAILED: {test_name} (exit code: {result.exit_code})")
                if result.error_message:
                    log.error(f"  Error: {result.error_message}")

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
        print(f"Total Duration:  {summary['total_duration_seconds']:.2f}s")
        print()
        print("TEST SCRIPTS:")
        print(f"  Total:         {summary['test_scripts']['total']}")
        print(f"  Passed:        {summary['test_scripts']['passed']}")
        print(f"  Failed:        {summary['test_scripts']['failed']}")
        print(f"  Success Rate:  {summary['test_scripts']['success_rate']}")
        print()
        print("TEST CASES:")
        print(f"  Total:         {summary['test_cases']['total']}")
        print(f"  Passed:        {summary['test_cases']['passed']}")
        print(f"  Failed:        {summary['test_cases']['failed']}")
        print(f"  Success Rate:  {summary['test_cases']['success_rate']}")
        print()
        print("DETAILED RESULTS:")
        print("-" * 80)

        for result in self.results:
            status = "✓ PASS" if result.passed else "✗ FAIL"
            print(f"{status:8} {result.test_name:40} {result.duration:6.1f}s")
            if result.test_stats:
                stats = result.test_stats
                if "total" in stats:
                    print(f"         └─ Cases: {stats.get('passed', 0)}/{stats.get('total', 0)} passed")
            if not result.passed and result.error_message:
                print(f"         └─ Error: {result.error_message[:60]}")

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
            </div>
            <div class="summary-card">
                <h3>Test Cases</h3>
                <div class="value">{summary['test_cases']['passed']}/{summary['test_cases']['total']}</div>
                <div class="subvalue">Success Rate: {summary['test_cases']['success_rate']}</div>
            </div>
            <div class="summary-card">
                <h3>Failed Scripts</h3>
                <div class="value" style="color: {'#dc3545' if summary['test_scripts']['failed'] > 0 else '#28a745'}">
                    {summary['test_scripts']['failed']}
                </div>
            </div>
        </div>

        <div class="progress-bar">
            <div class="progress-fill" style="width: {summary['test_scripts']['success_rate'].rstrip('%')}%">
                {summary['test_scripts']['success_rate']}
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
                    <th>Success Rate</th>
                </tr>
            </thead>
            <tbody>
"""

        for test in summary['tests']:
            status_class = "status-pass" if test['passed'] else "status-fail"
            status_text = "✓ PASS" if test['passed'] else "✗ FAIL"

            test_cases_text = "-"
            if test['test_stats'].get('total'):
                test_cases_text = f"{test['test_stats'].get('passed', 0)}/{test['test_stats'].get('total', 0)}"

            success_rate_text = test['test_stats'].get('success_rate', '-')

            html += f"""
                <tr>
                    <td class="{status_class}">{status_text}</td>
                    <td>{test['test_name']}</td>
                    <td>{test['duration_seconds']:.1f}</td>
                    <td>{test_cases_text}</td>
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

            html += f"""
        <h3 class="{status_class}">{status_text} - {test['test_name']}</h3>
        <div class="details">
Exit Code: {test['exit_code']}
Duration: {test['duration_seconds']:.2f}s
"""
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
        "--ocp-mode",
        action="store_true",
        help="Enable OCP/OpenShift mode for compatible tests"
    )
    parser.add_argument(
        "--namespace", "-n",
        help="OCP namespace (e.g., openshift-storage)"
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
    if args.ocp_mode:
        config["ocp_mode"] = True
    if args.namespace:
        config["namespace"] = args.namespace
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

    # Validate required configuration
    # Note: endpoint_url, access_key, secret_key are optional for OCP mode tests
    ocp_mode = config.get("ocp_mode", False)
    has_ocp_tests = config.get("tests") and any(
        test in ["rgw_account_operations", "rgw_versioned_operations"]
        for test in config.get("tests", [])
    )

    # Require credentials unless running only OCP mode tests
    if not ocp_mode and not has_ocp_tests:
        if not config.get("endpoint_url"):
            log.error("Error: --endpoint-url is required (or specify in config file, or use --ocp-mode)")
            sys.exit(1)
        if not config.get("access_key"):
            log.error("Error: --access-key is required (or specify in config file, or use --ocp-mode)")
            sys.exit(1)
        if not config.get("secret_key"):
            log.error("Error: --secret-key is required (or specify in config file, or use --ocp-mode)")
            sys.exit(1)

    # Run test suite
    log.info("Starting RGW Test Suite Runner")
    log.info(f"Endpoint: {config.get('endpoint_url', 'OCP auto-discovery')}")
    log.info(f"Region: {config.get('region', 'us-east-1')}")
    log.info(f"Parallel: {config.get('parallel', False)}")
    log.info(f"Cleanup: {config.get('cleanup', True)}")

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
