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
