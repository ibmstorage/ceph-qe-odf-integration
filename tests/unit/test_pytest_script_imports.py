"""Verify pytest uses the site-aware scripts after the repository migration."""

import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class PytestScriptImportTests(unittest.TestCase):
    def test_real_suite_collects_with_site_aware_scripts(self):
        # Use a fresh interpreter: other unit tests import scripts directly and
        # modify sys.path, which can hide the startup failure seen by Jenkins.
        probe = textwrap.dedent("""
            import importlib
            import inspect
            from pathlib import Path
            import sys
            from types import SimpleNamespace
            from unittest.mock import patch

            import pytest

            root = Path.cwd()
            legacy = root / "legacy"
            # Exercise the case where the path exists, but has low priority.
            sys.path.append(str(legacy))

            class ImportProbe:
                def pytest_collection_finish(self, session):
                    assert session.items, "No RGW tests were collected"
                    scripts = {
                        script.stem: script.resolve() for script in legacy.glob("*.py")
                        if script.stem.startswith(("rgw_", "test_rgw_"))
                        and script.stem != "rgw_admin"
                    }
                    seen = set()
                    for item in session.items:
                        for value in vars(item.module).values():
                            if not (inspect.isclass(value) or inspect.isfunction(value)):
                                continue
                            name = value.__module__.rsplit(".", 1)[-1]
                            if name not in scripts:
                                continue
                            module = inspect.getmodule(value)
                            assert module.__name__ == "legacy." + name, (
                                f"{item.module.__name__} imported {name} from {module.__file__}"
                            )
                            assert Path(module.__file__).resolve() == scripts[name]
                            seen.add(name)
                    assert seen == set(scripts), f"Unverified scripts: {set(scripts) - seen}"

                    site = dict(rgw_realm="realm-odf", rgw_zonegroup="zg-odf", rgw_zone="zone-odf")
                    iam = importlib.import_module("legacy.test_rgw_account_iam_policies")
                    sts = importlib.import_module("legacy.test_rgw_sts_assume_role")
                    vault = importlib.import_module("legacy.test_rgw_sse_s3_vault")
                    inspect.signature(iam.OCPRGWAccountManager).bind(namespace="ns", **site)
                    inspect.signature(sts.STSRoleTest).bind("https://rgw", "key", "secret", **site)
                    inspect.signature(vault.OCPVaultManager).bind(namespace="ns")
                    inspect.signature(vault.VaultClient).bind("https://vault", "token", ca_bundle="ca.pem")

                    # Resolve the deferred import inside the real Vault fixture.
                    # Mock deployment so this remains an offline startup check.
                    fixture = importlib.import_module("conftest").vault_stack.__wrapped__
                    request = SimpleNamespace(config=SimpleNamespace(getoption=lambda name: False))
                    config = SimpleNamespace(
                        setup_vault_on_ocp=True, ocp_mode=True, namespace="ns",
                        vault_key_name="sse-key", vault_addr=None, vault_token=None,
                        teardown_vault=True,
                    )
                    with patch.object(vault, "OCPVaultManager") as manager:
                        manager.return_value.setup_vault_on_ocp.return_value = {}
                        stack = fixture(request, config, object())
                        assert next(stack) is manager.return_value
                        assert next(stack, None) is None
                        manager.return_value.setup_vault_on_ocp.assert_called_once_with("sse-key")
                        manager.return_value.teardown.assert_called_once_with()

            raise SystemExit(pytest.main([
                "-c", str(root / "pytest.ini"),
                "--confcutdir", str(root),
                "-p", "no:tests.interop_plugin",
                "-p", "no:framework.fixtures",
                "--collect-only", "-q", str(root / "tests/integration/rgw"),
            ], plugins=[ImportProbe()]))
            """)
        env = os.environ.copy()
        for name in (
            "PYTHONPATH",
            "PYTEST_PLUGINS",
            "PYTEST_ADDOPTS",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        ):
            env.pop(name, None)
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
