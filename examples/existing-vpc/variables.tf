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