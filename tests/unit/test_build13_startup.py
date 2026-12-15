"""Regression coverage for CORS endpoint selection and SSE process exit status."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'legacy'))


def load(name):
    spec = importlib.util.spec_from_file_location('regression_' + name, ROOT / 'legacy' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Build13StartupTests(unittest.TestCase):
    def test_cors_uses_explicit_route_without_rediscovery(self):
        mod = load('test_rgw_cors')
        command = ['cors', '--ocp-mode', '--namespace', 'openshift-storage',
                   '--endpoint-url', 'https://rgw.example', '--no-verify-ssl']
        with patch.object(sys, 'argv', command), \
             patch.object(mod, 'discover_rgw_endpoint_ocp') as discover, \
             patch.object(mod, 'find_ceph_tools_pod', return_value='tools'), \
             patch.object(mod, 'create_rgw_user_ocp', return_value={'access_key': 'key', 'secret_key': 'secret'}), \
             patch.object(mod, 'run_cors_tests', return_value=True) as run:
            with self.assertRaises(SystemExit) as stopped:
                mod.main()
        self.assertEqual(stopped.exception.code, 0)
        discover.assert_not_called()
        self.assertEqual(run.call_args.args[0].endpoint_url, 'https://rgw.example')

    def test_cors_discovers_route_when_unspecified(self):
        mod = load('test_rgw_cors')
        command = ['cors', '--ocp-mode', '--namespace', 'openshift-storage', '--no-verify-ssl']
        with patch.object(sys, 'argv', command), \
             patch.object(mod, 'discover_rgw_endpoint_ocp', return_value='https://discovered.example') as discover, \
             patch.object(mod, 'find_ceph_tools_pod', return_value='tools'), \
             patch.object(mod, 'create_rgw_user_ocp', return_value={'access_key': 'key', 'secret_key': 'secret'}), \
             patch.object(mod, 'run_cors_tests', return_value=True) as run:
            with self.assertRaises(SystemExit) as stopped:
                mod.main()
        self.assertEqual(stopped.exception.code, 0)
        discover.assert_called_once_with('openshift-storage')
        self.assertEqual(run.call_args.args[0].endpoint_url, 'https://discovered.example')

    def run_sse(self, check_passed, bucket_created=True):
        mod = load('test_rgw_sse_s3_vault')
        fake = MagicMock()
        fake.test_results = []
        fake.create_bucket.return_value = bucket_created
        fake.test_per_object_encryption.return_value = {'tests': {'encryption': {'success': check_passed}}}
        fake.test_per_bucket_encryption.return_value = {'tests': {'inheritance': {'success': check_passed}}}
        command = ['sse', '--rgw-endpoint', 'https://rgw.example', '--access-key', 'key',
                   '--secret-key', 'secret', '--no-cleanup']
        with patch.object(sys, 'argv', command), patch.object(mod, 'SSES3VaultTest', return_value=fake):
            return mod.main()

    def test_sse_failed_checks_fail_the_process(self):
        self.assertEqual(self.run_sse(False), 1)

    def test_sse_successful_checks_pass_the_process(self):
        self.assertEqual(self.run_sse(True), 0)

    def test_sse_failed_bucket_setup_fails_the_process(self):
        self.assertEqual(self.run_sse(True, bucket_created=False), 1)


if __name__ == '__main__':
    unittest.main()
