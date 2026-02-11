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

  enable_nat_gateway = true
  single_nat_gateway = true

  tags = {
    Example     = "new-vpc"
    Terraform   = "true"
    Environment = "dev"
  }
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

  tags = {
    Example     = "new-vpc"
    Terraform   = "true"
    Environment = "dev"
  }
}
