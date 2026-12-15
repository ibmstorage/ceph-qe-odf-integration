# RGW Test Suite Runner

Automated wrapper script to run all `test_rgw_*.py` tests and generate comprehensive test reports.

## Features

- **Automatic Test Discovery**: Finds and runs all `test_rgw_*.py` scripts
- **Parallel Execution**: Run tests concurrently to save time
- **Multiple Report Formats**: Generate JSON and HTML reports
- **Detailed Statistics**: Track test results, duration, and success rates
- **Flexible Configuration**: Configure via CLI arguments or JSON file
- **Test Isolation**: Unique bucket names per test to avoid conflicts
- **Timeout Protection**: Prevent hanging tests with configurable timeouts
- **Comprehensive Logging**: Detailed logs with configurable levels

## Quick Start

### Basic Usage

Run all tests with required credentials:

```bash
./run_rgw_test_suite.py \
  --endpoint-url https://rgw.example.com \
  --access-key YOUR_ACCESS_KEY \
  --secret-key YOUR_SECRET_KEY
```

### Using a Configuration File

Create a configuration file (see `test_suite_config.example.json`):

```json
{
  "endpoint_url": "https://rgw.example.com",
  "access_key": "YOUR_ACCESS_KEY",
  "secret_key": "YOUR_SECRET_KEY",
  "region": "us-east-1",
  "parallel": true,
  "max_parallel": 4,
  "cleanup": true
}
```

Run with configuration:

```bash
./run_rgw_test_suite.py --config my_config.json
```

### Generate Reports

Generate both JSON and HTML reports:

```bash
./run_rgw_test_suite.py \
  --config my_config.json \
  --json-report results.json \
  --html-report report.html
```

## Command-Line Options

### Connection Parameters

| Option | Short | Description | Required |
|--------|-------|-------------|----------|
| `--endpoint-url` | `-e` | RGW endpoint URL | Yes |
| `--access-key` | `-a` | S3 access key | Yes |
| `--secret-key` | `-k` | S3 secret key | Yes |
| `--region` | `-r` | AWS region (default: us-east-1) | No |
| `--no-verify-ssl` | | Disable SSL certificate verification | No |

### Test Execution

| Option | Short | Description | Default |
|--------|-------|-------------|---------|
| `--config` | `-c` | JSON configuration file | None |
| `--tests` | `-t` | Specific tests to run (space-separated) | All tests |
| `--parallel` | `-p` | Run tests in parallel | False |
| `--max-parallel` | | Maximum parallel workers | 4 |
| `--test-timeout` | | Timeout per test (seconds) | 600 |
| `--test-delay` | | Delay between sequential tests (seconds) | None |
| `--bucket-prefix` | | Prefix for test bucket names | test |
| `--cleanup` | | Clean up test resources | True |
| `--no-cleanup` | | Do not clean up test resources | False |
| `--log-level` | | Log level (DEBUG/INFO/WARNING/ERROR) | INFO |

### Report Generation

| Option | Description |
|--------|-------------|
| `--json-report` | Path to save JSON report |
| `--html-report` | Path to save HTML report |
| `--no-summary` | Do not print summary to console |

## Usage Examples

### Run Specific Tests

Run only CORS and lifecycle tests:

```bash
./run_rgw_test_suite.py \
  --endpoint-url https://rgw.example.com \
  --access-key KEY \
  --secret-key SECRET \
  --tests test_rgw_cors test_rgw_lifecycle
```

### Parallel Execution

Run all tests in parallel with 6 workers:

```bash
./run_rgw_test_suite.py \
  --config config.json \
  --parallel \
  --max-parallel 6
```

### Custom Bucket Prefix

Use a custom bucket prefix for isolation:

```bash
./run_rgw_test_suite.py \
  --config config.json \
  --bucket-prefix myteam-ci
```

### Debug Mode

Run with debug logging:

```bash
./run_rgw_test_suite.py \
  --config config.json \
  --log-level DEBUG
```

### CI/CD Integration

Run tests with timeout and reports (suitable for CI pipelines):

```bash
./run_rgw_test_suite.py \
  --config config.json \
  --parallel \
  --test-timeout 300 \
  --json-report results.json \
  --html-report report.html \
  --no-summary
```

### Skip Cleanup for Debugging

Keep test resources for manual inspection:

```bash
./run_rgw_test_suite.py \
  --config config.json \
  --no-cleanup
```

## Available Tests

The suite automatically discovers and runs these tests:

| Test Script | Description |
|-------------|-------------|
| `test_rgw_account_iam_policies.py` | RGW account and IAM policy testing |
| `test_rgw_bucket_policy.py` | S3 bucket policy testing |
| `test_rgw_cors.py` | CORS (Cross-Origin Resource Sharing) testing |
| `test_rgw_lifecycle.py` | S3 lifecycle policy testing |
| `test_rgw_object_lock.py` | S3 Object Lock (WORM) testing |
| `test_rgw_sse_s3_vault.py` | Server-side encryption with Vault KMS |
| `test_rgw_sts_assume_role.py` | STS AssumeRole testing |
| `rgw_account_operations.py` | RGW account operations (OCP/ODF focused) |
| `rgw_versioned_operations.py` | RGW versioned bucket operations |

