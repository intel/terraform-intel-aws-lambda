locals {
  lambda_function_name   = var.lambda_function_name != "" ? var.lambda_function_name : var.name
  capacity_provider_name = var.capacity_provider_name != "" ? var.capacity_provider_name : "${var.name}-capacity-provider"

  # Merge S3 bucket names into Lambda environment variables when S3 is enabled
  s3_env_vars = var.create_s3_buckets ? {
    INPUT_BUCKET  = aws_s3_bucket.input[0].id
    OUTPUT_BUCKET = aws_s3_bucket.output[0].id
  } : {}
  lambda_env_vars = merge(local.s3_env_vars, var.lambda_environment_variables)
}

################################################################################
# Data Sources
################################################################################

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

################################################################################
# Lambda Function Source Archive (ZIP mode only)
################################################################################

data "archive_file" "lambda" {
  count       = var.package_type == "Zip" ? 1 : 0
  type        = "zip"
  source_dir  = var.lambda_source_dir
  output_path = "${path.module}/.build/${local.lambda_function_name}.zip"
}

################################################################################
# IAM Role - Lambda Execution
################################################################################

resource "aws_iam_role" "lambda" {
  count = var.create_iam_roles ? 1 : 0
  name  = "${var.name}-lambda-execution-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "lambda_basic" {
  count      = var.create_iam_roles ? 1 : 0
  role       = aws_iam_role.lambda[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy_attachment" "lambda_vpc" {
  count      = var.create_iam_roles ? 1 : 0
  role       = aws_iam_role.lambda[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_iam_role_policy_attachment" "lambda_ec2_full_access" {
  count      = var.create_iam_roles ? 1 : 0
  role       = aws_iam_role.lambda[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2FullAccess"
}

################################################################################
# IAM Role - Capacity Provider Operator
################################################################################

resource "aws_iam_role" "capacity_provider" {
  count = var.create_iam_roles ? 1 : 0
  name  = "${var.name}-capacity-provider-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy" "capacity_provider" {
  count = var.create_iam_roles ? 1 : 0
  name  = "${var.name}-capacity-provider-policy"
  role  = aws_iam_role.capacity_provider[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "lambda:GetFunction",
          "lambda:GetFunctionConfiguration",
          "lambda:UpdateFunctionConfiguration",
        ]
        Resource = "arn:aws:lambda:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:function:*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "capacity_provider_ec2_full_access" {
  count      = var.create_iam_roles ? 1 : 0
  role       = aws_iam_role.capacity_provider[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2FullAccess"
}

################################################################################
# Lambda Function
################################################################################

resource "aws_lambda_function" "this" {
  function_name = local.lambda_function_name
  description   = var.lambda_description
  role          = var.create_iam_roles ? aws_iam_role.lambda[0].arn : var.lambda_execution_role_arn
  package_type  = var.package_type
  timeout       = var.lambda_timeout
  memory_size   = var.lambda_memory_size
  architectures = ["x86_64"]
  publish       = true

  # ZIP deployment
  handler          = var.package_type == "Zip" ? var.lambda_handler : null
  runtime          = var.package_type == "Zip" ? var.lambda_runtime : null
  filename         = var.package_type == "Zip" ? data.archive_file.lambda[0].output_path : null
  source_code_hash = var.package_type == "Zip" ? data.archive_file.lambda[0].output_base64sha256 : null

  # Container image deployment
  image_uri = var.package_type == "Image" ? var.image_uri : null

  dynamic "image_config" {
    for_each = var.package_type == "Image" && var.image_command != null ? [1] : []
    content {
      command = var.image_command
    }
  }

  capacity_provider_config {
    lambda_managed_instances_capacity_provider_config {
      capacity_provider_arn                     = aws_lambda_capacity_provider.this.arn
      per_execution_environment_max_concurrency = var.per_execution_environment_max_concurrency
    }
  }

  dynamic "environment" {
    for_each = length(local.lambda_env_vars) > 0 ? [1] : []
    content {
      variables = local.lambda_env_vars
    }
  }

  tags = var.tags

  timeouts {
    create = "60m"
    update = "60m"
  }
}

################################################################################
# Lambda Capacity Provider (Managed Instances)
################################################################################

resource "aws_lambda_capacity_provider" "this" {
  name = local.capacity_provider_name

  vpc_config {
    subnet_ids         = var.subnet_ids
    security_group_ids = var.security_group_ids
  }

  permissions_config {
    capacity_provider_operator_role_arn = var.create_iam_roles ? aws_iam_role.capacity_provider[0].arn : var.capacity_provider_role_arn
  }

  instance_requirements {
    architectures          = ["x86_64"]
    allowed_instance_types = var.allowed_instance_types
  }

  capacity_provider_scaling_config {
    max_vcpu_count   = var.capacity_provider_max_vcpu_count
    scaling_mode     = var.capacity_provider_scaling_mode
    scaling_policies = var.capacity_provider_scaling_mode == "Manual" ? var.capacity_provider_scaling_policies : []
  }

  tags = var.tags
}

################################################################################
# S3 — Input Bucket (optional, when create_s3_buckets = true)
################################################################################

resource "aws_s3_bucket" "input" {
  count         = var.create_s3_buckets ? 1 : 0
  bucket        = var.input_bucket_name != "" ? var.input_bucket_name : "${var.name}-input-${data.aws_caller_identity.current.account_id}"
  force_destroy = var.s3_force_destroy
  tags          = merge(var.tags, { Role = "media-input" })
}

resource "aws_s3_bucket_versioning" "input" {
  count  = var.create_s3_buckets ? 1 : 0
  bucket = aws_s3_bucket.input[0].id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "input" {
  count  = var.create_s3_buckets ? 1 : 0
  bucket = aws_s3_bucket.input[0].id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_public_access_block" "input" {
  count                   = var.create_s3_buckets && var.create_s3_public_access_block ? 1 : 0
  bucket                  = aws_s3_bucket.input[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

################################################################################
# S3 — Output Bucket (optional)
################################################################################

resource "aws_s3_bucket" "output" {
  count         = var.create_s3_buckets ? 1 : 0
  bucket        = var.output_bucket_name != "" ? var.output_bucket_name : "${var.name}-output-${data.aws_caller_identity.current.account_id}"
  force_destroy = var.s3_force_destroy
  tags          = merge(var.tags, { Role = "media-output" })
}

resource "aws_s3_bucket_versioning" "output" {
  count  = var.create_s3_buckets ? 1 : 0
  bucket = aws_s3_bucket.output[0].id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "output" {
  count  = var.create_s3_buckets ? 1 : 0
  bucket = aws_s3_bucket.output[0].id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_public_access_block" "output" {
  count                   = var.create_s3_buckets && var.create_s3_public_access_block ? 1 : 0
  bucket                  = aws_s3_bucket.output[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

################################################################################
# Lambda Alias (required for Capacity Provider — S3 cannot invoke unqualified)
################################################################################

resource "aws_lambda_alias" "live" {
  count            = var.create_s3_buckets ? 1 : 0
  name             = "live"
  function_name    = aws_lambda_function.this.function_name
  function_version = aws_lambda_function.this.version

  lifecycle {
    ignore_changes = [function_version]
  }
}

################################################################################
# Lambda Permission — allow S3 to invoke the function via the alias
################################################################################

resource "aws_lambda_permission" "allow_s3" {
  count          = var.create_s3_buckets ? 1 : 0
  statement_id   = "AllowS3Invoke"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.this.function_name
  qualifier      = aws_lambda_alias.live[0].name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.input[0].arn
  source_account = data.aws_caller_identity.current.account_id
}
################################################################################
# VPC Endpoint — Lambda (required for S3 trigger validation)
################################################################################

resource "aws_vpc_endpoint" "lambda" {
  count               = var.create_s3_buckets ? 1 : 0
  vpc_id              = var.vpc_id
  service_name        = "com.amazonaws.${data.aws_region.current.region}.lambda"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = var.subnet_ids
  security_group_ids  = var.security_group_ids
  private_dns_enabled = true

  tags = merge(var.tags, { Name = "${var.name}-lambda-endpoint" })

  timeouts {
    create = "15m"
    delete = "20m"
  }
}
################################################################################
# S3 — Bucket Notification Trigger
################################################################################

resource "time_sleep" "wait_for_lambda_permission" {
  count           = var.create_s3_buckets && var.create_s3_notification ? 1 : 0
  depends_on      = [aws_lambda_permission.allow_s3[0]]
  create_duration = "60s"
}

resource "aws_s3_bucket_notification" "input_trigger" {
  count  = var.create_s3_buckets && var.create_s3_notification ? 1 : 0
  bucket = aws_s3_bucket.input[0].id

  lambda_function {
    lambda_function_arn = aws_lambda_alias.live[0].arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = var.s3_trigger_prefix
    filter_suffix       = var.s3_trigger_suffix
  }

  depends_on = [
    aws_lambda_permission.allow_s3[0],
    time_sleep.wait_for_lambda_permission,
  ]
}

################################################################################
# IAM — S3 read/write policy for Lambda execution role (optional)
################################################################################

resource "aws_iam_role_policy" "lambda_s3" {
  count = var.create_s3_buckets && var.create_iam_roles ? 1 : 0
  name  = "${var.name}-s3-media-policy"
  role  = aws_iam_role.lambda[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadInputBucket"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:GetObjectVersion",
          "s3:ListBucket",
        ]
        Resource = [
          aws_s3_bucket.input[0].arn,
          "${aws_s3_bucket.input[0].arn}/*",
        ]
      },
      {
        Sid    = "WriteOutputBucket"
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:PutObjectAcl",
          "s3:ListBucket",
        ]
        Resource = [
          aws_s3_bucket.output[0].arn,
          "${aws_s3_bucket.output[0].arn}/*",
        ]
      },
    ]
  })
}
