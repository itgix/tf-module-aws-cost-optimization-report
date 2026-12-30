// Read-only role in a member account, assumed by the report Lambda (../report) in the management
// account to list EBS volumes, snapshots, Elastic IPs and log groups.
// The role name is a contract with the report: <project>-cost-report-reader.

resource "aws_iam_role" "reader" {
  count = var.enabled ? 1 : 0

  name = "${var.project}-cost-report-reader"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${var.management_account_id}:root" }
      Action    = "sts:AssumeRole"
      // only the report Lambda's role, not the whole management account
      Condition = {
        ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::${var.management_account_id}:role/${var.project}-cost-optimization-report" }
      }
    }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy" "reader" {
  count = var.enabled ? 1 : 0

  name = "cost-report-read"
  role = aws_iam_role.reader[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ec2:DescribeAddresses", "ec2:DescribeVolumes", "ec2:DescribeSnapshots", "logs:DescribeLogGroups"]
      Resource = "*"
    }]
  })
}