### OCP/OpenShift Mode

Some tests support OCP/OpenShift mode for testing against ODF (OpenShift Data Foundation) RGW deployments:

**OCP-Specific Tests:**
- `rgw_account_operations.py` - Primarily designed for OCP, auto-discovers ceph-tools pod and RGW endpoint
- `rgw_versioned_operations.py` - Can run in OCP mode or with standard credentials

**OCP Mode Configuration:**

```json
{
  "ocp_mode": true,
  "namespace": "openshift-storage",
  "num_users": 10,
  "num_buckets": 10
}
```

**OCP Mode Example:**

```bash
# Run versioned operations test in OCP mode
./run_rgw_test_suite.py \
  --config ocp_config.json \
  --tests rgw_versioned_operations

# Run account operations (auto-discovers in OCP)
./run_rgw_test_suite.py \
  --config ocp_config.json \
  --tests rgw_account_operations
```

**Mixed Mode Example:**

```bash
# Run standard tests with credentials + OCP tests
./run_rgw_test_suite.py \
  --endpoint-url https://rgw.example.com \
  --access-key KEY \
  --secret-key SECRET \
  --namespace openshift-storage \
  --parallel
```

## Report Formats

### Console Summary

Printed to stdout after test completion:

```
================================================================================
RGW TEST SUITE SUMMARY
================================================================================
Start Time:      2026-06-20T10:00:00
End Time:        2026-06-20T10:15:30
Total Duration:  930.45s

TEST SCRIPTS:
  Total:         7
  Passed:        6
  Failed:        1
  Success Rate:  85.7%

TEST CASES:
  Total:         145
  Passed:        142
  Failed:        3
  Success Rate:  97.9%

DETAILED RESULTS:
--------------------------------------------------------------------------------
✓ PASS   test_rgw_account_iam_policies          120.5s
         └─ Cases: 15/15 passed
✓ PASS   test_rgw_bucket_policy                 95.3s
         └─ Cases: 20/20 passed
✗ FAIL   test_rgw_cors                          45.2s
         └─ Cases: 12/15 passed
         └─ Error: Failed to set CORS configuration: InvalidRequest
...
================================================================================
```

### JSON Report

Machine-readable format for CI/CD integration:

```json
{
  "start_time": "2026-06-20T10:00:00",
  "end_time": "2026-06-20T10:15:30",
  "total_duration_seconds": 930.45,
  "test_scripts": {
    "total": 7,
    "passed": 6,
    "failed": 1,
    "success_rate": "85.7%"
  },
  "test_cases": {
    "total": 145,
    "passed": 142,
    "failed": 3,
    "success_rate": "97.9%"
  },
  "tests": [
    {
      "test_name": "test_rgw_cors",
      "duration_seconds": 45.2,
      "passed": false,
      "exit_code": 1,
      "test_stats": {
        "total": 15,
        "passed": 12,
        "failed": 3
      },
      "stdout": "...",
      "stderr": "..."
    }
  ]
}
```

### HTML Report

Visual report with:
- Summary dashboard with statistics
- Progress bar showing overall success rate
- Detailed test results table
- Expandable test output sections
- Color-coded pass/fail indicators

Open `report.html` in any web browser for an interactive view.

## Configuration File Format

Example `config.json`:

```json
{
  "endpoint_url": "https://rgw.example.com",
  "access_key": "ACCESS_KEY_HERE",
  "secret_key": "SECRET_KEY_HERE",
  "region": "us-east-1",
  "no_verify_ssl": false,
  "parallel": true,
  "max_parallel": 4,
  "test_timeout": 600,
  "test_delay": 2,
  "bucket_prefix": "ci-test",
  "cleanup": true,
  "log_level": "INFO",
  "tests": []
}
```

### Configuration Options

#### General Options
- **endpoint_url**: RGW endpoint URL (required for non-OCP tests)
- **access_key**: S3 access key (required for non-OCP tests)
- **secret_key**: S3 secret key (required for non-OCP tests)
- **region**: AWS region for S3 requests (default: us-east-1)
- **no_verify_ssl**: Set to `true` to disable SSL verification (for self-signed certs)
- **parallel**: Set to `true` to run tests in parallel
- **max_parallel**: Maximum number of parallel test workers
- **test_timeout**: Maximum time in seconds for each test (prevents hangs)
- **test_delay**: Delay in seconds between sequential tests
- **bucket_prefix**: Prefix for test bucket names (helps identify test resources)
- **cleanup**: Set to `false` to keep test resources after completion
- **log_level**: Logging verbosity (DEBUG, INFO, WARNING, ERROR)
- **tests**: Array of specific test names to run (empty = all tests)

#### OCP/OpenShift Options (for rgw_account_operations.py and rgw_versioned_operations.py)
- **ocp_mode**: Set to `true` to enable OCP auto-discovery mode
- **namespace**: OCP namespace to search for ceph-tools pod (e.g., "openshift-storage")
- **pod_name**: Specific ceph-tools pod name (auto-discovered if not provided)
- **account_name**: RGW account name for account operations
- **num_users**: Number of users to create (for rgw_account_operations.py)
- **num_buckets**: Number of buckets to create (for rgw_account_operations.py)
- **version_count**: Number of object versions to create (for rgw_versioned_operations.py)

