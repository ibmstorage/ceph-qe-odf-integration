"""Offline regressions for Jenkins RGW build #11 command generation and discovery."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'run_rgw_test_suite.py').exists():
    ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('suite_runner_under_test', ROOT / 'run_rgw_test_suite.py')
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)


class RunnerRegressionTests(unittest.TestCase):
    def runner(self, **kwargs):
        return suite.TestSuiteRunner(dict(use_ocp=True, namespace='openshift-storage',
            no_verify_ssl=True, region='us-east-1', log_level='INFO', **kwargs))

    def test_native_lifecycle_always_creates_user_and_gets_site(self):
        runner = self.runner(rgw_zonegroup='odf-store', rgw_zone='odf-store')
        help_text = '--ocp-mode --create-user --namespace --rgw-zonegroup --rgw-zone --no-verify-ssl'
        with patch.object(runner, '_get_script_args', return_value=help_text):
            cmd = runner.build_test_command(Path('test_rgw_lifecycle.py'))
        self.assertIn('--create-user', cmd)
        self.assertIn('--no-verify-ssl', cmd)
        self.assertEqual(cmd[cmd.index('--rgw-zone') + 1], 'odf-store')

    def test_vault_uses_namespace_alias_and_supported_options(self):
        runner = self.runner(endpoint_url='https://odf-store', access_key='key', secret_key='secret')
        help_text = '--ocp-mode --create-user --ocp-namespace --rgw-endpoint --region --log-level --access-key --secret-key'
        with patch.object(runner, '_get_script_args', return_value=help_text):
            cmd = runner.build_test_command(Path('test_rgw_sse_s3_vault.py'))
        self.assertNotIn('--namespace', cmd)
        self.assertNotIn('--no-verify-ssl', cmd)
        self.assertIn('--ocp-namespace', cmd)
        self.assertIn('--rgw-endpoint', cmd)
        self.assertIn('--create-user', cmd)

    def test_sts_uses_ocp_without_unsupported_ssl_flag(self):
        runner = self.runner(rgw_realm='odf-store')
        with patch.object(runner, '_get_script_args', return_value='--ocp-mode --namespace --rgw-realm --region --log-level'):
            cmd = runner.build_test_command(Path('test_rgw_sts_assume_role.py'))
        self.assertIn('--ocp-mode', cmd)
        self.assertNotIn('--no-verify-ssl', cmd)
        self.assertNotIn('--create-user', cmd)
        self.assertEqual(cmd[cmd.index('--rgw-realm') + 1], 'odf-store')

    def test_discovery_selects_endpoint_site_and_scopes_parent_user(self):
        runner = self.runner()
        commands = []
        def run(cmd, **kwargs):
            commands.append(cmd)
            if 'route' in cmd:
                data = {'items': [{'metadata': {'name': 'odf-cephobjectstore'},
                    'spec': {'host': 'odf-cephobjectstore.example'}}]}
            elif 'pods' in cmd:
                return subprocess.CompletedProcess(cmd, 0, 'rook-ceph-tools', '')
            elif 'list' in cmd:
                kind = cmd[-2]
                key = {'realm': 'realms', 'zonegroup': 'zonegroups', 'zone': 'zones'}[kind]
                data = {key: ['default', 'odf-cephobjectstore']}
            else:
                data = {'keys': [{'access_key': 'key', 'secret_key': 'secret'}]}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data), '')
        with patch.object(suite.subprocess, 'run', side_effect=run):
            self.assertTrue(runner.discover_ocp_rgw())
        for kind in ('realm', 'zonegroup', 'zone'):
            self.assertEqual(runner.config['rgw_' + kind], 'odf-cephobjectstore')
            self.assertIn('--rgw-' + kind, commands[-1])

    def test_explicit_site_values_are_preserved(self):
        runner = self.runner(rgw_realm='r', rgw_zonegroup='zg', rgw_zone='z')
        with patch.object(suite.subprocess, 'run') as run:
            runner._discover_site_config('tools', 'ns')
        run.assert_not_called()

    def test_ambiguous_sites_require_override(self):
        runner = self.runner()
        result = subprocess.CompletedProcess([], 0, '{"realms": ["store-a", "store-b"]}', '')
        with patch.object(suite.subprocess, 'run', return_value=result):
            with self.assertRaisesRegex(ValueError, 'Ambiguous RGW realm'):
                runner._discover_site_config('tools', 'ns')

    def test_discovery_failure_stops_children(self):
        runner = self.runner()
        with patch.object(runner, 'discover_ocp_rgw', return_value=False), patch.object(runner, 'discover_tests') as discover:
            with self.assertRaisesRegex(RuntimeError, 'RGW discovery failed'):
                runner.run()
        discover.assert_not_called()

    def test_credential_only_script_receives_suite_credentials(self):
        runner = self.runner(ocp_rgw_endpoint='https://store', ocp_access_key='key', ocp_secret_key='secret')
        with patch.object(runner, '_get_script_args', return_value='--endpoint-url --access-key --secret-key'):
            cmd = runner.build_test_command(Path('test_rgw_plain.py'))
        self.assertNotIn('--ocp-mode', cmd)
        self.assertEqual(cmd[cmd.index('--access-key') + 1], 'key')
        self.assertEqual(cmd[cmd.index('--secret-key') + 1], 'secret')


if __name__ == '__main__':
    unittest.main()
