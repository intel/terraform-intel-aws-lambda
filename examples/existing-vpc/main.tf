################################################################################
# Example: Lambda with Managed Instances using an existing VPC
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
# Lambda Module
################################################################################

module "intel_lambda" {
  source = "../../"

  name              = var.name
  lambda_source_dir = "${path.module}/../../lambda"

  subnet_ids         = var.subnet_ids
  security_group_ids = local.security_group_ids

  # Intel 7i instance types only (default from module)
  # You can override with a subset if needed:
  # allowed_instance_types = ["m7i.xlarge", "c7i.xlarge", "r7i.xlarge"]

  # S3-triggered file-processing pipeline
  create_s3_buckets  = true
  input_bucket_name  = var.input_bucket_name
  output_bucket_name = var.output_bucket_name
  vpc_id             = var.vpc_id
  s3_trigger_suffix  = ".txt"

  lambda_timeout     = 300
  lambda_memory_size = 4096

  create_iam_roles              = var.create_iam_roles
  lambda_execution_role_arn     = var.lambda_execution_role_arn
  capacity_provider_role_arn    = var.capacity_provider_role_arn
  create_s3_public_access_block = var.create_s3_public_access_block

  tags = {
    Owner       = var.owner_email
    Terraform   = "true"
    Environment = "dev"
  }
}
