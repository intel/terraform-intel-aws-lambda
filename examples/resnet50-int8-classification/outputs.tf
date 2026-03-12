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
# AMD Managed Instance Lambda Outputs
################################################################################

output "amd_function_name" {
  description = "Name of the AMD managed instance Lambda function."
  value       = module.amd_lambda_managed.lambda_function_name
}

output "amd_function_arn" {
  description = "ARN of the AMD managed instance Lambda function."
  value       = module.amd_lambda_managed.lambda_function_arn
}

output "amd_capacity_provider_name" {
  description = "Name of the AMD Lambda Capacity Provider (AMD EPYC c7a)."
  value       = module.amd_lambda_managed.capacity_provider_name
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
  description = "Name of the S3 input bucket. Upload to managed/, amd/, or standard/ prefix."
  value       = module.intel_lambda_managed.input_bucket_name
}

output "output_bucket_name" {
  description = "Name of the S3 output bucket. Results appear under results/managed/, results/amd/, and results/standard/."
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

output "amd_alias_arn" {
  description = "ARN of the AMD managed Lambda alias used by S3 notification."
  value       = aws_lambda_alias.amd_live.arn
}
