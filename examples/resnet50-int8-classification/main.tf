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
# Key differences from the MobileNet V2 / OpenCV DNN example:
#   - ResNet-50 v1.5 INT8 (OpenVINO IR) instead of MobileNet V2 (ONNX)
#   - OpenVINO Runtime instead of OpenCV DNN backend
#   - Batched inference (BSX INT8) — BATCH_SIZE images per forward pass
#   - Multi-instance — NUM_INSTANCES concurrent inference threads
#   - MHA fusion BHLS layout via OPENVINO_MHA_FUSION env var
#   - Python 3.8.20 base image (ww45 container compatibility)
################################################################################

locals {
  security_group_ids = length(var.security_group_ids) > 0 ? var.security_group_ids : [aws_security_group.lambda[0].id]
  ecr_repo_name      = "${var.name}-resnet50-int8"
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
  vpc_id = var.vpc_id

  name         = "${var.name}-managed"
  package_type = "Image"
  image_uri    = "${aws_ecr_repository.this.repository_url}@${data.aws_ecr_image.this.image_digest}"

  subnet_ids         = var.subnet_ids
  security_group_ids = local.security_group_ids

  lambda_timeout     = 300
  lambda_memory_size = 4096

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
  memory_size   = 4096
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
# 3) AMD Managed Instance Lambda (AMD EPYC c7a) — via root module
################################################################################

module "amd_lambda_managed" {
  source = "../../"
  vpc_id = var.vpc_id

  name              = "${var.name}-amd"
  package_type      = "Image"
  image_uri         = "${aws_ecr_repository.this.repository_url}@${data.aws_ecr_image.this.image_digest}"

  subnet_ids         = var.subnet_ids
  security_group_ids = local.security_group_ids

  lambda_timeout     = 300
  lambda_memory_size = 4096

  # Use AMD c7a instance types instead of Intel c7i
  allowed_instance_types = [
    "c7a.xlarge",
    "c7a.2xlarge",
    "c7a.4xlarge",
    "c7a.8xlarge",
    "c7a.12xlarge",
    "c7a.16xlarge",
    "c7a.24xlarge",
    "c7a.48xlarge",
  ]

  # Reuse the S3 buckets created by the Intel module
  create_s3_buckets       = false
  create_s3_notification  = false

  lambda_environment_variables = {
    INPUT_BUCKET         = module.intel_lambda_managed.input_bucket_name
    OUTPUT_BUCKET        = module.intel_lambda_managed.output_bucket_name
    EXECUTION_MODE       = "amd"
    INFERENCE_ITERATIONS = tostring(var.inference_iterations)
    BATCH_SIZE           = tostring(var.batch_size)
    NUM_INSTANCES        = tostring(var.num_instances)
  }

  tags = merge(var.tags, {
    Owner       = var.owner_email
    Terraform   = "true"
    Environment = "dev"
    Workload    = "resnet50-int8-classification"
    Mode        = "amd-managed-instance"
  })

  depends_on = [null_resource.docker_build_push]
}

# --- IAM: Allow AMD Lambda to access shared S3 buckets ---

resource "aws_iam_role_policy" "amd_s3" {
  name = "${var.name}-amd-s3-policy"
  role = module.amd_lambda_managed.lambda_role_name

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

# --- AMD Lambda Alias + S3 Permission ---

resource "aws_lambda_alias" "amd_live" {
  name             = "live"
  function_name    = module.amd_lambda_managed.lambda_function_name
  function_version = module.amd_lambda_managed.lambda_function_version
}

resource "aws_lambda_permission" "amd_allow_s3" {
  statement_id   = "AllowS3Invoke"
  action         = "lambda:InvokeFunction"
  function_name  = module.amd_lambda_managed.lambda_function_name
  qualifier      = aws_lambda_alias.amd_live.name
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
#   amd/*      → AMD Managed Instance Lambda alias
#   standard/* → Standard Serverless Lambda alias
################################################################################

resource "null_resource" "combined_s3_notification" {
  triggers = {
    bucket       = module.intel_lambda_managed.input_bucket_name
    managed_arn  = module.intel_lambda_managed.lambda_alias_arn
    amd_arn      = aws_lambda_alias.amd_live.arn
    standard_arn = aws_lambda_alias.standard_live.arn
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -e
      REGION="${data.aws_region.current.id}"
      BUCKET="${module.intel_lambda_managed.input_bucket_name}"
      MANAGED_ARN="${module.intel_lambda_managed.lambda_alias_arn}"
      AMD_FUNC="${module.amd_lambda_managed.lambda_function_name}"
      AMD_ALIAS="live"
      AMD_ARN="${aws_lambda_alias.amd_live.arn}"
      STANDARD_FUNC="${aws_lambda_function.standard.function_name}"
      STANDARD_ALIAS="live"
      STANDARD_ARN="${aws_lambda_alias.standard_live.arn}"

      # Wait for AMD Lambda version to become Active
      echo "Waiting for AMD Lambda to become Active..."
      for i in $(seq 1 40); do
        STATE=$(aws lambda get-function --function-name "$AMD_FUNC" \
                  --qualifier "$AMD_ALIAS" --region "$REGION" \
                  --query Configuration.State --output text 2>&1)
        echo "  Check $i: State=$STATE"
        if [ "$STATE" = "Active" ]; then echo "AMD Lambda is Active"; break; fi
        if [ "$STATE" = "Failed" ]; then
          echo "Version failed, publishing new version..."
          NEW_VER=$(aws lambda publish-version --function-name "$AMD_FUNC" \
                      --region "$REGION" --query Version --output text 2>&1)
          echo "Published version $NEW_VER"
          aws lambda update-alias --function-name "$AMD_FUNC" \
            --name "$AMD_ALIAS" --function-version "$NEW_VER" \
            --region "$REGION" > /dev/null 2>&1
          echo "Updated alias to version $NEW_VER"
        fi
        sleep 15
      done

      # Wait for standard Lambda version to become Active
      echo "Waiting for standard Lambda to become Active..."
      for i in $(seq 1 40); do
        STATE=$(aws lambda get-function --function-name "$STANDARD_FUNC" \
                  --qualifier "$STANDARD_ALIAS" --region "$REGION" \
                  --query Configuration.State --output text 2>&1)
        echo "  Check $i: State=$STATE"
        if [ "$STATE" = "Active" ]; then echo "Standard Lambda is Active"; break; fi
        if [ "$STATE" = "Failed" ]; then
          echo "Version failed, publishing new version..."
          NEW_VER=$(aws lambda publish-version --function-name "$STANDARD_FUNC" \
                      --region "$REGION" --query Version --output text 2>&1)
          echo "Published version $NEW_VER"
          aws lambda update-alias --function-name "$STANDARD_FUNC" \
            --name "$STANDARD_ALIAS" --function-version "$NEW_VER" \
            --region "$REGION" > /dev/null 2>&1
          echo "Updated alias to version $NEW_VER"
        fi
        sleep 15
      done

      # Combined notification: managed/, amd/, standard/ prefixes → respective Lambdas
      CONFIG='{
        "LambdaFunctionConfigurations": [
          {
            "LambdaFunctionArn": "'"$MANAGED_ARN"'",
            "Events": ["s3:ObjectCreated:*"],
            "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "managed/"}]}}
          },
          {
            "LambdaFunctionArn": "'"$AMD_ARN"'",
            "Events": ["s3:ObjectCreated:*"],
            "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "amd/"}]}}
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
    module.amd_lambda_managed,
    aws_lambda_permission.amd_allow_s3,
    aws_lambda_alias.amd_live,
    aws_lambda_permission.standard_allow_s3,
    aws_lambda_alias.standard_live,
  ]
}
