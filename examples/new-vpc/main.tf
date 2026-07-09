################################################################################
# Example: Lambda with Managed Instances using a new VPC
#
# Creates a new VPC using the terraform-aws-modules/vpc/aws module,
# then deploys a Lambda function with a Capacity Provider on Intel 7i instances.
################################################################################

data "aws_availability_zones" "available" {}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, 3)
}

################################################################################
# VPC Module
################################################################################

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.0"

  name = var.name
  cidr = var.vpc_cidr

  azs             = local.azs
  private_subnets = [for k, v in local.azs : cidrsubnet(var.vpc_cidr, 8, k)]
  public_subnets  = [for k, v in local.azs : cidrsubnet(var.vpc_cidr, 8, k + 4)]

  # NAT Gateway disabled by default — costs ~$32/month per AZ.
  # Enable if your Lambda function needs outbound internet access beyond S3.
  enable_nat_gateway = false

  tags = {
    Example     = "new-vpc"
    Terraform   = "true"
    Environment = "dev"
  }
}

################################################################################
# S3 Gateway VPC Endpoint (free) — allows Lambda in private subnets to reach S3
################################################################################

data "aws_region" "current" {}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${data.aws_region.current.name}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = module.vpc.private_route_table_ids

  tags = { Name = "${var.name}-s3-endpoint" }
}

################################################################################
# Security Group for Lambda
################################################################################

resource "aws_security_group" "lambda" {
  name        = "${var.name}-lambda-sg"
  description = "Security group for Lambda Managed Instances"
  vpc_id      = module.vpc.vpc_id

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

  subnet_ids         = module.vpc.private_subnets
  security_group_ids = [aws_security_group.lambda.id]

  # Intel 7i instance types only (default from module)
  # You can override with a subset if needed:
  # allowed_instance_types = ["m7i.xlarge", "c7i.xlarge", "r7i.xlarge"]

  create_iam_roles              = var.create_iam_roles
  lambda_execution_role_arn     = var.lambda_execution_role_arn
  capacity_provider_role_arn    = var.capacity_provider_role_arn
  create_s3_public_access_block = var.create_s3_public_access_block

  tags = {
    Example     = "new-vpc"
    Terraform   = "true"
    Environment = "dev"
  }
}
