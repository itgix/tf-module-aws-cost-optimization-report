The Terraform module is used by the ITGix AWS Landing Zone - https://itgix.com/itgix-landing-zone/

# AWS Cost Optimization Report Terraform Module

Monthly FinOps report for an AWS Organization. A Lambda in the management account collects
Cost Optimization Hub recommendations, Cost Explorer cost drivers, Reserved Instance and Savings
Plans coverage/utilization and a resource inventory from every member account, and emails an HTML
and plain-text report. An optional Bedrock model adds a short advisory summary. Python decides what
is true; the model only explains it. No Trusted Advisor or premium support plan is required.

Part of the [ITGix AWS Landing Zone](https://itgix.com/itgix-landing-zone/).

## Submodules

| Submodule | Deploy in | Purpose |
|-----------|-----------|---------|
| [`report`](./report) | Management account | Lambda, IAM roles, log group, monthly schedule and optional history bucket |
| [`reader`](./reader) | Every member account | Read-only role the report Lambda assumes for the resource inventory |

Both submodules derive their role names from `project`, so use the same value everywhere:
the Lambda role is `<project>-cost-optimization-report` and the reader role is
`<project>-cost-report-reader`.

## Prerequisites (outside this module)

- **SES:** a verified sender identity in the management account and Region. While SES is in
  sandbox mode, every recipient must be verified too.
- **Cost Optimization Hub and Compute Optimizer** (optional, recommended): enroll the organization
  (`aws_costoptimizationhub_enrollment_status`, `aws_computeoptimizer_enrollment_status` with
  `include_member_accounts = true`) and keep `cost-optimization-hub.bcm.amazonaws.com` and
  `compute-optimizer.amazonaws.com` in the organization's trusted service principals. Without
  enrollment the report still works and flags the Hub as unavailable. Recommendations appear about
  24 hours after enrollment.
- **Cost allocation tags:** activate the keys in `tag_keys` in Billing
  (`aws_ce_cost_allocation_tag`). Tagging resources alone is not enough.
- **Bedrock** (optional): model access to a Region-local foundation model that supports Converse.

## report

Creates, when `enabled = true`:

- `aws_lambda_function` (Python 3.13, 15 min timeout, 512 MB) packaged from `report/python`
- `aws_iam_role` + inline policy for the Lambda: read-only Organizations, Cost Explorer,
  Cost Optimization Hub, EC2 and CloudWatch Logs; `sts:AssumeRole` only on the reader roles;
  `ses:SendEmail` only from `sender_email`; `bedrock:InvokeModel` only on `ai_model_id`;
  `s3:GetObject`/`PutObject`/`ListBucket` only on `monthly/` in the history bucket
- `aws_cloudwatch_log_group`
- `aws_scheduler_schedule` + its IAM role

When `history_enabled = true` (independent of `enabled`): a private SSE-S3 bucket with public
access blocked, where `monthly/YYYY-MM.json` findings expire after `history_retention_days`.
The findings contain account and resource identifiers, not model output. Only a run for the
latest completed month writes history; the next report compares new, recurring and
no-longer-observed findings across scopes scanned successfully in both months. S3 failures do
not block the email. Terraform does not empty a non-empty bucket on deletion.

### Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|----------|
| `project` | Prefix of all resource names; must match the reader module | `string` | — | yes |
| `enabled` | Create the Lambda, roles, log group and schedule | `bool` | `true` | no |
| `sender_email` | Verified SES sender address | `string` | `null` | when enabled |
| `recipient_emails` | Report recipients | `list(string)` | `[]` | when enabled |
| `regions` | Regions scanned in every account | `list(string)` | `[]` | when enabled |
| `display_name` | Name in the report title; defaults to `project` | `string` | `null` | no |
| `tag_keys` | Cost allocation tag keys checked for missing values | `list(string)` | `["Application", "Environment"]` | no |
| `schedule_expression` | EventBridge Scheduler expression | `string` | `"cron(0 9 5 * ? *)"` | no |
| `schedule_timezone` | IANA time zone of the schedule | `string` | `"UTC"` | no |
| `ai_model_id` | Bedrock foundation model ID; `null` disables the AI summary | `string` | `null` | no |
| `history_enabled` | Create the history bucket | `bool` | `false` | no |
| `history_bucket_name` | History bucket name | `string` | `finops-<account-id>-<region>` | no |
| `history_retention_days` | Expiration of monthly findings | `number` | `400` | no |
| `log_retention_days` | Lambda log retention | `number` | `90` | no |
| `tags` | Tags for the bucket, roles, log group and Lambda | `map(string)` | `{}` | no |

### Outputs

| Name | Description |
|------|-------------|
| `function_name` | Name of the report Lambda |
| `function_arn` | ARN of the report Lambda |
| `role_arn` | ARN of the Lambda role, trusted by the reader roles |
| `history_bucket_name` | Name of the history bucket |

### Usage Example

```hcl
module "cost_optimization_report" {
  source = "git::https://github.com/itgix/tf-module-aws-cost-optimization-report.git//report?ref=v1.0.0"

  project          = "example"
  sender_email     = "finops@example.com"
  recipient_emails = ["finops@example.com"]
  regions          = ["eu-central-1", "eu-west-1"]

  ai_model_id     = "openai.gpt-oss-20b-1:0"
  history_enabled = true
}
```

Run a completed month manually:

```
aws lambda invoke --function-name <project>-cost-optimization-report \
  --payload '{"month":"2026-09"}' --cli-binary-format raw-in-base64-out /dev/stdout
```

## reader

Creates, when `enabled = true`, the role `<project>-cost-report-reader`. It trusts only the
management account's report Lambda role and allows `ec2:DescribeAddresses`,
`ec2:DescribeVolumes`, `ec2:DescribeSnapshots` and `logs:DescribeLogGroups`. Accounts without
the role are reported as unavailable; the management account is scanned with the Lambda's own role.

### Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|----------|
| `project` | Prefix of the role name; must match the report module | `string` | — | yes |
| `management_account_id` | Account ID where the report Lambda runs | `string` | — | yes |
| `enabled` | Create the reader role | `bool` | `true` | no |
| `tags` | Tags for the reader role | `map(string)` | `{}` | no |

### Outputs

| Name | Description |
|------|-------------|
| `role_arn` | ARN of the reader role |
| `role_name` | Name of the reader role |

### Usage Example

```hcl
module "cost_report_reader" {
  source = "git::https://github.com/itgix/tf-module-aws-cost-optimization-report.git//reader?ref=v1.0.0"

  project               = "example"
  management_account_id = "111111111111"
}
```

## Data handling

The email contains account and resource identifiers; send it only to approved recipients.
With `ai_model_id` set, the Lambda makes one bounded Converse request (up to 15 aggregated
categories and 2,000 output tokens) with counts, review categories, action/effort flags and
built-in guidance, not account or resource identifiers, tags, raw telemetry, charges or
credentials. The model has no tools or organization access and returns up to four plain-text
steps; code renders all numbers. Rejected output, timeouts or missing model access produce the
standard report with a warning. Cost Explorer API requests and Bedrock inference are billed separately. The module does
not change workloads, purchase commitments or enable cost allocation tags.
