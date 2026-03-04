################################################################################
# Lambda Outputs (forwarded from root module)
################################################################################

output "lambda_function_name" {
  description = "Name of the Lambda function."
  value       = module.intel_lambda.lambda_function_name
}

output "lambda_function_arn" {
  description = "ARN of the Lambda function."
  value       = module.intel_lambda.lambda_function_arn
}

output "lambda_function_invoke_arn" {
  description = "Invoke ARN of the Lambda function."
  value       = module.intel_lambda.lambda_function_invoke_arn
}

output "lambda_role_arn" {
  description = "ARN of the Lambda execution IAM role."
  value       = module.intel_lambda.lambda_role_arn
}

output "capacity_provider_arn" {
  description = "ARN of the Lambda Capacity Provider."
  value       = module.intel_lambda.capacity_provider_arn
}

################################################################################
# S3 Outputs
################################################################################

output "input_bucket_name" {
  description = "Name of the S3 input bucket."
  value       = module.intel_lambda.input_bucket_name
}

output "input_bucket_arn" {
  description = "ARN of the S3 input bucket."
  value       = module.intel_lambda.input_bucket_arn
}

output "output_bucket_name" {
  description = "Name of the S3 output bucket."
  value       = module.intel_lambda.output_bucket_name
}

output "output_bucket_arn" {
  description = "ARN of the S3 output bucket."
  value       = module.intel_lambda.output_bucket_arn
}

output "lambda_alias_arn" {
  description = "ARN of the Lambda alias used by S3 notification."
  value       = module.intel_lambda.lambda_alias_arn
}