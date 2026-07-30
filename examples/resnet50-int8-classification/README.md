# ResNet-50 v1.5 INT8 Image Classification on AWS Lambda



Deploy and benchmark **ResNet-50 v1.5 INT8** image classification powered by **Intel OpenVINO Runtime** on AWS Lambda — comparing a dedicated **Intel Xeon 7i managed instance** against **standard serverless Lambda** to quantify the performance and cost advantages of Intel AMX hardware acceleration.

---

## AWS Lambda Managed Instances with Intel 7i

AWS Lambda empowers you to focus solely on your code, while it handles all infrastructure management, enabling faster development, improved performance, enhanced security, and cost efficiency. **AWS Lambda launched in 2014**, and in **late 2025** AWS introduced **Lambda Managed Instances** to extend that same serverless model with dedicated, predictable EC2-backed compute.

This example showcases how Lambda Managed Instances and **Intel Xeon 7i** are being positioned for AI acceleration and production workloads beyond AI. Running deep learning inference in production at scale demands both **low latency** and **cost efficiency**. Standard serverless Lambda provides instant scaling but runs on shared, general-purpose infrastructure with no guarantees on the underlying CPU. For compute-intensive workloads like image classification, this leaves significant performance on the table.

**Intel Xeon 4th Gen (Sapphire Rapids)** processors include **Advanced Matrix Extensions (AMX)** — dedicated silicon for accelerating INT8 and BF16 matrix operations. By deploying Lambda on a managed Intel Xeon 7i instance, you unlock:

- **3-6x faster inference** on INT8 quantised models compared to standard Lambda
- **Deterministic performance** from dedicated hardware rather than shared infrastructure
- **Lower cost per inference** at production throughput — faster execution means fewer GB-seconds billed

This example provides a reproducible, apples-to-apples benchmark so you can measure the advantage on real workloads and make informed compute decisions.

---

## Key Features

- **INT8 Quantised Model** — ResNet-50 v1.5 quantised to INT8 precision, maximising throughput on Intel AMX TMUL (Tile Matrix Multiply) units with negligible accuracy loss (< 0.5% top-1 on ImageNet)
- **Batched Multi-Instance Inference** — Configurable batch size (default BS4) and concurrent inference threads (default 4) process up to 16 images per invocation cycle
- **Hardware-Accelerated Managed Lambda** — Intel Xeon 7i (m7i.xlarge) via AWS Lambda Capacity Providers, delivering dedicated AMX-accelerated compute
- **Automated Side-by-Side Benchmark** — One-command benchmark uploads 500 images via S3 prefix routing, collects per-image timing, and generates a detailed comparison report with cost analysis
- **Live Cost Analysis** — Benchmark queries the AWS Pricing API for real-time rates and computes per-image cost, 24-hour projections, break-even analysis, and instance size comparisons
- **Fully Reproducible** — Terraform provisions all infrastructure; a single `terraform destroy` tears it all down cleanly

---

## Architecture

```
                      ┌──────────────┐
                      │  S3 Input    │
          ┌───────────│    Bucket    │───────────┐
          │           └──────────────┘           │
          │ managed/* prefix           standard/* prefix
          ▼                                      ▼
┌──────────────────┐                 ┌──────────────────┐
│  Lambda Managed  │                 │  Lambda Standard │
│  (Intel Xeon 7i) │                 │   (Serverless)   │
│  INT8 AMX-accel  │                 │                  │
│  BS4 × 4 threads │                 │  BS4 × 4 threads │
└────────┬─────────┘                 └────────┬─────────┘
         │                                    │
         ▼                                    ▼
         ├────────────────────────────────────┘
         ▼
┌──────────────────┐
│  S3 Output       │
│  Bucket          │
│  results/managed/│
│  results/standard│
└──────────────────┘
```

Both functions share the same container image, S3 buckets, and handler code. The benchmark uploads images with different S3 key prefixes (`managed/` and `standard/`) to route to the respective function, then collects timing results for comparison.

---

## Prerequisites

