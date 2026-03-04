################################################################################
# Lambda Outputs
################################################################################

output "lambda_function_name" {
  description = "Name of the Lambda function."
  value       = module.intel_lambda.lambda_function_name
}

output "lambda_function_arn" {
  description = "ARN of the Lambda function."
  value       = module.intel_lambda.lambda_function_arn
}

output "capacity_provider_name" {
  description = "Name of the Lambda Capacity Provider."
  value       = module.intel_lambda.capacity_provider_name
}

################################################################################
# ECR Outputs
################################################################################

output "ecr_repository_url" {
  description = "URL of the ECR repository."
  value       = aws_ecr_repository.this.repository_url
}

################################################################################
# S3 Outputs
################################################################################

output "input_bucket_name" {
  description = "Name of the S3 input bucket."
  value       = module.intel_lambda.input_bucket_name
}

output "output_bucket_name" {
  description = "Name of the S3 output bucket."
  value       = module.intel_lambda.output_bucket_name
}

output "lambda_alias_arn" {
  description = "ARN of the Lambda alias used by S3 notification."
  value       = module.intel_lambda.lambda_alias_arn
}
