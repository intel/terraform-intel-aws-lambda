# Example: Existing VPC

Deploy an AWS Lambda function with a **Managed Instance capacity provider** (Intel Xeon 7i) into an **existing VPC**, with an S3-triggered file-processing pipeline.

Use this example when your networking (VPC, subnets, security groups) is already managed by your infrastructure team.

---

## What This Creates

- **Lambda Managed Instance** backed by Intel Xeon 7i EC2 (via Capacity Provider)
- **S3 input bucket** — drop `.txt` files here to trigger the function
- **S3 output bucket** — processed results land here
- **Security group** (only if `security_group_ids` is not provided)

---

## Prerequisites

- [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) configured with credentials
- [Terraform](https://developer.hashicorp.com/terraform/install) >= 1.0
- An existing VPC with at least one **private subnet**

### Required AWS Permissions

```
lambda:CreateFunction, lambda:PublishVersion, lambda:CreateAlias
s3:CreateBucket, s3:PutBucketVersioning, s3:PutEncryptionConfiguration
ec2:CreateSecurityGroup (only if security_group_ids is empty)
iam:CreateRole, iam:AttachRolePolicy   ← only if create_iam_roles = true (default)
```

---

## Usage

```bash
cd examples/existing-vpc

cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your VPC ID, subnet IDs, and email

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
| `owner_email` | Yes | — | Email for resource tagging |
| `vpc_id` | Yes | — | ID of your existing VPC |
| `subnet_ids` | Yes | — | Private subnet IDs within the VPC |
| `security_group_ids` | No | `[]` | Existing SG IDs; a new one is created if empty |
| `region` | No | `us-east-1` | AWS region |
| `name` | No | `intel-lambda-existing-vpc` | Resource name prefix |
| `input_bucket_name` | No | `intel-lambda-input` | S3 input bucket name |
| `output_bucket_name` | No | `intel-lambda-output` | S3 output bucket name |
| `create_iam_roles` | No | `true` | Create IAM roles (set false for managed accounts) |
| `lambda_execution_role_arn` | No | `""` | Existing Lambda execution role ARN |
| `capacity_provider_role_arn` | No | `""` | Existing capacity provider operator role ARN |
| `create_s3_public_access_block` | No | `true` | Create S3 public access blocks |

---

## Cleanup

```bash
terraform destroy
```
