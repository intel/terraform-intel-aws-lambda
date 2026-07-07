variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name prefix for resources."
  type        = string
  default     = "intel-lambda-existing-vpc"
}

variable "vpc_id" {
  description = "ID of the existing VPC."
  type        = string
}

variable "subnet_ids" {
  description = "List of existing private subnet IDs within the VPC."
  type        = list(string)
}

variable "security_group_ids" {
  description = "List of existing security group IDs. If empty, a new one will be created."
  type        = list(string)
  default     = []
}

variable "owner_email" {
  description = "Email address of the resource owner for tagging purposes."
  type        = string
}

# ── S3 File-Processing Pipeline ───────────────────────────────────────────────

variable "input_bucket_name" {
  description = "Name of the S3 bucket for uploading input files."
  type        = string
  default     = "intel-lambda-input"
}

variable "output_bucket_name" {
  description = "Name of the S3 bucket where processed files are written."
  type        = string
  default     = "intel-lambda-output"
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