output "role_arn" {
  description = "ARN of the cost report reader role"
  value       = try(aws_iam_role.reader[0].arn, null)
}

output "role_name" {
  description = "Name of the cost report reader role"
  value       = try(aws_iam_role.reader[0].name, null)
}
