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

variable "capacity_provider_max_vcpu_count" {
  description = "Maximum vCPUs for the Lambda capacity provider. 3 × m7i.xlarge = 12 vCPUs."
  type        = number
  default     = 12
}

variable "per_execution_environment_max_concurrency" {
  description = "Maximum concurrent invocations per execution environment. Set to 1 for CPU-bound inference to prevent vCPU contention from the multi-process concurrency model introduced at GA (Nov 30 2025)."
  type        = number
  default     = 1
}

variable "capacity_provider_scaling_mode" {
  description = "Scaling mode for the Lambda capacity provider. 'Manual' keeps a fixed number of instances."
  type        = string
  default     = "Manual"
}

variable "allowed_instance_types" {
  description = "EC2 instance types the Lambda capacity provider may use. Change to any Intel Xeon instance (e.g. m7i.2xlarge, c7i.xlarge)."
  type        = list(string)
  default     = ["m7i.xlarge"]
}

################################################################################
# IAM Configuration
################################################################################

variable "create_iam_roles" {
  description = "Whether to create IAM roles. Set to false in corporate environments where iam:CreateRole and iam:AttachRolePolicy are denied; provide existing role ARNs via the *_role_arn variables instead."
  type        = bool
  default     = true
}

variable "lambda_execution_role_arn" {
  description = "ARN of an existing IAM execution role for the managed Lambda. Required when create_iam_roles = false."
  type        = string
  default     = ""
}

variable "capacity_provider_role_arn" {
  description = "ARN of an existing IAM operator role for the managed Lambda capacity provider. Required when create_iam_roles = false."
  type        = string
  default     = ""
}

variable "standard_lambda_role_arn" {
  description = "ARN of an existing IAM execution role for the standard serverless Lambda. Required when create_iam_roles = false."
  type        = string
  default     = ""
}

variable "create_s3_public_access_block" {
  description = "Whether to create aws_s3_bucket_public_access_block resources. Set to false in environments where an SCP already enforces public access blocking and explicitly denies s3:PutPublicAccessBlock."
  type        = bool
  default     = true
}
