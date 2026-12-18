"""Offline regression coverage for the seven script failures in Jenkins build #14."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'legacy'))


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


suite = load('run_rgw_test_suite.py', 'suite_build14')
cors = load('legacy/test_rgw_cors.py', 'cors_build14')
iam = load('legacy/test_rgw_account_iam_policies.py', 'iam_build14')
vault = load('legacy/test_rgw_sse_s3_vault.py', 'vault_build14')


class Build14RegressionTests(unittest.TestCase):
    def test_generated_bucket_names_are_s3_compatible(self):
        runner = suite.TestSuiteRunner(dict(use_ocp=True, bucket_prefix='test'))
        for name in ('rgw_versioned_operations.py', 'test_rgw_bucket_policy.py', 'test_rgw_object_lock.py'):
            with self.subTest(child=name):
                cmd = runner.build_test_command(runner.script_dir / name)
                bucket = cmd[cmd.index('--bucket-name') + 1]
                self.assertRegex(bucket, r'^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$')
                self.assertNotIn('_', bucket)

    def test_bucket_prefixes_are_normalized_and_bounded(self):
        for prefix in ('UPPER_with Spaces', '!@#', 'a' * 200, 'xn--reserved', 'sthree-reserved', 'amzn-s3-demo-reserved'):
            with self.subTest(prefix=prefix):
                bucket = suite.TestSuiteRunner._bucket_name(prefix, 'object_lock')
                self.assertRegex(bucket, r'^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$')
                self.assertFalse(bucket.startswith(('xn--', 'sthree-', 'amzn-s3-demo-')))
        self.assertNotEqual(suite.TestSuiteRunner._bucket_name('a' * 200, 'one'),
                            suite.TestSuiteRunner._bucket_name('a' * 200, 'two'))

    def test_child_path_contains_interpreter_bin_and_preserves_parent(self):
        with patch.dict(os.environ, {'PATH': '/cluster/oc/bin:/usr/bin'}), \
             patch.object(suite.sys, 'executable', '/workspace/.venv/bin/python'):
            env = suite.TestSuiteRunner._child_env()
            self.assertEqual(env['PATH'], '/workspace/.venv/bin:/cluster/oc/bin:/usr/bin')
            self.assertEqual(os.environ['PATH'], '/cluster/oc/bin:/usr/bin')

    def test_aws_is_executable_without_activating_virtualenv(self):
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / 'bin'
            bin_dir.mkdir()
            aws = bin_dir / 'aws'
            aws.write_text("#!/bin/sh\necho test-aws-found\n")
            aws.chmod(0o755)
            with patch.object(suite.sys, 'executable', str(bin_dir / 'python')):
                result = subprocess.run(['aws', '--version'], env=suite.TestSuiteRunner._child_env(),
                                        capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), 'test-aws-found')

    def test_runner_supplies_child_environment_for_help_and_execution(self):
        runner = suite.TestSuiteRunner({})
        result = subprocess.CompletedProcess([], 0, '', '')
        with patch.object(suite.subprocess, 'run', return_value=result) as run:
            runner._get_script_args(Path('child.py'))
            self.assertEqual(run.call_args.kwargs['env'], runner._child_env())
        with patch.object(runner, 'build_test_command', return_value=['python', 'child.py']), \
             patch.object(suite.subprocess, 'run', return_value=result) as run:
            self.assertTrue(runner.run_test(Path('child.py')).passed)
            self.assertEqual(run.call_args.kwargs['env'], runner._child_env())

    def cors_tester(self):
        tester = cors.CORSTest.__new__(cors.CORSTest)
        tester.endpoint_url = 'https://rgw.example'
        tester.aws_auth = None
        tester.verify_ssl = True
        return tester

    def test_cors_preflight_preserves_case_insensitive_headers(self):
        response = Mock(status_code=200, headers={'access-control-allow-origin': 'http://example.com'})
        with patch.object(cors.requests, 'options', return_value=response):
            result = self.cors_tester().test_cors_preflight('bucket', 'key', 'http://example.com', 'GET')
        self.assertTrue(result['success'])
        self.assertEqual(result['headers']['Access-Control-Allow-Origin'], 'http://example.com')

    def test_cors_get_preserves_case_insensitive_headers(self):
        response = Mock(status_code=200, headers={'access-control-allow-origin': '*'})
        with patch.object(cors.requests, 'get', return_value=response):
            result = self.cors_tester().test_cors_request('bucket', 'key', 'http://example.com')
        self.assertTrue(result['success'])
        self.assertEqual(result['headers']['Access-Control-Allow-Origin'], '*')

    def test_iam_cleanup_uses_returned_account_id(self):
        manager = iam.OCPRGWAccountManager()
        account_id = 'RGW12345678901234567'
        with patch.object(manager, 'exec_radosgw_admin', return_value=json.dumps({'id': account_id})) as admin:
            manager.create_account('friendly-name')
            manager.cleanup_accounts()
        command = admin.call_args.args[0]
        self.assertEqual(command[command.index('--account-id') + 1], account_id)
        self.assertEqual(manager.created_accounts, [])

    def test_sns_malformed_notification_error_is_reported_and_topic_deleted(self):
        tester = iam.RGWAccountIAMTest.__new__(iam.RGWAccountIAMTest)
        tester.created_topics = []
        tester.created_buckets = []
        sns = Mock()
        sns.create_topic.return_value = {'TopicArn': 'arn:aws:sns:zg:account:topic'}
        sns.list_topics.return_value = {'Topics': []}
        s3 = Mock()
        # Fail notification setup, then allow the finally block to clear it.
        s3.put_bucket_notification_configuration.side_effect = [
            iam.ClientError({'ResponseMetadata': {'HTTPStatusCode': 400, 'RequestId': 'request-14'}},
                            'PutBucketNotificationConfiguration'),
            {},
        ]
        with patch.object(tester, '_get_sns_client', return_value=sns), \
             patch.object(tester, '_get_s3_client', return_value=s3), \
             self.assertLogs(iam.log, level='WARNING') as logs:
            result = tester.test_sns_operations({}, 'test-user')
        self.assertFalse(result['subscribe_notification'])
        self.assertFalse(result['emit_object_event'])
        self.assertTrue(result['delete_topic'])
        sns.publish.assert_not_called()
        sns.delete_topic.assert_called_once()
        s3.delete_bucket.assert_called_once()
        self.assertEqual(s3.put_bucket_notification_configuration.call_args.kwargs['NotificationConfiguration'], {})
        self.assertEqual(tester.created_buckets, [])
        self.assertEqual(tester.created_topics, [])
        self.assertIn('HTTP=400', '\n'.join(logs.output))
        self.assertIn('request-14', '\n'.join(logs.output))
        self.assertEqual(iam.results_exit_code([result]), 1)

    def test_iam_exit_status_reflects_all_checks(self):
        self.assertEqual(iam.results_exit_code([]), 1)
        self.assertEqual(iam.results_exit_code([{'user': 'u', 'service': 'SNS', 'publish': False}]), 1)
        self.assertEqual(iam.results_exit_code([{'user': 'u', 'service': 'SNS', 'publish': True}]), 0)

    def test_vault_timeout_collects_diagnostics_and_preserves_failure(self):
        manager = vault.OCPVaultManager()
        failure = vault.SSETestException('vault not available')
        calls = []
        def oc(args, **kwargs):
            calls.append(args)
            if args[0] == 'wait':
                raise failure
            return subprocess.CompletedProcess([], 0, 'FailedScheduling\nRoot Token: secret-value\nUnseal Key: secret-key\n', '')
        with patch.object(manager, '_run_oc', side_effect=oc), self.assertLogs(vault.log, level='ERROR') as logs:
            with self.assertRaises(vault.SSETestException) as raised:
                manager._wait_for_deployment('vault')
        self.assertIs(raised.exception, failure)
        self.assertEqual(len(calls), 6)
        self.assertIn('FailedScheduling', '\n'.join(logs.output))
        self.assertNotIn('secret-value', '\n'.join(logs.output))
        self.assertNotIn('secret-key', '\n'.join(logs.output))

    def test_vault_diagnostic_failure_does_not_replace_readiness_failure(self):
        manager = vault.OCPVaultManager()
        failure = vault.SSETestException('readiness failed')
        def oc(args, **kwargs):
            if args[0] == 'wait':
                raise failure
            raise subprocess.TimeoutExpired('oc', 20)
        with patch.object(manager, '_run_oc', side_effect=oc):
            with self.assertRaises(vault.SSETestException) as raised:
                manager._wait_for_deployment('vault')
        self.assertIs(raised.exception, failure)


if __name__ == '__main__':
    unittest.main()
