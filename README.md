# Terraform Intel AWS Lambda — Managed Instances

Terraform module that deploys an **AWS Lambda function** with the new **Managed Instances** functionality using the [`aws_lambda_capacity_provider`](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/lambda_capacity_provider) resource.

The module enforces **x86_64 architecture** and restricts instance types to **Intel 7th-generation (7i)** EC2 families (`m7i`, `m7i-flex`, `c7i`, `c7i-flex`, `r7i`).

## Features

- Creates a Lambda function from a local Python source directory
- Provisions an `aws_lambda_capacity_provider` with full VPC integration
- Automatically links the Lambda function to the Capacity Provider via `capacity_provider_config`
- Publishes the Lambda function (`publish = true`) as required by Managed Instances
- Restricts Managed Instances to Intel 7i instance types only
- Creates all required IAM roles and policies
- Configurable auto-scaling policy

## Instance Types Documentation

For more information on the supported instance types and their capabilities, see the [AWS Lambda Managed Instances documentation](https://aws.amazon.com/lambda/pricing/#:~:text=EPU%20pricing%20applies.-,Management%20Fees,-Pricing%20Example%3A%20High).




## Usage

```hcl
module "intel_lambda" {
  source = "path/to/terraform-intel-aws-lambda"

  name              = "my-lambda"
  lambda_source_dir = "${path.module}/lambda"

  subnet_ids         = ["subnet-abc123", "subnet-def456"]
  security_group_ids = ["sg-abc123"]

  # Defaults to all Intel 7i types; override to narrow the list:
  # allowed_instance_types = ["m7i.xlarge", "c7i.xlarge"]

  tags = {
    Environment = "dev"
  }
}
```

## Examples

| Example | Description |
|---------|-------------|
| [existing-vpc](examples/existing-vpc/) | Deploy using an existing VPC, subnets, and (optionally) security groups |
| [new-vpc](examples/new-vpc/) | Create a new VPC with [`terraform-aws-modules/vpc/aws`](https://github.com/terraform-aws-modules/terraform-aws-vpc), then deploy Lambda |

## Requirements

| Name | Version |
|------|---------|
| terraform | >= 1.0 |
| aws | >= 6.0 |
| archive | >= 2.0 |

## Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|:--------:|
| `name` | Name prefix for all resources | `string` | — | yes |
| `lambda_source_dir` | Path to the Lambda function source directory | `string` | — | yes |
| `subnet_ids` | List of subnet IDs for the Capacity Provider VPC config | `list(string)` | — | yes |
| `security_group_ids` | List of security group IDs for the Capacity Provider VPC config | `list(string)` | — | yes |
| `lambda_function_name` | Override the Lambda function name | `string` | `""` | no |
| `lambda_description` | Lambda function description | `string` | `"Lambda function deployed with Managed Instances (Capacity Provider)"` | no |
| `lambda_handler` | Lambda handler entry point | `string` | `"index.handler"` | no |
| `lambda_runtime` | Lambda runtime | `string` | `"python3.12"` | no |
| `lambda_timeout` | Lambda timeout in seconds | `number` | `30` | no |
| `lambda_memory_size` | Lambda memory in MB | `number` | `128` | no |
| `lambda_environment_variables` | Environment variables map | `map(string)` | `{}` | no |
| `capacity_provider_name` | Override the Capacity Provider name | `string` | `""` | no |
| `scaling_mode` | Scaling mode (`AUTO` or `MANUAL`) | `string` | `"AUTO"` | no |
| `max_vpcu_count` | Maximum VPCUs for the Capacity Provider | `number` | `null` | no |
| `scaling_policies` | List of scaling policy objects | `list(object)` | `[]` | no |
| `allowed_instance_types` | Allowed EC2 instance types (Intel 7i by default) | `list(string)` | See [variables.tf](variables.tf) | no |
| `tags` | Tags to apply to all resources | `map(string)` | `{}` | no |

## Outputs

| Name | Description |
|------|-------------|
| `lambda_function_arn` | ARN of the Lambda function |
| `lambda_function_name` | Name of the Lambda function |
| `lambda_function_invoke_arn` | Invoke ARN of the Lambda function |
| `lambda_function_version` | Latest published version |
| `lambda_function_qualified_arn` | Qualified ARN of the Lambda function |
| `capacity_provider_arn` | ARN of the Lambda Capacity Provider |
| `capacity_provider_name` | Name of the Lambda Capacity Provider |
| `lambda_role_arn` | ARN of the Lambda execution IAM role |
| `lambda_role_name` | Name of the Lambda execution IAM role |
| `capacity_provider_role_arn` | ARN of the Capacity Provider operator IAM role |
| `capacity_provider_role_name` | Name of the Capacity Provider operator IAM role |

## Project Structure

```
.
├── main.tf                          # Module: Lambda, Capacity Provider, IAM
├── variables.tf                     # Module inputs
├── outputs.tf                       # Module outputs
├── versions.tf                      # Provider requirements
├── lambda/
│   └── index.py                     # Sample Python Lambda function
└── examples/
    ├── existing-vpc/                # Example with pre-existing VPC
    │   ├── main.tf
    │   ├── variables.tf
    │   ├── outputs.tf
    │   ├── versions.tf
    │   └── terraform.tfvars.example
    └── new-vpc/                     # Example creating a new VPC
        ├── main.tf
        ├── variables.tf
        ├── outputs.tf
        └── versions.tf
```
