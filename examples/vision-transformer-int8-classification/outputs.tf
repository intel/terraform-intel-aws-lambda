################################################################################
# Managed Instance Lambda Outputs
################################################################################

output "managed_function_name" {
  description = "Name of the managed instance Lambda function."
  value       = module.intel_lambda_managed.lambda_function_name
}

output "managed_function_arn" {
  description = "ARN of the managed instance Lambda function."
  value       = module.intel_lambda_managed.lambda_function_arn
}

output "capacity_provider_name" {
  description = "Name of the Lambda Capacity Provider (Intel Xeon 7i)."
  value       = module.intel_lambda_managed.capacity_provider_name
}

################################################################################
# Standard Lambda Outputs
################################################################################

output "standard_function_name" {
  description = "Name of the standard serverless Lambda function."
  value       = aws_lambda_function.standard.function_name
}

output "standard_function_arn" {
  description = "ARN of the standard serverless Lambda function."
  value       = aws_lambda_function.standard.arn
}

################################################################################
# ECR Outputs
################################################################################

output "ecr_repository_url" {
  description = "URL of the ECR repository (shared by both functions)."
  value       = aws_ecr_repository.this.repository_url
}

################################################################################
# S3 Outputs
################################################################################

output "input_bucket_name" {
  description = "Name of the S3 input bucket. Upload videos to managed/ or standard/ prefix."
  value       = module.intel_lambda_managed.input_bucket_name
}

output "output_bucket_name" {
  description = "Name of the S3 output bucket. Results and transcoded videos appear under results/managed/ and results/standard/."
  value       = module.intel_lambda_managed.output_bucket_name
}

output "managed_alias_arn" {
  description = "ARN of the managed Lambda alias used by S3 notification."
  value       = module.intel_lambda_managed.lambda_alias_arn
}

output "standard_alias_arn" {
  description = "ARN of the standard Lambda alias used by S3 notification."
  value       = aws_lambda_alias.standard_live.arn
}
