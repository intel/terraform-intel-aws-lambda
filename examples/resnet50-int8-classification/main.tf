################################################################################
# Example: ResNet-50 v1.5 INT8 Classification — Managed Instance vs Standard
#
# Deploys TWO Lambda functions running identical ResNet-50 v1.5 INT8 image
# classification via OpenVINO Runtime:
#   1. Managed Instance Lambda (Intel Xeon 7i) — via the root module
#   2. Standard Serverless Lambda — inline resource (no capacity provider)
#
# Both share the same container image, S3 input/output buckets, and code.
# Uploads to the "managed/" prefix trigger the managed instance function;
# uploads to "standard/" trigger the standard serverless function.
# Results (with granular timing metrics) land in the shared output bucket
# under "results/managed/" and "results/standard/" for comparison.
#

locals {
  ecr_repo_name = "${var.name}-resnet50-int8"
  image_tag     = "latest"
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}
data "aws_availability_zones" "available" {}

################################################################################
# VPC (single-AZ, bare minimum: 1 public + 1 private subnet, 1 IGW)
#
# No NAT Gateway: the Lambda function's only runtime egress is to S3, which is
# served by a free S3 Gateway VPC Endpoint (below). The container image is
# pulled by the Lambda service itself (outside the customer VPC) and log
# delivery to CloudWatch Logs likewise bypasses the function's ENI, so no
# NAT / ECR / Logs interface endpoints are required.
################################################################################

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, 1)
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 6.0"

  name = "${var.name}-vpc"
  cidr = var.vpc_cidr

  azs             = local.azs
  private_subnets = [for k, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, k)]
  public_subnets  = [for k, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, k + 4)]

  enable_nat_gateway = false

  tags = merge(var.tags, {
    Name        = "${var.name}-vpc"
    Workload    = "resnet50-int8-classification"
    Terraform   = "true"
    Environment = "dev"
  })
}

################################################################################
# S3 Gateway VPC Endpoint (free) — replaces the NAT Gateway for S3 egress
################################################################################

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${data.aws_region.current.id}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = module.vpc.private_route_table_ids

  tags = merge(var.tags, { Name = "${var.name}-s3-endpoint" })
}

################################################################################
# Security Group for Lambda (always created)
################################################################################

resource "aws_security_group" "lambda" {
  name        = "${var.name}-lambda-sg"
  description = "Security group for Lambda Managed Instances"
  vpc_id      = module.vpc.vpc_id

  dynamic "ingress" {
    for_each = length(var.allowed_ingress_cidrs) > 0 ? [1] : []
    content {
      description = "Allow inbound from allowed CIDR blocks"
      from_port   = 0
      to_port     = 0
      protocol    = "-1"
      cidr_blocks = var.allowed_ingress_cidrs
    }
  }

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
    interpreter = ["/bin/bash", "-c"]
    command     = "set -e && aws ecr get-login-password --region ${data.aws_region.current.id} | docker login --username AWS --password-stdin ${data.aws_caller_identity.current.account_id}.dkr.ecr.${data.aws_region.current.id}.amazonaws.com && docker build --platform linux/amd64 --provenance=false -t ${aws_ecr_repository.this.repository_url}:${local.image_tag} ${path.module} && for i in 1 2 3 4 5; do docker push ${aws_ecr_repository.this.repository_url}:${local.image_tag} && break || echo 'Push attempt $i failed, retrying in 10s...' && sleep 10; done"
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
# 1) Managed Instance Lambda (Intel Xeon 7i) — via root module
################################################################################

module "intel_lambda_managed" {
  source = "../../"
  vpc_id = module.vpc.vpc_id

  name         = "${var.name}-managed"
  package_type = "Image"
  image_uri    = "${aws_ecr_repository.this.repository_url}@${data.aws_ecr_image.this.image_digest}"

  subnet_ids         = module.vpc.private_subnets
  security_group_ids = [aws_security_group.lambda.id]

  allowed_instance_types = ["m7i.xlarge"]

  lambda_timeout     = 300
  lambda_memory_size = 6144

  # S3-triggered pipeline — buckets + alias + permission + VPC endpoint
  create_s3_buckets      = true
  create_s3_notification = false # handled by combined_s3_notification below
  input_bucket_name      = var.input_bucket_name
  output_bucket_name     = var.output_bucket_name
  s3_force_destroy       = true

  lambda_environment_variables = {
    EXECUTION_MODE       = "managed"
    INFERENCE_ITERATIONS = tostring(var.inference_iterations)
    BATCH_SIZE           = tostring(var.batch_size)
    NUM_INSTANCES        = tostring(var.num_instances)
  }

  tags = merge(var.tags, {
    Owner       = var.owner_email
    Terraform   = "true"
    Environment = "dev"
    Workload    = "resnet50-int8-classification"
    Mode        = "managed-instance"
  })

  depends_on = [null_resource.docker_build_push]
}

################################################################################
# 2) Standard Serverless Lambda (no capacity provider)
################################################################################

# --- IAM Role ---

resource "aws_iam_role" "standard_lambda" {
  name = "${var.name}-standard-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "standard_basic" {
  role       = aws_iam_role.standard_lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "standard_s3" {
  name = "${var.name}-standard-s3-policy"
  role = aws_iam_role.standard_lambda.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadInputBucket"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket"]
        Resource = [
          module.intel_lambda_managed.input_bucket_arn,
          "${module.intel_lambda_managed.input_bucket_arn}/*",
        ]
      },
      {
        Sid    = "WriteOutputBucket"
        Effect = "Allow"
        Action = ["s3:PutObject", "s3:PutObjectAcl"]
        Resource = [
          module.intel_lambda_managed.output_bucket_arn,
          "${module.intel_lambda_managed.output_bucket_arn}/*",
        ]
      },
    ]
  })
}

