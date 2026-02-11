################################################################################
# VPC Outputs
################################################################################

output "vpc_id" {
  description = "The ID of the VPC."
  value       = module.vpc.vpc_id
}

output "private_subnets" {
  description = "List of private subnet IDs."
  value       = module.vpc.private_subnets
}

output "public_subnets" {
  description = "List of public subnet IDs."
  value       = module.vpc.public_subnets
}

################################################################################
# Lambda Outputs
################################################################################

output "lambda_function_arn" {
  description = "ARN of the Lambda function."
  value       = module.intel_lambda.lambda_function_arn
}

output "lambda_function_name" {
  description = "Name of the Lambda function."
  value       = module.intel_lambda.lambda_function_name
}

output "capacity_provider_arn" {
  description = "ARN of the Lambda Capacity Provider."
  value       = module.intel_lambda.capacity_provider_arn
}

output "capacity_provider_name" {
  description = "Name of the Lambda Capacity Provider."
  value       = module.intel_lambda.capacity_provider_name
}

output "lambda_role_arn" {
  description = "ARN of the Lambda execution role."
  value       = module.intel_lambda.lambda_role_arn
}
