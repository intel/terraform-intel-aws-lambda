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
  default     = "intel-lambda-resnet50"
}

variable "tags" {
  description = "Map of tags to apply to all resources."
  type        = map(string)
  default     = {}
}

################################################################################
# VPC
#
# This example provisions its own minimal VPC (single AZ, 1 public + 1 private
# subnet, 1 Internet Gateway, no NAT Gateway). A free S3 Gateway VPC Endpoint
# is attached to the private subnet's route table so the Lambda function can
# reach S3 without NAT. No VPC inputs are required.
################################################################################

variable "vpc_cidr" {
  description = "CIDR block for the VPC created by this example."
  type        = string
  default     = "10.0.0.0/16"
}

variable "allowed_ingress_cidrs" {
  description = "List of CIDR blocks allowed inbound (all protocols/ports) to the Lambda security group. Set to [] to disable inbound rules."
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
  description = "Name of the S3 output bucket for classification results."
  type        = string
  default     = ""
}

################################################################################
# Workload
################################################################################

variable "inference_iterations" {
  description = "Number of inference iterations per instance. Higher values amplify the AMX compute advantage."
  type        = number
  default     = 10
}

variable "batch_size" {
  description = "Number of images per forward pass (BSX INT8 batched inference). Higher values amortise per-batch overhead."
  type        = number
  default     = 4
}

variable "num_instances" {
  description = "Number of concurrent inference instances (threads). Set to match vCPU count of the backing EC2 instance for full utilisation."
  type        = number
  default     = 4
}
