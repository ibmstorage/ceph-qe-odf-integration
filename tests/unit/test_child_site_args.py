"""Exercise real legacy parsers and admin commands without a cluster."""
import argparse
import importlib.util
import inspect
import json
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'legacy'))
sys.path.insert(0, str(ROOT / 'tests'))
spec = importlib.util.spec_from_file_location('suite_for_children', ROOT / 'run_rgw_test_suite.py')
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
import rgw_admin

SITE = dict(rgw_realm='realm-odf', rgw_zonegroup='zonegroup-odf', rgw_zone='zone-odf')
CHILDREN = sorted(p for p in (ROOT / 'legacy').glob('*.py') if p.name.startswith(('rgw_', 'test_rgw_')) and p.name != 'rgw_admin.py')


class Parsed(BaseException):
    pass


class ChildSiteTests(unittest.TestCase):
    def assert_site(self, command):
        argv = shlex.split(command[-1]) if command[-2:-1] == ['-c'] else command
        for name, value in SITE.items():
            option = '--' + name.replace('_', '-')
            self.assertIn(option, argv)
            self.assertEqual(argv[argv.index(option) + 1], value)
            self.assertEqual(argv.count(option), 1)
        self.assertNotIn('my-store', argv)
        self.assertNotIn('None', argv)

    def test_all_real_parsers_accept_runner_commands(self):
        config = dict(SITE, use_ocp=True, namespace='openshift-storage', region='us-east-1',
                      no_verify_ssl=True, log_level='INFO', cleanup=True,
                      endpoint_url='https://store.example', access_key='key', secret_key='secret')
        runner = suite.TestSuiteRunner(config)
        discovered = runner.discover_tests()
        self.assertEqual(len(discovered), 10)
        self.assertEqual(set(discovered), set(CHILDREN))
        original = argparse.ArgumentParser.parse_args
        for child in discovered:
            with self.subTest(child=child.name):
                command = runner.build_test_command(child)
                captured = []
                def capture_parse(parser, args=None, namespace=None):
                    parsed = original(parser, args, namespace)
                    captured.append(parsed)
                    for name, value in SITE.items():
                        self.assertEqual(getattr(parsed, name), value)
                    return parsed
                # Run actual startup validation, stopping only at external I/O.
                with patch.object(sys, 'argv', command[1:]), \
                     patch.object(argparse.ArgumentParser, 'parse_args', capture_parse), \
                     patch.object(argparse.ArgumentParser, 'error', side_effect=AssertionError('invalid child command')) as error, \
                     patch.object(subprocess, 'run', side_effect=Parsed()) as external:
                    try:
                        runpy.run_path(str(child), run_name='__main__')
                    except (Parsed, SystemExit):
                        pass
                error.assert_not_called()
                self.assertTrue(captured, 'child did not parse arguments')
                self.assertTrue(external.called, 'child stopped before reaching external I/O')

    def test_standard_mode_keeps_explicit_credentials(self):
        config = dict(SITE, endpoint_url='https://store.example', access_key='key', secret_key='secret')
        runner = suite.TestSuiteRunner(config)
        for filename in ('rgw_operations.py', 'test_rgw_bucket_policy.py', 'test_rgw_object_lock.py'):
            with self.subTest(child=filename):
                command = runner.build_test_command(runner.script_dir / filename)
                self.assertNotIn('--ocp-mode', command)
                self.assertEqual(command[command.index('--endpoint-url') + 1], config['endpoint_url'])
                self.assertEqual(command[command.index('--access-key') + 1], 'key')
                self.assertEqual(command[command.index('--secret-key') + 1], 'secret')

    def load(self, path):
        spec = importlib.util.spec_from_file_location('child_' + path.stem, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_standalone_user_and_account_commands_use_site(self):
        payload = json.dumps({'id': 'RGW12345678901234567', 'user_id': 'user',
                              'keys': [{'access_key': 'key', 'secret_key': 'secret'}]})
        for child in CHILDREN:
            mod = self.load(child)
            for name in ('create_rgw_user_ocp', 'create_rgw_account', 'create_account_root_user',
                         'create_regular_user', 'create_rgw_user_radosgw_admin'):
                if not hasattr(mod, name):
                    continue
                with self.subTest(child=child.name, function=name):
                    func = getattr(mod, name)
                    values = dict(SITE, pod_name='tools', namespace='openshift-storage',
                                  user_id='user', uid='user', display_name='Test User',
                                  account_name='account', account_id='RGW12345678901234567')
                    kwargs = {k: v for k, v in values.items() if k in inspect.signature(func).parameters}
                    result = subprocess.CompletedProcess([], 0, payload, '')
                    with patch.object(mod.subprocess, 'run', return_value=result) as run:
                        func(**kwargs)
                    self.assertTrue(run.called)
                    for call in run.call_args_list:
                        self.assert_site(call.args[0])

    def test_manager_admin_and_cleanup_commands_use_site(self):
        cases = [('test_rgw_account_iam_policies.py', 'OCPRGWAccountManager'),
                 ('test_rgw_sse_s3_vault.py', 'OCPRGWUserManager'),
                 ('test_rgw_sts_assume_role.py', 'OCPRGWUserManager')]
        for filename, clsname in cases:
            with self.subTest(child=filename):
                mod = self.load(ROOT / 'legacy' / filename)
                manager = getattr(mod, clsname)(namespace='openshift-storage', **SITE)
                manager.toolbox_pod = 'tools'
                result = subprocess.CompletedProcess([], 0, '{}', '')
                with patch.object(mod.subprocess, 'run', return_value=result) as run:
                    manager.exec_radosgw_admin(['user', 'rm', '--uid', 'user', '--purge-data'])
                self.assert_site(run.call_args.args[0])

    def test_omitted_site_does_not_emit_none_or_my_store(self):
        self.assertEqual(rgw_admin.rgw_zone_cmd_args(), [])
        self.assertEqual(rgw_admin.rgw_zone_flags_string(), '')
        self.assertEqual(rgw_admin.rgw_realm_zone_cmd_args(), [])

    def test_shell_site_names_are_quoted(self):
        command = rgw_admin.rgw_zone_flags_string('zg with spaces', 'z;echo bad', 'realm')
        self.assertEqual(shlex.split(command), ['--rgw-realm', 'realm', '--rgw-zonegroup',
                                              'zg with spaces', '--rgw-zone', 'z;echo bad'])


if __name__ == '__main__':
    unittest.main()
