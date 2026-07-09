# Example: New VPC

Deploy an AWS Lambda function with a **Managed Instance capacity provider** (Intel Xeon 7i) into a **freshly created VPC**. Terraform provisions all networking from scratch.

Use this example when you don't have an existing VPC or want a fully self-contained deployment.

---

## What This Creates

- **VPC** with 3 AZs, public + private subnets, Internet Gateway, and a free S3 Gateway VPC Endpoint
- **Lambda Managed Instance** backed by Intel Xeon 7i EC2 (via Capacity Provider)
- **Security group** for the Lambda function

> **Note:** NAT Gateway is disabled by default to avoid the ~$32/month cost. If your Lambda function needs general outbound internet access (beyond S3), set `enable_nat_gateway = true` in `main.tf`.

---

## Prerequisites

- [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) configured with credentials
- [Terraform](https://developer.hashicorp.com/terraform/install) >= 1.0

### Required AWS Permissions

```
lambda:CreateFunction, lambda:PublishVersion, lambda:CreateAlias
ec2:CreateVpc, ec2:CreateSubnet, ec2:CreateSecurityGroup, ec2:CreateVpcEndpoint, ec2:CreateInternetGateway
iam:CreateRole, iam:AttachRolePolicy   ← only if create_iam_roles = true (default)
```

---

## Usage

```bash
cd examples/new-vpc

cat > terraform.tfvars <<'EOF'
# Optional overrides — all variables have defaults
# region = "us-east-1"
# name   = "intel-lambda-new-vpc"
EOF

terraform init
terraform apply
```

### Corporate / Restricted Accounts

If `iam:CreateRole` is denied:

```hcl
create_iam_roles           = false
lambda_execution_role_arn  = "arn:aws:iam::123456789012:role/my-lambda-role"
capacity_provider_role_arn = "arn:aws:iam::123456789012:role/my-capacity-provider-role"
```

If `s3:PutPublicAccessBlock` is denied by SCP:

```hcl
create_s3_public_access_block = false
```

---

## Inputs

| Variable | Required | Default | Description |
|---|---|---|---|
| `region` | No | `us-east-1` | AWS region |
| `name` | No | `intel-lambda-new-vpc` | Resource name prefix |
| `vpc_cidr` | No | `10.0.0.0/16` | CIDR block for the new VPC |
| `create_iam_roles` | No | `true` | Create IAM roles (set false for managed accounts) |
| `lambda_execution_role_arn` | No | `""` | Existing Lambda execution role ARN |
| `capacity_provider_role_arn` | No | `""` | Existing capacity provider operator role ARN |
| `create_s3_public_access_block` | No | `true` | Create S3 public access blocks |

---

## Cleanup

```bash
terraform destroy
```
