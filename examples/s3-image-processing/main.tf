################################################################################
# Example: S3 Image Processing Pipeline (Container Image)
#
# Demonstrates real-world media processing on Intel 7i Managed Instances.
# Uses Pillow to resize, watermark, and convert images uploaded to S3.
# The Lambda function is packaged as a Docker container image.
################################################################################

locals {
  security_group_ids = length(var.security_group_ids) > 0 ? var.security_group_ids : [aws_security_group.lambda[0].id]
  ecr_repo_name      = "${var.name}-image-processor"
  image_tag          = "latest"
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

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

  tags = { Name = "${var.name}-lambda-sg" }
}

################################################################################
# ECR Repository
################################################################################

resource "aws_ecr_repository" "this" {
  name                 = local.ecr_repo_name
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = merge(var.tags, { Name = local.ecr_repo_name })
}

################################################################################
# Docker Build & Push
################################################################################

resource "null_resource" "docker_build_push" {
  triggers = {
    dockerfile = filemd5("${path.module}/Dockerfile")
    handler    = filemd5("${path.module}/app/handler.py")
    reqs       = filemd5("${path.module}/app/requirements.txt")
  }

  provisioner "local-exec" {
    command = <<-EOT
      aws ecr get-login-password --region ${data.aws_region.current.name} \
        | docker login --username AWS --password-stdin \
          ${data.aws_caller_identity.current.account_id}.dkr.ecr.${data.aws_region.current.name}.amazonaws.com

      docker build --platform linux/amd64 \
        -t ${aws_ecr_repository.this.repository_url}:${local.image_tag} \
        ${path.module}

      docker push ${aws_ecr_repository.this.repository_url}:${local.image_tag}
    EOT
  }

  depends_on = [aws_ecr_repository.this]
}

# Retrieve the pushed image digest so Lambda updates when the image changes
data "aws_ecr_image" "this" {
  repository_name = aws_ecr_repository.this.name
  image_tag       = local.image_tag

  depends_on = [null_resource.docker_build_push]
}

################################################################################
# Lambda Module (Container Image mode)
################################################################################

module "intel_lambda" {
  source = "../../"

  name              = var.name
  package_type      = "Image"
  image_uri         = "${aws_ecr_repository.this.repository_url}:${local.image_tag}@${data.aws_ecr_image.this.image_digest}"

  subnet_ids         = var.subnet_ids
  security_group_ids = local.security_group_ids

  lambda_timeout     = 300
  lambda_memory_size = 4096

  # S3-triggered pipeline
  create_s3_buckets  = true
  input_bucket_name  = var.input_bucket_name
  output_bucket_name = var.output_bucket_name
  s3_force_destroy   = true

  lambda_environment_variables = {
    THUMBNAIL_SIZE = tostring(var.thumbnail_size)
    WATERMARK_TEXT = var.watermark_text
    OUTPUT_FORMAT  = var.output_format
  }

  tags = merge(var.tags, {
    Owner       = var.owner_email
    Terraform   = "true"
    Environment = "dev"
    Workload    = "image-processing"
  })

  depends_on = [null_resource.docker_build_push]
}