# --- Lambda Function ---

resource "aws_lambda_function" "standard" {
  function_name = "${var.name}-standard"
  description   = "Standard serverless Lambda for ResNet-50 INT8 classification (comparison baseline)"
  role          = aws_iam_role.standard_lambda.arn
  package_type  = "Image"
  image_uri     = "${aws_ecr_repository.this.repository_url}@${data.aws_ecr_image.this.image_digest}"
  timeout       = 300
  memory_size   = 6144
  architectures = ["x86_64"]
  publish       = true

  environment {
    variables = {
      INPUT_BUCKET         = module.intel_lambda_managed.input_bucket_name
      OUTPUT_BUCKET        = module.intel_lambda_managed.output_bucket_name
      EXECUTION_MODE       = "standard"
      INFERENCE_ITERATIONS = tostring(var.inference_iterations)
      BATCH_SIZE           = tostring(var.batch_size)
      NUM_INSTANCES        = tostring(var.num_instances)
    }
  }

  tags = merge(var.tags, {
    Owner       = var.owner_email
    Terraform   = "true"
    Environment = "dev"
    Workload    = "resnet50-int8-classification"
    Mode        = "standard-serverless"
  })

  depends_on = [null_resource.docker_build_push]
}

# --- Alias + Permission for S3 trigger ---

resource "aws_lambda_alias" "standard_live" {
  name             = "live"
  function_name    = aws_lambda_function.standard.function_name
  function_version = aws_lambda_function.standard.version
}

resource "aws_lambda_permission" "standard_allow_s3" {
  statement_id   = "AllowS3Invoke"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.standard.function_name
  qualifier      = aws_lambda_alias.standard_live.name
  principal      = "s3.amazonaws.com"
  source_arn     = module.intel_lambda_managed.input_bucket_arn
  source_account = data.aws_caller_identity.current.account_id
}

################################################################################
# Combined S3 Bucket Notification
#
# Overrides the module's single-function notification with a combined config
# that routes uploads by key prefix:
#   managed/*  → Intel Managed Instance Lambda alias
#   standard/* → Standard Serverless Lambda alias
################################################################################

resource "null_resource" "combined_s3_notification" {
  triggers = {
    bucket       = module.intel_lambda_managed.input_bucket_name
    managed_arn  = module.intel_lambda_managed.lambda_alias_arn
    standard_arn = aws_lambda_alias.standard_live.arn
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -e
      REGION="${data.aws_region.current.id}"
      BUCKET="${module.intel_lambda_managed.input_bucket_name}"
      MANAGED_ARN="${module.intel_lambda_managed.lambda_alias_arn}"
      MANAGED_FUNC="${module.intel_lambda_managed.lambda_function_name}"
      MANAGED_ALIAS="live"
      STANDARD_FUNC="${aws_lambda_function.standard.function_name}"
      STANDARD_ALIAS="live"
      STANDARD_ARN="${aws_lambda_alias.standard_live.arn}"

      wait_for_active() {
        local FUNC="$1" ALIAS="$2" LABEL="$3"
        echo "Waiting for $LABEL Lambda ($FUNC:$ALIAS) to become Active..."
        for i in $(seq 1 80); do
          STATE=$(aws lambda get-function --function-name "$FUNC" \
                    --qualifier "$ALIAS" --region "$REGION" \
                    --query Configuration.State --output text 2>&1)
          echo "  [$LABEL] Check $i: State=$STATE"
          if [ "$STATE" = "Active" ]; then echo "$LABEL Lambda is Active"; return 0; fi
          if [ "$STATE" = "Failed" ]; then
            echo "[$LABEL] Version failed, publishing new version..."
            NEW_VER=$(aws lambda publish-version --function-name "$FUNC" \
                        --region "$REGION" --query Version --output text 2>&1)
            echo "[$LABEL] Published version $NEW_VER"
            aws lambda update-alias --function-name "$FUNC" \
              --name "$ALIAS" --function-version "$NEW_VER" \
              --region "$REGION" > /dev/null 2>&1
            echo "[$LABEL] Updated alias to version $NEW_VER"
          fi
          sleep 15
        done
        echo "ERROR: $LABEL Lambda did not become Active in time" >&2
        return 1
      }

      # Wait for BOTH Lambdas — managed instances can take 10-15+ min
      wait_for_active "$MANAGED_FUNC"  "$MANAGED_ALIAS"  "managed"
      wait_for_active "$STANDARD_FUNC" "$STANDARD_ALIAS" "standard"

      # Combined notification: managed/, standard/ prefixes → respective Lambdas
      CONFIG='{
        "LambdaFunctionConfigurations": [
          {
            "LambdaFunctionArn": "'"$MANAGED_ARN"'",
            "Events": ["s3:ObjectCreated:*"],
            "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "managed/"}]}}
          },
          {
            "LambdaFunctionArn": "'"$STANDARD_ARN"'",
            "Events": ["s3:ObjectCreated:*"],
            "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "standard/"}]}}
          }
        ]
      }'

      for i in $(seq 1 20); do
        echo "Notification attempt $i..."
        if aws s3api put-bucket-notification-configuration \
             --bucket "$BUCKET" \
             --notification-configuration "$CONFIG" \
             --region "$REGION" 2>&1; then
          echo "Combined S3 notification configured successfully"
          exit 0
        fi
        echo "Attempt $i failed, retrying in 15s..."
        sleep 15
      done
      echo "ERROR: Failed to configure combined S3 notification" && exit 1
    EOT
  }

  depends_on = [
    module.intel_lambda_managed,
    aws_lambda_permission.standard_allow_s3,
    aws_lambda_alias.standard_live,
  ]
}
