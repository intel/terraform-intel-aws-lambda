################################################################################
# Intel AWS Instances
################################################################################

variable "allowed_instance_types" {
  description = "List of allowed EC2 instance types for Managed Instances. Defaults to Intel 7i instance types."
  type        = list(string)
  default = [
    "m7i.xlarge",
    "m7i.2xlarge",
    "m7i.4xlarge",
    "m7i.8xlarge",
    "m7i.12xlarge",
    "m7i.16xlarge",
    "m7i.24xlarge",
    "m7i.48xlarge",
    "c7i.xlarge",
    "c7i.2xlarge",
    "c7i.4xlarge",
    "c7i.8xlarge",
    "c7i.12xlarge",
    "c7i.16xlarge",
    "c7i.24xlarge",
    "c7i.48xlarge",
    "r7i.xlarge",
    "r7i.2xlarge",
    "r7i.4xlarge",
    "r7i.8xlarge",
    "r7i.12xlarge",
    "r7i.16xlarge",
    "r7i.24xlarge",
    "r7i.48xlarge",
    "r7iz.xlarge",
    "r7iz.2xlarge",
    "r7iz.4xlarge",
    "r7iz.8xlarge",
    "r7iz.12xlarge",
    "r7iz.16xlarge",
    "r7iz.32xlarge",
  ]
}

################################################################################
# Variables
################################################################################

variable "name" {
  description = "Name prefix for all resources created by this module."
  type        = string
}

variable "lambda_function_name" {
  description = "Name of the Lambda function. Defaults to var.name if not specified."
  type        = string
  default     = ""
}

variable "lambda_description" {
  description = "Description of the Lambda function."
  type        = string
  default     = "Lambda function deployed with Managed Instances (Capacity Provider)"
}

variable "lambda_handler" {
  description = "Lambda function handler entry point."
  type        = string
  default     = "index.handler"
}

variable "lambda_runtime" {
  description = "Lambda function runtime."
  type        = string
  default     = "python3.14"
}

variable "lambda_timeout" {
  description = "Lambda function timeout in seconds."
  type        = number
  default     = 30
}

variable "lambda_memory_size" {
  description = "Lambda function memory size in MB."
  type        = number
  default     = 4096
}

variable "lambda_source_dir" {
  description = "Path to the directory containing the Lambda function source code. Required when package_type = 'Zip'."
  type        = string
  default     = ""
}

################################################################################
# Container Image Configuration
################################################################################

variable "package_type" {
  description = "Lambda deployment package type: 'Zip' or 'Image'."
  type        = string
  default     = "Zip"

  validation {
    condition     = contains(["Zip", "Image"], var.package_type)
    error_message = "package_type must be 'Zip' or 'Image'."
  }
}

variable "image_uri" {
  description = "ECR image URI for the Lambda function. Required when package_type = 'Image'."
  type        = string
  default     = ""
}

variable "image_command" {
  description = "Override the container image CMD (entrypoint handler). Example: ['app.handler.handler']"
  type        = list(string)
  default     = null
}

variable "lambda_environment_variables" {
  description = "Map of environment variables for the Lambda function."
  type        = map(string)
  default     = {}
}

################################################################################
# VPC Configuration
################################################################################

variable "subnet_ids" {
  description = "List of subnet IDs for the Lambda Capacity Provider VPC configuration."
  type        = list(string)
}

variable "security_group_ids" {
  description = "List of security group IDs for the Lambda Capacity Provider VPC configuration."
  type        = list(string)
}

################################################################################
# Capacity Provider Configuration
################################################################################

variable "capacity_provider_name" {
  description = "Name for the Lambda Capacity Provider. Defaults to var.name if not specified."
  type        = string
  default     = ""
}

variable "capacity_provider_max_vcpu_count" {
  description = "Maximum number of vCPUs the Lambda Capacity Provider may scale to."
  type        = number
  default     = 12
}

variable "capacity_provider_scaling_mode" {
  description = "Scaling mode for the Lambda Capacity Provider. Valid values: 'Auto' or 'Manual'."
  type        = string
  default     = "Manual"

  validation {
    condition     = contains(["Auto", "Manual"], var.capacity_provider_scaling_mode)
    error_message = "capacity_provider_scaling_mode must be 'Auto' or 'Manual'."
  }
}

