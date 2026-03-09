# DNN Image Classification — Intel Xeon 7i Managed Instance vs Standard Lambda

This example deploys **two identical Lambda functions** running MobileNet V2 image classification via OpenCV DNN, then benchmarks them side by side:

| Function | Compute | Key Advantage |
|---|---|---|
| **Managed Instance** | Intel Xeon 7i (dedicated EC2) | Intel AMX hardware-accelerated matrix multiply |
| **Standard Serverless** | Shared Lambda infrastructure | No provisioned capacity, pure on-demand |

Both functions share the same container image, S3 buckets, and handler code. The benchmark uploads images to S3 with different key prefixes (`managed/` and `standard/`) to route to the respective function, then collects timing results for comparison.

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
│   AMX-enabled    │                 │                  │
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

## Prerequisites

- **AWS CLI** configured with credentials (`aws configure`)
- **Terraform** >= 1.0
- **Docker** (for building the Lambda container image)
- **Python** >= 3.8 with `pip`
- An existing **VPC** with private subnets (and NAT Gateway for outbound internet access)

## Directory Structure

```
dnn-image-classification/
├── main.tf                  # Terraform config (both Lambda functions)
├── variables.tf             # Input variables
├── outputs.tf               # Terraform outputs
├── versions.tf              # Provider requirements
├── terraform.tfvars.example # Example variable values
├── Dockerfile               # Container image (MobileNet V2 + OpenCV)
├── benchmark.py             # Benchmarking script
├── download_images.py       # Helper to download test images
├── images/                  # Test images for batch benchmarking
├── app/
│   ├── handler.py           # Lambda handler (classification + timing)
│   └── requirements.txt     # Python dependencies (for container)
└── README.md                # This file
```

## Step 1: Install Python Dependencies

The Lambda function's dependencies are bundled in the Docker image. You only need `boto3` locally for the benchmark script:

```bash
pip install boto3
```

> **Note:** Ensure the `python` / `pip` on your PATH corresponds to the correct interpreter. If using pyenv:
> ```bash
> pyenv shell 3.10.14   # or your preferred version
> pip install boto3
> ```

## Step 2: Download Test Images

