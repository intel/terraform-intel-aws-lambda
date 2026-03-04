################################################################################
# Example: S3 File-Processing Pipeline using an existing VPC
#
# This example delegates ALL S3 resources (buckets, permissions, triggers,
# IAM policy) to the root module by setting  create_s3_buckets = true .
# It only needs to manage the VPC / security-group plumbing locally.
################################################################################

locals {
  # If no security group IDs are provided, create a new one
  security_group_ids = length(var.security_group_ids) > 0 ? var.security_group_ids : [aws_security_group.lambda[0].id]
}

################################################################################
# Security Group (created only if none provided)
################################################################################

resource "aws_security_group" "lambda" {
  count = length(var.security_group_ids) == 0 ? 1 : 0

  name        = "${var.name}-lambda-sg"
  description = "Security group for Lambda Managed Instances"
  vpc_id      = var.vpc_id

  egress {
    description = "Allow all outbound traffic"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "${var.name}-lambda-sg"
  }
}

################################################################################
# Root Module — Lambda + Capacity Provider + S3 Pipeline
################################################################################

module "intel_lambda" {
  source = "../../"

  name              = var.name
  lambda_source_dir = "${path.module}/lambda"

  subnet_ids         = var.subnet_ids
  security_group_ids = local.security_group_ids

  lambda_handler     = "index.handler"
  lambda_runtime     = "python3.14"
  lambda_timeout     = 300
  lambda_memory_size = 4096

  # S3-triggered file-processing pipeline (managed by root module)
  create_s3_buckets  = true
  input_bucket_name  = var.input_bucket_name
  output_bucket_name = var.output_bucket_name
  s3_force_destroy   = var.s3_force_destroy
  s3_trigger_prefix  = var.s3_trigger_prefix
  s3_trigger_suffix  = var.s3_trigger_suffix

  lambda_environment_variables = var.extra_lambda_env_vars

  tags = {
    Owner       = var.owner_email
    Terraform   = "true"
    Environment = "dev"
  }
}
