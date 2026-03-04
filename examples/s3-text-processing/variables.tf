################################################################################
# General
################################################################################

variable "owner_email" {
  description = "Email address of the owner of this example deployment."
  type        = string
}

variable "region" {
  description = "AWS region to deploy resources into."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name prefix applied to every resource in this example."
  type        = string
}

variable "tags" {
  description = "Map of tags to apply to all resources."
  type        = map(string)
  default     = {}
}

################################################################################
# VPC
################################################################################

variable "vpc_id" {
  description = "ID of the existing VPC to deploy resources into."
  type        = string
}

variable "subnet_ids" {
  description = "List of existing private subnet IDs passed to the Lambda Capacity Provider."
  type        = list(string)
}

variable "security_group_ids" {
  description = "List of existing security group IDs passed to the Lambda Capacity Provider. If empty, a new security group will be created."
  type        = list(string)
  default     = []
}

################################################################################
# S3
################################################################################

variable "input_bucket_name" {
  description = "Override for the input S3 bucket name. Defaults to '<name>-input'."
  type        = string
  default     = ""
}

variable "output_bucket_name" {
  description = "Override for the output S3 bucket name. Defaults to '<name>-output'."
  type        = string
  default     = ""
}

variable "s3_force_destroy" {
  description = "Destroy buckets even when they contain objects. Set false in production."
  type        = bool
  default     = false
}

variable "s3_trigger_prefix" {
  description = "S3 key prefix filter for the Lambda trigger (e.g. 'uploads/'). Empty = all prefixes."
  type        = string
  default     = ""
}

variable "s3_trigger_suffix" {
  description = "S3 key suffix filter for the Lambda trigger (e.g. '.mp4'). Empty = all file types."
  type        = string
  default     = ""
}

################################################################################
# Lambda (passthrough overrides)
################################################################################

variable "extra_lambda_env_vars" {
  description = "Additional environment variables merged into the Lambda function. INPUT_BUCKET and OUTPUT_BUCKET are set automatically."
  type        = map(string)
  default     = {}
}