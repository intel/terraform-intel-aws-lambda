variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name prefix for resources."
  type        = string
  default     = "intel-lambda-new-vpc"
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC."
  type        = string
  default     = "10.0.0.0/16"
}

################################################################################
# IAM Configuration
################################################################################

variable "create_iam_roles" {
  description = "Whether to create IAM roles. Set to false in corporate environments where iam:CreateRole is denied; supply existing role ARNs via lambda_execution_role_arn and capacity_provider_role_arn."
  type        = bool
  default     = true
}

variable "lambda_execution_role_arn" {
  description = "ARN of an existing IAM execution role for the Lambda function. Required when create_iam_roles = false."
  type        = string
  default     = ""
}

variable "capacity_provider_role_arn" {
  description = "ARN of an existing IAM operator role for the Lambda capacity provider. Required when create_iam_roles = false."
  type        = string
  default     = ""
}

variable "create_s3_public_access_block" {
  description = "Whether to create aws_s3_bucket_public_access_block resources. Set to false if an SCP already enforces and denies s3:PutPublicAccessBlock."
  type        = bool
  default     = true
}
