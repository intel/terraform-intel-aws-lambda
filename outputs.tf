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
  value       = aws_iam_role.lambda.arn
}

output "lambda_role_name" {
  description = "Name of the IAM role attached to the Lambda function."
  value       = aws_iam_role.lambda.name
}

output "capacity_provider_role_arn" {
  description = "ARN of the IAM role for the Lambda Capacity Provider operator."
  value       = aws_iam_role.capacity_provider.arn
}

output "capacity_provider_role_name" {
  description = "Name of the IAM role for the Lambda Capacity Provider operator."
  value       = aws_iam_role.capacity_provider.name
}
