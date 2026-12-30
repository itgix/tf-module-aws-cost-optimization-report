output "function_name" {
  description = "Name of the report Lambda"
  value       = try(aws_lambda_function.this[0].function_name, null)
}

output "function_arn" {
  description = "ARN of the report Lambda"
  value       = try(aws_lambda_function.this[0].arn, null)
}

output "role_arn" {
  description = "ARN of the report Lambda role, trusted by the reader roles"
  value       = try(aws_iam_role.lambda[0].arn, null)
}

output "history_bucket_name" {
  description = "Name of the history bucket"
  value       = try(aws_s3_bucket.history[0].id, null)
}
