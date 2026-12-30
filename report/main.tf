data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  name           = "${var.project}-cost-optimization-report"
  account_id     = data.aws_caller_identity.current.account_id
  region         = data.aws_region.current.region
  history_bucket = coalesce(var.history_bucket_name, "finops-${local.account_id}-${local.region}")
  source_dir     = "${path.module}/python"
}

resource "aws_s3_bucket" "history" {
  count  = var.history_enabled ? 1 : 0
  bucket = local.history_bucket
  tags   = var.tags
}

resource "aws_s3_bucket_public_access_block" "history" {
  count                   = var.history_enabled ? 1 : 0
  bucket                  = aws_s3_bucket.history[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "history" {
  count  = var.history_enabled ? 1 : 0
  bucket = aws_s3_bucket.history[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "history" {
  count  = var.history_enabled ? 1 : 0
  bucket = aws_s3_bucket.history[0].id
  rule {
    id     = "expire-monthly-findings"
    status = "Enabled"
    filter {
      prefix = "monthly/"
    }
    expiration {
      days = var.history_retention_days
    }
  }
}

// Rebuilds the package only when the Python sources change.
resource "terraform_data" "source" {
  count = var.enabled ? 1 : 0
  input = sha256(join("", [
    for f in sort(fileset(local.source_dir, "**")) :
    filesha256("${local.source_dir}/${f}") if !strcontains(f, "__pycache__")
  ]))
}

resource "archive_file" "this" {
  count            = var.enabled ? 1 : 0
  type             = "zip"
  source_dir       = local.source_dir
  excludes         = ["**/__pycache__/**"]
  output_path      = "${path.module}/.build/cost-optimization-report.zip"
  output_file_mode = "0644"

  lifecycle {
    replace_triggered_by = [terraform_data.source]
  }
}

resource "aws_iam_role" "lambda" {
  count = var.enabled ? 1 : 0
  name  = local.name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = var.tags
}

resource "aws_cloudwatch_log_group" "lambda" {
  count             = var.enabled ? 1 : 0
  name              = "/aws/lambda/${local.name}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_iam_role_policy" "lambda" {
  count = var.enabled ? 1 : 0
  name  = "cost-optimization-report"
  role  = aws_iam_role.lambda[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(var.ai_model_id != null ? [{
      Sid      = "SummarizeFindings"
      Effect   = "Allow"
      Action   = "bedrock:InvokeModel"
      Resource = "arn:aws:bedrock:${local.region}::foundation-model/${var.ai_model_id}"
      }] : [], var.history_enabled ? [
      {
        Sid      = "MonthlyFindings"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.history[0].arn}/monthly/*"
      }
      ] : [], var.history_enabled ? [
      {
        Sid       = "FindPreviousMonth"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.history[0].arn
        Condition = { StringLike = { "s3:prefix" = "monthly/*" } }
      }
      ] : [], [
      {
        Sid    = "ReadOrganizationAndCosts"
        Effect = "Allow"
        Action = [
          "organizations:ListAccounts",
          "ce:GetCostAndUsage",
          "ce:GetCostComparisonDrivers",
          "ce:ListCostAllocationTags",
          "ce:GetReservationUtilization",
          "ce:GetReservationCoverage",
          "ce:GetSavingsPlansUtilization",
          "ce:GetSavingsPlansCoverage",
          "cost-optimization-hub:ListRecommendations",
          "cost-optimization-hub:ListRecommendationSummaries",
          "cost-optimization-hub:ListEnrollmentStatuses",
          "ec2:DescribeAddresses",
          "ec2:DescribeVolumes",
          "ec2:DescribeSnapshots",
          "logs:DescribeLogGroups"
        ]
        Resource = "*"
      },
      {
        // reader roles created by ../reader in member accounts
        Sid      = "ReadMemberInventory"
        Effect   = "Allow"
        Action   = "sts:AssumeRole"
        Resource = "arn:aws:iam::*:role/${var.project}-cost-report-reader"
      },
      {
        Sid      = "SendReport"
        Effect   = "Allow"
        Action   = "ses:SendEmail"
        Resource = "arn:aws:ses:${local.region}:${local.account_id}:identity/*"
        Condition = {
          StringEquals = { "ses:FromAddress" = var.sender_email }
        }
      },
      {
        Sid      = "Logs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.lambda[0].arn}:*"
      }
    ])
  })
}

resource "aws_lambda_function" "this" {
  count            = var.enabled ? 1 : 0
  function_name    = local.name
  description      = "Emails monthly organization-specific cost analysis and optimization opportunities"
  role             = aws_iam_role.lambda[0].arn
  runtime          = "python3.13"
  handler          = "main.handler"
  filename         = archive_file.this[0].output_path
  source_code_hash = archive_file.this[0].output_base64sha256
  timeout          = 900
  memory_size      = 512

  environment {
    variables = {
      SENDER           = var.sender_email
      RECIPIENTS       = join(",", var.recipient_emails)
      PROJECT_NAME     = coalesce(var.display_name, var.project)
      ROLE_PREFIX      = var.project
      PAYER_ACCOUNT_ID = local.account_id
      REGIONS          = jsonencode(var.regions)
      TAG_KEYS         = jsonencode(var.tag_keys)
      AI_MODEL         = var.ai_model_id == null ? "" : var.ai_model_id
      HISTORY_BUCKET   = var.history_enabled ? aws_s3_bucket.history[0].id : ""
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda[0].name
  }
  tags = var.tags

  lifecycle {
    precondition {
      condition     = try(length(trimspace(var.sender_email)) > 0, false)
      error_message = "sender_email is required when the report is enabled."
    }
    precondition {
      condition     = length(var.recipient_emails) > 0
      error_message = "Set at least one recipient in recipient_emails."
    }
    precondition {
      condition     = length(var.regions) > 0
      error_message = "Set at least one Region to scan in regions."
    }
  }
  depends_on = [aws_iam_role_policy.lambda]
}

resource "aws_iam_role" "scheduler" {
  count = var.enabled ? 1 : 0
  name  = "${local.name}-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
      }
    }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy" "scheduler" {
  count = var.enabled ? 1 : 0
  name  = "invoke-cost-optimization-report"
  role  = aws_iam_role.scheduler[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.this[0].arn
    }]
  })
}

resource "aws_scheduler_schedule" "this" {
  count                        = var.enabled ? 1 : 0
  name                         = local.name
  schedule_expression          = var.schedule_expression
  schedule_expression_timezone = var.schedule_timezone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.this[0].arn
    role_arn = aws_iam_role.scheduler[0].arn
  }
  depends_on = [aws_iam_role_policy.scheduler]
}
