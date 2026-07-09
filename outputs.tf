################################################################################
# Lambda Function Outputs
################################################################################

output "lambda_function_arn" {
  description = "ARN of the Lambda function."
  value       = aws_lambda_function.this.arn
}

output "lambda_function_name" {
  description = "Name of the Lambda function."
  value       = aws_lambda_function.this.function_name
}

output "lambda_function_invoke_arn" {
  description = "Invoke ARN of the Lambda function."
  value       = aws_lambda_function.this.invoke_arn
}

output "lambda_function_version" {
  description = "Latest published version of the Lambda function."
  value       = aws_lambda_function.this.version
}

output "lambda_function_qualified_arn" {
  description = "Qualified ARN of the Lambda function."
  value       = aws_lambda_function.this.qualified_arn
}

################################################################################
# Capacity Provider Outputs
################################################################################

output "capacity_provider_arn" {
  description = "ARN of the Lambda Capacity Provider."
  value       = aws_lambda_capacity_provider.this.arn
}

output "capacity_provider_name" {
  description = "Name of the Lambda Capacity Provider."
  value       = aws_lambda_capacity_provider.this.name
}

################################################################################
# IAM Outputs
################################################################################

output "lambda_role_arn" {
  description = "ARN of the IAM role attached to the Lambda function."
  value       = var.create_iam_roles ? aws_iam_role.lambda[0].arn : var.lambda_execution_role_arn
}

output "lambda_role_name" {
  description = "Name of the IAM role attached to the Lambda function."
  value       = var.create_iam_roles ? aws_iam_role.lambda[0].name : ""
}

output "capacity_provider_role_arn" {
  description = "ARN of the IAM role for the Lambda Capacity Provider operator."
  value       = var.create_iam_roles ? aws_iam_role.capacity_provider[0].arn : var.capacity_provider_role_arn
}

output "capacity_provider_role_name" {
  description = "Name of the IAM role for the Lambda Capacity Provider operator."
  value       = var.create_iam_roles ? aws_iam_role.capacity_provider[0].name : ""
}

################################################################################
# S3 Outputs (populated when create_s3_buckets = true)
################################################################################

output "input_bucket_name" {
  description = "Name of the S3 input bucket (empty if S3 not enabled)."
  value       = var.create_s3_buckets ? aws_s3_bucket.input[0].id : ""
}

output "input_bucket_arn" {
  description = "ARN of the S3 input bucket (empty if S3 not enabled)."
  value       = var.create_s3_buckets ? aws_s3_bucket.input[0].arn : ""
}

output "output_bucket_name" {
  description = "Name of the S3 output bucket (empty if S3 not enabled)."
  value       = var.create_s3_buckets ? aws_s3_bucket.output[0].id : ""
}

output "output_bucket_arn" {
  description = "ARN of the S3 output bucket (empty if S3 not enabled)."
  value       = var.create_s3_buckets ? aws_s3_bucket.output[0].arn : ""
}

output "lambda_alias_arn" {
  description = "ARN of the Lambda alias used for S3 invocation (empty if S3 not enabled)."
  value       = var.create_s3_buckets ? aws_lambda_alias.live[0].arn : ""
}