variable "per_execution_environment_max_concurrency" {
  description = "Maximum number of concurrent invocations per execution environment. Set to 1 for CPU-bound workloads (e.g. inference) to prevent concurrent processes from competing for vCPUs. Defaults to null (uses the Lambda service default of 16 for Python)."
  type        = number
  default     = null
}

variable "capacity_provider_scaling_policies" {
  description = "List of scaling policies for the Lambda Capacity Provider. Only applied when scaling_mode = 'Manual'. Each policy: { predefined_metric_type = string, target_value = number }. Valid predefined_metric_type: 'LambdaCapacityProviderAverageCPUUtilization'."
  type = list(object({
    predefined_metric_type = string
    target_value           = number
  }))
  default = [
    {
      predefined_metric_type = "LambdaCapacityProviderAverageCPUUtilization"
      target_value           = 70
    }
  ]
}

################################################################################
# S3 Configuration (optional media pipeline)
################################################################################

variable "create_s3_buckets" {
  description = "Whether to create S3 input/output buckets and wire up the Lambda trigger."
  type        = bool
  default     = false
}

variable "input_bucket_name" {
  description = "Name for the S3 input bucket. Defaults to '<name>-input'."
  type        = string
  default     = ""
}

variable "output_bucket_name" {
  description = "Name for the S3 output bucket. Defaults to '<name>-output'."
  type        = string
  default     = ""
}

variable "s3_force_destroy" {
  description = "Allow Terraform to destroy S3 buckets even when they contain objects."
  type        = bool
  default     = false
}

variable "create_s3_notification" {
  description = "Whether to create the S3 bucket notification trigger. Set to false when the caller manages notifications externally (e.g. combined multi-function notifications)."
  type        = bool
  default     = true
}

variable "s3_trigger_prefix" {
  description = "S3 key prefix filter for the Lambda trigger (e.g. 'uploads/'). Empty = all prefixes."
  type        = string
  default     = ""
}

variable "s3_trigger_suffix" {
  description = "S3 key suffix filter for the Lambda trigger (e.g. '.txt'). Empty = all file types."
  type        = string
  default     = ""
}

################################################################################
# Tags
################################################################################

variable "tags" {
  description = "Map of tags to apply to all resources."
  type        = map(string)
  default     = {}
}

variable "vpc_id" {
  description = "VPC ID required when create_s3_buckets = true, used to create the Lambda VPC endpoint for S3 trigger validation."
  type        = string
  default     = ""
}

################################################################################
# IAM Configuration
################################################################################

variable "create_iam_roles" {
  description = "Whether to create IAM roles for Lambda execution and the capacity provider operator. Set to false in corporate environments where iam:CreateRole and iam:AttachRolePolicy are denied; provide existing role ARNs via lambda_execution_role_arn and capacity_provider_role_arn instead."
  type        = bool
  default     = true
}

variable "lambda_execution_role_arn" {
  description = "ARN of an existing IAM role to use as the Lambda execution role. Required when create_iam_roles = false. The role must trust lambda.amazonaws.com and have sufficient permissions (AWSLambdaBasicExecutionRole, AWSLambdaVPCAccessExecutionRole, AmazonEC2FullAccess, plus S3 read/write if create_s3_buckets = true)."
  type        = string
  default     = ""
}

variable "capacity_provider_role_arn" {
  description = "ARN of an existing IAM role to use as the Lambda capacity provider operator role. Required when create_iam_roles = false. The role must trust lambda.amazonaws.com and have lambda:GetFunction, lambda:GetFunctionConfiguration, lambda:UpdateFunctionConfiguration, and AmazonEC2FullAccess."
  type        = string
  default     = ""
}

variable "create_s3_public_access_block" {
  description = "Whether to create aws_s3_bucket_public_access_block resources. Set to false in environments where an SCP already enforces public access blocking and explicitly denies the s3:PutPublicAccessBlock API call."
  type        = bool
  default     = true
}