- **[AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)** configured with credentials (`aws configure`)
- **[Terraform](https://developer.hashicorp.com/terraform/install)** >= 1.0
- **[Docker](https://docs.docker.com/engine/install/)** (for building the Lambda container image)
- **[Python](https://www.python.org/downloads/)** >= 3.8 with `pip`

### Required AWS Permissions

The IAM identity running `terraform apply` needs at minimum:

```
lambda:CreateFunction, lambda:UpdateFunctionConfiguration, lambda:PublishVersion, lambda:CreateAlias, lambda:AddPermission
ecr:CreateRepository, ecr:GetAuthorizationToken, ecr:BatchCheckLayerAvailability, ecr:PutImage, ecr:InitiateLayerUpload
s3:CreateBucket, s3:PutBucketVersioning, s3:PutEncryptionConfiguration, s3:PutBucketNotification
ec2:CreateVpc, ec2:CreateSubnet, ec2:CreateSecurityGroup, ec2:CreateVpcEndpoint, ec2:CreateInternetGateway, ec2:CreateRouteTable
iam:CreateRole, iam:AttachRolePolicy, iam:PutRolePolicy   ← only if create_iam_roles = true (default)
```

> **Corporate/managed accounts:** If your account restricts `iam:CreateRole` or `s3:PutPublicAccessBlock`, see the [Restricted Permissions](#restricted-permissions) section below.

> The example provisions its own minimal VPC (single AZ, 1 public + 1 private subnet, 1 Internet Gateway, free S3 Gateway endpoint) — no existing networking is required.

---

## Directory Structure

```
resnet50-int8-classification/
├── main.tf                  # Terraform config (VPC + both Lambda functions)
├── variables.tf             # Input variables
├── outputs.tf               # Terraform outputs
├── versions.tf              # Provider requirements
├── Dockerfile               # Container image (ResNet-50 INT8 + OpenVINO)
├── benchmark.py             # Benchmarking script
├── download_images.py       # Helper to download test images
├── images/                  # Test images for batch benchmarking
├── app/
│   ├── handler.py           # Lambda handler (INT8 batched multi-instance)
│   └── requirements.txt     # Python dependencies (for container)
└── README.md                # This file
```

---

## How to Run

> [!IMPORTANT]
> All commands below must be run from the **`examples/resnet50-int8-classification/`** directory. If you have just cloned the repository, run:
> ```bash
> cd examples/resnet50-int8-classification
> ```

### Step 1: Install Python Dependencies, Clone Repo and Change Directory

```bash
pip install boto3
```

```bash
git clone https://github.com/intel/terraform-intel-aws-lambda.git
cd terraform-intel-aws-lambda/examples/resnet50-int8-classification
```

### Step 2: Download Test Images

```bash
python download_images.py
```

This downloads 500 JPEG images (640×480) into `examples/resnet50-int8-classification/images/`.

> **Note:** The script may print `Failed to download N images` for a small number of IDs — this is expected. As long as the `images/` directory contains 500 files the benchmark will run correctly.

### Step 3: Configure Terraform Variables

```bash
cat > terraform.tfvars <<'EOF'
owner_email = "your.email@domain.com"  # REQUIRED: used for resource tagging

region = "us-east-1"
name   = "intel-lambda-resnet50-demo"

# Optional: override the VPC CIDR (default 10.0.0.0/16)
# vpc_cidr = "10.0.0.0/16"

# INT8 batched inference configuration
batch_size    = 4   # Images per forward pass (BS4 INT8)
num_instances = 4   # Concurrent inference threads

EOF
```

> [!NOTE]
> This example provisions its own VPC (single AZ, 1 public + 1 private subnet, 1 Internet Gateway, free S3 Gateway endpoint — no NAT Gateway). Your local machine does not need direct network access to the subnets — the benchmark script communicates entirely via AWS APIs (S3, Lambda) using your configured AWS credentials.

<details>
<summary><strong>Variable Reference</strong></summary>

| Variable | Required | Default | Description |
|---|---|---|---|
| `owner_email` | Yes | — | Email for resource tagging |
| `region` | No | `us-east-1` | AWS region |
| `name` | No | `intel-lambda-resnet50-demo` | Name prefix for all resources |
| `vpc_cidr` | No | `10.0.0.0/16` | CIDR block for the VPC created by this example |
| `input_bucket_name` | No | `""` (auto) | Custom S3 input bucket name |
| `output_bucket_name` | No | `""` (auto) | Custom S3 output bucket name |
| `inference_iterations` | No | `10` | Inference iterations per instance |
| `batch_size` | No | `4` | Images per forward pass (BSX INT8) |
| `num_instances` | No | `4` | Concurrent inference threads |

</details>

### Step 4: Deploy with Terraform

> [!WARNING]
> **Docker must be running** before you run `terraform apply`. The deployment builds and pushes a Docker container image to ECR — if Docker is not running, the build step will fail.
>
> Start Docker if it isn't already running:
> ```bash
> # macOS
> open -a Docker
>
> # Linux (Docker Engine via systemd)
> sudo systemctl start docker
>
> # Verify Docker is running
> docker info >/dev/null 2>&1 && echo "Docker is running" || echo "Docker is NOT running"
> ```

> [!NOTE]
> This deployment uses a `local-exec` provisioner with a **bash** shell. It is designed to run in a **bash-compatible terminal** (Linux, macOS Terminal, Git Bash, WSL). It will **not work** in PowerShell or Windows Command Prompt.

```bash
terraform init
terraform plan
terraform apply
```

This will:

1. Create a minimal **VPC** (single AZ, 1 public + 1 private subnet, 1 Internet Gateway, free S3 Gateway endpoint)
2. Create an **ECR repository** and build/push the Docker image (ResNet-50 v1.5 INT8 + OpenVINO Runtime)
3. Deploy the **Managed Instance Lambda** (Intel Xeon 7i via capacity provider) using the root module
4. Deploy a **Standard Serverless Lambda** as a baseline comparison
5. Create **S3 input and output buckets** with event notifications
6. Configure S3 notifications to route `managed/*` and `standard/*` uploads to the respective Lambda functions

After deployment, verify the outputs:

```bash
terraform output
```

| Output | Description |
|---|---|
| `input_bucket_name` | S3 bucket for uploading test images |
| `output_bucket_name` | S3 bucket where classification results appear |
| `managed_function_name` | Name of the Intel Xeon 7i Lambda |
| `standard_function_name` | Name of the standard serverless Lambda |

### Step 5: Run the Benchmark

**Batch mode**

```bash
python benchmark.py \
    --input-bucket $(terraform output -raw input_bucket_name) \
    --output-bucket $(terraform output -raw output_bucket_name) \
    --warmup \
    --timeout 600
```

<details>
<summary><strong>Benchmark Options</strong></summary>

| Option | Default | Description |
|---|---|---|
| `--input-bucket` | *(required)* | S3 input bucket name |
| `--output-bucket` | *(required)* | S3 output bucket name |
| `--image-dir` | `./images` | Directory of images for batch mode |
| `--image-path` | — | Single image (overrides `--image-dir`) |
| `--iterations` | `3` | Number of benchmark iterations |
| `--warmup` | off | Run warmup invocations before timing |
| `--timeout` | `120` | Seconds to wait per result before timeout |
| `--live-pricing` | **on** | Queries AWS Pricing API for current rates |
| `--no-live-pricing` | — | Use hardcoded default rates |
| `--instance-type` | `m7i.xlarge` | EC2 instance type for cost lookup |

</details>

---

## Interpreting the Results with Formatted HTML Report

A `benchmark_report.html` file is generated in the current directory. Open it in a browser to view a formatted report.

## Example CLI Output Results

The benchmark prints a comparison table:

```
========================================================================
  ResNet-50 v1.5 INT8 — Intel Xeon 7i vs Standard Lambda
  Results: managed=500, standard=500
  Batch size: 500 images per iteration
  Inference iterations per invocation: 10
  INT8 batch size: 4 | Instances: 4
  Model: ResNet-50 v1.5 (INT8, OpenVINO IR) | Precision: INT8
========================================================================
  Metric                     Managed (ms)  Standard (ms)    Speedup
  ------------------------- -------------- -------------- ----------
  Inference (avg/iter)              8.5           38.2       4.49x
  Inference (total)                85.0          382.0       4.49x
  Preprocessing                     6.1           12.8       2.10x
  Model Load                        0.8            0.9       1.13x
  Download                         24.0           29.0       1.21x
  Upload                           17.0           21.0       1.24x
  Total                           132.9          445.7       3.35x
  ------------------------- -------------- -------------- ----------

  Top prediction: golden_retriever (93.1%)
========================================================================
```

### What to Expect

- **INT8 inference speedup**: Intel Xeon 7i with AMX typically delivers **3-6× faster** INT8 inference compared to standard Lambda, thanks to AMX TMUL hardware acceleration
- **Batching advantage**: BS4 reduces per-image overhead vs. single-image inference
- **Multi-instance throughput**: 4 concurrent inference threads keep all vCPUs busy
- **Cost savings**: The benchmark includes a detailed cost analysis with per-image pricing, 24-hour projections, and break-even throughput calculations

### Inspecting Raw Results

```bash
aws s3 cp s3://$(terraform output -raw output_bucket_name)/results/managed/image_0001_*_result.json - | python -m json.tool
```

<details>
<summary><strong>Example Result JSON</strong></summary>

```json
{
  "source_file": "managed/image_0001_abc12345.jpg",
  "execution_mode": "managed",
  "cold_start": false,
  "inference_iterations": 10,
  "batch_size": 4,
  "num_instances": 4,
  "total_batched_iterations": 40,
  "top5_predictions": [
    {"class": "golden_retriever", "confidence": 0.931234},
    {"class": "Labrador_retriever", "confidence": 0.028456}
  ],
  "timing_ms": {
    "download": 24.123,
    "model_load": 0.834,
    "preprocess": 6.123,
    "inference_total": 85.456,
    "inference_avg_per_iteration": 8.546,
    "inference_iterations": [8.5, 8.6, 8.4],
    "upload": 17.901,
    "total": 134.437
  },
  "lambda_memory_mb": 4096,
  "lambda_function_name": "intel-lambda-resnet50-managed",
  "cpu_model": "Intel(R) Xeon(R) ...",
  "model_name": "ResNet-50 v1.5 (INT8, OpenVINO IR)",
  "openvino_device": "Intel(R) ...",
  "precision": "INT8"
}
```

</details>

---

## Cleanup

```bash
terraform destroy
```

---

## Making Changes After Deployment

> [!IMPORTANT]
> Due to how AWS Lambda handles container image versioning, **any change to `handler.py`, `requirements.txt`, the `Dockerfile`, or the Terraform infrastructure requires a full destroy and re-deploy**:
>
> ```bash
> terraform destroy
> terraform apply
> ```
>
> **Why this is required:** When `terraform apply` publishes a new Lambda version, AWS assigns it a new version number (e.g. `$LATEST` → `2`). The capacity provider, S3 triggers, and Lambda alias all need to reference a specific version. Simply running `terraform apply` after a code change will rebuild and push the container image and update the Lambda function, but the alias and S3 bucket notification configuration may still point to the previous version. A full destroy-and-apply ensures all resources are created fresh and consistently wired together.
>
> Changes that **require** `terraform destroy` + `terraform apply`:
> - Any edit to `app/handler.py` or `app/requirements.txt`
> - Any change to the `Dockerfile`
> - Adding or removing Terraform resources
> - Changing instance type (`allowed_instance_types`), memory size, or capacity provider settings
>
> Changes that do **not** require destroy (safe to `terraform apply` directly):
> - Updating tags
> - Changing `inference_iterations`, `batch_size`, or `num_instances` (Lambda environment variables only)

---

## Restricted Permissions

For corporate or managed AWS accounts where certain IAM and S3 APIs are restricted:

### `iam:CreateRole` denied

Set `create_iam_roles = false` in your `terraform.tfvars` and supply ARNs for three pre-existing roles that trust `lambda.amazonaws.com`:

```hcl
create_iam_roles           = false
lambda_execution_role_arn  = "arn:aws:iam::123456789012:role/my-lambda-execution-role"
capacity_provider_role_arn = "arn:aws:iam::123456789012:role/my-capacity-provider-role"
standard_lambda_role_arn   = "arn:aws:iam::123456789012:role/my-standard-lambda-role"
```

The execution roles need: `AWSLambdaBasicExecutionRole`, `AWSLambdaVPCAccessExecutionRole`, `AmazonEC2FullAccess`, plus S3 read/write on the input and output buckets. The capacity provider role needs: `lambda:GetFunction`, `lambda:GetFunctionConfiguration`, `lambda:UpdateFunctionConfiguration`, and `AmazonEC2FullAccess`.

### `s3:PutPublicAccessBlock` denied by SCP

```hcl
create_s3_public_access_block = false
```

This skips creating the `aws_s3_bucket_public_access_block` resources. Your SCP already enforces public access blocking, so no manual action is needed.

---

## Troubleshooting

| Issue | Solution |
|---|---|
| `ModuleNotFoundError: No module named 'boto3'` | `pip install boto3` |
| Benchmark timeouts | Increase `--timeout` (e.g., 300). Use `--warmup` on first runs. |
| Docker build fails (proxy error) | Set `http_proxy`/`https_proxy` environment variables before running `terraform apply`. The build script auto-detects and forwards proxy settings to Docker. |
| Docker build fails (no internet) | Ensure the build machine has outbound internet access. The Dockerfile downloads the OpenVINO model during build. |
| `Error: Image directory not found` | Run `python download_images.py` to populate `./images/`. |
| S3 notification errors | Run `terraform apply` again — the standard Lambda version may still be provisioning. |
| Lambda returns "unsupported_format" | Only `.jpg`, `.jpeg`, `.png`, `.bmp`, `.tiff`, and `.webp` are supported. |
| `iam:CreateRole` 403 | See [Restricted Permissions](#restricted-permissions) above. |
| `s3:PutPublicAccessBlock` 403 | See [Restricted Permissions](#restricted-permissions) above. |