## Best Practices

### For Development

```bash
# Run specific test with debug logging and no cleanup
./run_rgw_test_suite.py \
  --config config.json \
  --tests test_rgw_cors \
  --log-level DEBUG \
  --no-cleanup
```

### For CI/CD Pipelines

```bash
# Run all tests in parallel with reports
./run_rgw_test_suite.py \
  --config config.json \
  --parallel \
  --max-parallel 6 \
  --test-timeout 300 \
  --json-report results.json \
  --html-report report.html \
  --no-summary

# Check exit code
if [ $? -eq 0 ]; then
  echo "All tests passed"
else
  echo "Some tests failed"
  exit 1
fi
```

### For Nightly Regression Testing

```bash
# Run all tests sequentially with delays and comprehensive logging
./run_rgw_test_suite.py \
  --config nightly_config.json \
  --test-delay 5 \
  --log-level INFO \
  --json-report nightly-$(date +%Y%m%d).json \
  --html-report nightly-$(date +%Y%m%d).html
```

## Exit Codes

| Code | Meaning |
|------|---------|
| 0 | All tests passed successfully |
| 1 | One or more tests failed |
| 130 | Interrupted by user (Ctrl+C) |

## Troubleshooting

### Tests Timing Out

Increase the timeout:

```bash
./run_rgw_test_suite.py --config config.json --test-timeout 1200
```

### SSL Certificate Errors

Disable SSL verification:

```bash
./run_rgw_test_suite.py --endpoint-url https://... --no-verify-ssl ...
```

### Bucket Already Exists Errors

Use a unique bucket prefix:

```bash
./run_rgw_test_suite.py --config config.json --bucket-prefix mytest-$(date +%s)
```

### Missing Dependencies

Some tests require additional Python packages. Install them:

```bash
pip3 install boto3 botocore requests requests-aws4auth
```

### Parallel Test Failures

Some tests may not be fully isolated. Try sequential execution:

```bash
./run_rgw_test_suite.py --config config.json  # Without --parallel
```

## Integration with Other Tools

### GitHub Actions

```yaml
- name: Run RGW Tests
  run: |
    ./utility/run_rgw_test_suite.py \
      --endpoint-url ${{ secrets.RGW_ENDPOINT }} \
      --access-key ${{ secrets.RGW_ACCESS_KEY }} \
      --secret-key ${{ secrets.RGW_SECRET_KEY }} \
      --parallel \
      --json-report results.json \
      --html-report report.html

- name: Upload Test Report
  uses: actions/upload-artifact@v3
  if: always()
  with:
    name: test-report
    path: |
      results.json
      report.html
```

### Jenkins Pipeline

```groovy
stage('RGW Tests') {
  steps {
    sh '''
      ./utility/run_rgw_test_suite.py \
        --config config.json \
        --parallel \
        --json-report results.json \
        --html-report report.html
    '''
  }
  post {
    always {
      publishHTML([
        reportDir: '.',
        reportFiles: 'report.html',
        reportName: 'RGW Test Report'
      ])
      archiveArtifacts artifacts: '*.json, *.html'
    }
  }
}
```

### GitLab CI

```yaml
rgw_tests:
  script:
    - ./utility/run_rgw_test_suite.py
        --config config.json
        --parallel
        --json-report results.json
        --html-report report.html
  artifacts:
    when: always
    paths:
      - results.json
      - report.html
    reports:
      junit: results.json
```

## Advanced Usage

### Custom Test Selection

Run only encryption and policy tests:

```bash
./run_rgw_test_suite.py \
  --config config.json \
  --tests test_rgw_sse_s3_vault test_rgw_bucket_policy test_rgw_account_iam_policies
```

### Mixed Execution Mode

The script supports mixing config file and CLI arguments:

```bash
# Config file has credentials, override other settings via CLI
./run_rgw_test_suite.py \
  --config config.json \
  --parallel \
  --max-parallel 8 \
  --bucket-prefix custom
```

## Contributing

When adding new `test_rgw_*.py` scripts:

1. Follow the existing test script pattern with argparse
2. Accept standard arguments: `--endpoint-url`, `--access-key`, `--secret-key`, `--region`
3. Return exit code 0 on success, non-zero on failure
4. Print summary statistics in the format: "Total tests:", "Passed:", "Failed:"
5. The test suite runner will automatically discover and run your new test

## Related Documentation

- [CORS Test README](CORS_TEST_README.md) - CORS-specific testing details
- [Object Lock README](OBJECT_LOCK_README.md) - Object Lock testing guide
- [SSE-S3 Vault README](SSE_S3_VAULT_README.md) - Encryption testing guide
- [RGW Account IAM README](RGW_ACCOUNT_IAM_README.md) - Account/IAM testing guide
- [STS Quick Start](STS_QUICK_START.md) - STS testing guide

## License

This tool is part of the ceph-qe-scripts repository.