A helper script downloads 500 free stock photos from [Lorem Picsum](https://picsum.photos) (Unsplash-sourced, freely licensed) into the `images/` folder:

```bash
python download_images.py
```

This creates 500 JPEG images (640x480, ~22.5 MB total) suitable for stressing DNN inference. The images are already included if you cloned the repository with the images folder populated.

To verify:

```bash
ls images/ | wc -l
# Expected: 500+
```

## Step 3: Configure Terraform Variables

Copy the example and edit with your environment values:

```bash
cp terraform.tfvars.example terraform.tfvars
```

Edit `terraform.tfvars`:

```hcl
owner_email = "your.email@domain.com"

region = "us-east-1"
name   = "intel-lambda-dnn"

# Your existing VPC resources
vpc_id = "vpc-xxxxxxxxxxxxxxxxx"

subnet_ids = [
  "subnet-xxxxxxxxxxxxxxxxx",
  "subnet-yyyyyyyyyyyyyyyyy",
]

# Optional: existing security group IDs (empty = creates a new one)
security_group_ids = []

# Optional: custom S3 bucket names (empty = auto-generated)
# input_bucket_name  = ""
# output_bucket_name = ""

# Number of inference iterations per invocation (higher = more visible AMX advantage)
# inference_iterations = 10
```

### Variable Reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `owner_email` | Yes | — | Email for resource tagging |
| `region` | No | `us-east-1` | AWS region |
| `name` | No | `intel-lambda-dnn` | Name prefix for all resources |
| `vpc_id` | Yes | — | Existing VPC ID |
| `subnet_ids` | Yes | — | List of private subnet IDs |
| `security_group_ids` | No | `[]` | Existing SG IDs (empty = create new) |
| `input_bucket_name` | No | `""` (auto) | Custom S3 input bucket name |
| `output_bucket_name` | No | `""` (auto) | Custom S3 output bucket name |
| `inference_iterations` | No | `10` | Inference iterations per invocation |

## Step 4: Deploy with Terraform

```bash
terraform init
terraform plan
terraform apply
```

This will:

1. Create an **ECR repository** and build/push the Docker image (MobileNet V2 ONNX + OpenCV)
2. Deploy the **Managed Instance Lambda** (Intel Xeon 7i via capacity provider) using the root module
3. Deploy a **Standard Serverless Lambda** as a baseline comparison
4. Create **S3 input and output buckets** with event notifications
5. Configure S3 notifications to route `managed/*` and `standard/*` uploads to the respective Lambda functions

> **Note:** The first `terraform apply` may take several minutes as Docker builds the image and the managed instance provisions.

After deployment, note the output values:

```bash
terraform output
```

Key outputs:

| Output | Description |
|---|---|
| `input_bucket_name` | S3 bucket for uploading test images |
| `output_bucket_name` | S3 bucket where classification results appear |
| `managed_function_name` | Name of the Intel Xeon 7i Lambda |
| `standard_function_name` | Name of the standard serverless Lambda |

## Step 5: Run the Benchmark

### Batch Mode (recommended — 500 images)

Uploads all images from `./images/` per iteration, triggering 100+ concurrent Lambda invocations:

```bash
python benchmark.py \
    --input-bucket $(terraform output -raw input_bucket_name) \
    --output-bucket $(terraform output -raw output_bucket_name) \
    --warmup \
    --timeout 180
```

### Batch Mode with Custom Image Folder

```bash
python benchmark.py \
    --input-bucket $(terraform output -raw input_bucket_name) \
    --output-bucket $(terraform output -raw output_bucket_name) \
    --image-dir /path/to/your/images/ \
    --warmup \
    --timeout 180
```

### Single Image Mode

```bash
python benchmark.py \
    --input-bucket $(terraform output -raw input_bucket_name) \
    --output-bucket $(terraform output -raw output_bucket_name) \
    --image-path images/image_0001.jpg \
    --iterations 5 \
    --warmup
```

### Benchmark Options

| Option | Default | Description |
|---|---|---|
| `--input-bucket` | *(required)* | S3 input bucket name |
| `--output-bucket` | *(required)* | S3 output bucket name |
| `--image-dir` | `./images` | Directory of images for batch mode |
| `--image-path` | — | Single image (overrides `--image-dir`) |
| `--iterations` | `5` | Number of benchmark iterations |
| `--warmup` | off | Run warmup invocations before timing (absorbs cold-start) |
| `--timeout` | `120` | Seconds to wait per result before timeout |

> **Tip:** Use `--warmup` on first runs. Managed instances need time to provision the underlying EC2 instance on the first invocation. Use `--timeout 180` or higher for batch runs.

## Step 6: Interpret the Results

The benchmark prints a comparison table like:

```
========================================================================
  DNN Image Classification — Intel Xeon 7i vs Standard Lambda
  Results: managed=500, standard=500
  Batch size: 500 images per iteration
  Inference iterations per invocation: 10
========================================================================
  Metric                     Managed (ms)  Standard (ms)    Speedup
  ------------------------- -------------- -------------- ----------
  Inference (avg/iter)             12.3           45.6       3.71x
  Inference (total)               123.0          456.0       3.71x
  Preprocessing                     8.2           15.1       1.84x
  Model Load                        1.2            1.3       1.08x
  Download                         25.0           30.0       1.20x
  Upload                           18.0           22.0       1.22x
  Total                           175.4          524.4       2.99x
  ------------------------- -------------- -------------- ----------

  Top prediction: golden_retriever (92.3%)
========================================================================
```

### Key Metrics

| Metric | What It Measures |
|---|---|
| **Inference (avg/iter)** | Average time for a single forward pass. This is where AMX acceleration is most visible. |
| **Inference (total)** | Total time across all inference iterations (`inference_iterations` setting). |
| **Preprocessing** | Image decode, resize, and normalization. |
| **Model Load** | Loading the ONNX model (cached after cold start — near zero on warm invocations). |
| **Download / Upload** | S3 I/O time (network-bound, less affected by compute type). |
| **Total** | End-to-end processing time per image. |
| **Speedup** | Ratio of Standard time / Managed time. Values > 1.0x mean the managed instance is faster. |

### What to Expect

- **Inference speedup**: Intel Xeon 7i with AMX typically shows **2-5x faster** inference compared to standard Lambda, depending on model complexity and iteration count.
- **Higher `inference_iterations`** amplifies the compute advantage — set to 50+ for dramatic differences.
- **Cold start**: Managed instances have a longer initial cold start (EC2 provisioning) but consistent warm performance. Use `--warmup` to exclude this from results.
- **Batch (500 images)**: Stresses concurrency — watch for throttling on the standard Lambda side vs. consistent throughput on the managed instance.

### Inspecting Raw Results

Result JSON files are saved to S3. To download and inspect:

```bash
# List results
aws s3 ls s3://$(terraform output -raw output_bucket_name)/results/ --recursive

# Download a single result
aws s3 cp s3://$(terraform output -raw output_bucket_name)/results/managed/image_0001_abc12345_result.json - | python -m json.tool
```

Each result file contains:

```json
{
  "source_file": "managed/image_0001_abc12345.jpg",
  "execution_mode": "managed",
  "cold_start": false,
  "inference_iterations": 10,
  "top5_predictions": [
    {"class": "golden_retriever", "confidence": 0.923456},
    {"class": "Labrador_retriever", "confidence": 0.034567}
  ],
  "timing_ms": {
    "download": 25.123,
    "model_load": 1.234,
    "preprocess": 8.567,
    "inference_total": 123.456,
    "inference_avg_per_iteration": 12.346,
    "upload": 18.901,
    "total": 177.281
  }
}
```

## Cleanup

To destroy all resources:

```bash
terraform destroy
```

This removes both Lambda functions, the ECR repository, S3 buckets (with `force_destroy`), IAM roles, and security groups.

## Troubleshooting

| Issue | Solution |
|---|---|
| `ModuleNotFoundError: No module named 'boto3'` | Install boto3: `pip install boto3`. Ensure the correct Python interpreter is active. |
| Benchmark timeouts | Increase `--timeout` (e.g., 300). Managed instances may need longer on first invocation to provision EC2. Always use `--warmup` on first runs. |
| `Error: Image directory not found` | Ensure `./images/` exists and contains images. Run `python download_images.py` to populate it. |
| Docker build fails | Ensure Docker daemon is running and you have ECR login permissions: `aws ecr get-login-password --region us-east-1 \| docker login --username AWS --password-stdin <account>.dkr.ecr.us-east-1.amazonaws.com` |
| S3 notification errors during `terraform apply` | The standard Lambda version may still be provisioning. Terraform retries automatically. If it persists, run `terraform apply` again. |
| Lambda returns "unsupported_format" | Only `.jpg`, `.jpeg`, `.png`, `.bmp`, `.tiff`, and `.webp` are supported. |
