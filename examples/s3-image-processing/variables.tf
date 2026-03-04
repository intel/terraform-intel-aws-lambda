################################################################################
# General
################################################################################

variable "owner_email" {
  description = "Email address of the resource owner for tagging."
  type        = string
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name prefix for all resources."
  type        = string
  default     = "intel-lambda-image"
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
  description = "ID of the existing VPC."
  type        = string
}

variable "subnet_ids" {
  description = "List of existing private subnet IDs."
  type        = list(string)
}

variable "security_group_ids" {
  description = "List of existing security group IDs. If empty, a new one is created."
  type        = list(string)
  default     = []
}

################################################################################
# S3
################################################################################

variable "input_bucket_name" {
  description = "Name of the S3 input bucket for uploading images."
  type        = string
  default     = ""
}

variable "output_bucket_name" {
  description = "Name of the S3 output bucket for processed images."
  type        = string
  default     = ""
}

################################################################################
# Image Processing
################################################################################

variable "thumbnail_size" {
  description = "Maximum dimension (px) for generated thumbnails."
  type        = number
  default     = 256
}

variable "watermark_text" {
  description = "Text to overlay as a watermark."
  type        = string
  default     = "Intel 7i Lambda"
}

variable "output_format" {
  description = "Output image format (JPEG, PNG, WEBP)."
  type        = string
  default     = "JPEG"
}
