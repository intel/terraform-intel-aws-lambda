# ResNet-50 v1.5 INT8 Image Classification on AWS Lambda

Deploy and benchmark **ResNet-50 v1.5 INT8** image classification powered by **Intel OpenVINO Runtime** on AWS Lambda — comparing a dedicated **Intel Xeon 7i managed instance** against **standard serverless Lambda** to quantify the performance and cost advantages of Intel AMX hardware acceleration.

---

## Why This Is Important

Running deep learning inference in production at scale demands both **low latency** and **cost efficiency**. Standard serverless Lambda provides instant scaling but runs on shared, general-purpose infrastructure with no guarantees on the underlying CPU. For compute-intensive workloads like image classification, this leaves significant performance on the table.

**Intel Xeon 4th Gen (Sapphire Rapids)** processors include **Advanced Matrix Extensions (AMX)** — dedicated silicon for accelerating INT8 and BF16 matrix operations. By deploying Lambda on a managed Intel Xeon 7i instance, you unlock:

- **3-6x faster inference** on INT8 quantised models compared to standard Lambda
- **Deterministic performance** from dedicated hardware rather than shared infrastructure
- **Lower cost per inference** at production throughput — faster execution means fewer GB-seconds billed

This example provides a reproducible, apples-to-apples benchmark so you can measure the advantage on real workloads and make informed compute decisions.

---

## Key Features

- **INT8 Quantised Model** — ResNet-50 v1.5 quantised to INT8 precision, maximising throughput on Intel AMX TMUL (Tile Matrix Multiply) units with negligible accuracy loss (< 0.5% top-1 on ImageNet)
- **Batched Multi-Instance Inference** — Configurable batch size (default BS4) and concurrent inference threads (default 4) process up to 16 images per invocation cycle
- **Hardware-Accelerated Managed Lambda** — Intel Xeon 7i (c7i.xlarge) via AWS Lambda Capacity Providers, delivering dedicated AMX-accelerated compute
- **Automated Side-by-Side Benchmark** — One-command benchmark uploads 500 images via S3 prefix routing, collects per-image timing, and generates a detailed comparison report with cost analysis
- **OpenVINO MHA Fusion** — Multi-Head Attention fusion with BHLS tensor layout reduces memory overhead and improves throughput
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

## Key Differences from the MobileNet V2 Example

| Aspect | MobileNet V2 (DNN) Example | This Example (ResNet-50 INT8) |
|---|---|---|
| **Model** | MobileNet V2 (ONNX, FP32) | ResNet-50 v1.5 (OpenVINO IR, INT8) |
| **Framework** | OpenCV DNN | OpenVINO Runtime |
| **Precision** | FP32 | INT8 (quantised) — maximises AMX throughput |
| **Batching** | Single image per forward pass | Configurable batch size (default BS4) |
| **Multi-instance** | Single inference thread | Configurable concurrent instances (default 4) |
| **MHA Fusion** | N/A | BHLS layout via `OPENVINO_MHA_FUSION=BHLS` |
| **Python** | 3.12 | 3.8.20 (ww45 container compatibility) |

---

## Background

### INT8 Inference with Intel AMX

**INT8 quantisation** reduces model weights and activations from 32-bit floating point to 8-bit integers, cutting memory bandwidth by 4× and enabling Intel AMX's Tile Matrix Multiply (TMUL) unit to process INT8 matrix operations at up to **8× the throughput** of FP32 on the same hardware.

ResNet-50 v1.5 is an ideal candidate for INT8 quantisation because:
- The model architecture is well-studied and quantisation-friendly
- INT8 accuracy loss is negligible (< 0.5% top-1 on ImageNet)
- The compute profile is dominated by convolutions (matrix multiplies) that map directly to AMX TMUL

### Batched Multi-Instance Inference

This example uses two orthogonal parallelism strategies:

1. **Batched inference (BSX INT8)**: Multiple images are packed into a single tensor and processed in one forward pass. This amortises per-inference overhead (kernel launch, memory allocation) and improves throughput. Default batch size is 4 (`batch_size` variable).

2. **Multi-instance**: Multiple inference threads run concurrently on the same Lambda invocation, each executing independent batched forward passes. This saturates all available CPU cores. Default is 4 instances (`num_instances` variable), matching the c7i.xlarge vCPU count.

Combined, BS4 × 4 instances = 16 images processed concurrently per invocation cycle.

### MHA Fusion (BHLS)

OpenVINO's Multi-Head Attention (MHA) fusion optimisation with BHLS tensor layout is enabled via the `OPENVINO_MHA_FUSION=BHLS` environment variable. This fuses multiple attention-related operations into a single optimised kernel, reducing memory access overhead and improving throughput on attention-heavy model architectures.

---

## Prerequisites

- **AWS CLI** configured with credentials (`aws configure`)
- **Terraform** >= 1.0
- **Docker** (for building the Lambda container image)
- **Python** >= 3.8 with `pip`
- An existing **VPC** with private subnets (and NAT Gateway for outbound internet access)

---

## Directory Structure

```
resnet50-int8-classification/
├── main.tf                  # Terraform config (both Lambda functions)
├── variables.tf             # Input variables
├── outputs.tf               # Terraform outputs
├── versions.tf              # Provider requirements
├── terraform.tfvars.example # Example variable values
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

### Step 1: Install Python Dependencies

```bash
pip install boto3
```

### Step 2: Download Test Images

```bash
python download_images.py
```

This downloads 500 JPEG images (640×480) into `images/`.

### Step 3: Configure Terraform Variables

```bash
cp terraform.tfvars.example terraform.tfvars
```

Edit `terraform.tfvars`:

```hcl
owner_email = "your.email@domain.com"

region = "us-east-1"
name   = "intel-lambda-resnet50"

vpc_id = "vpc-xxxxxxxxxxxxxxxxx"

subnet_ids = [
  "subnet-xxxxxxxxxxxxxxxxx",
  "subnet-yyyyyyyyyyyyyyyyy",
]

security_group_ids = []

# INT8 batched inference configuration
batch_size    = 4   # Images per forward pass (BS4 INT8)
num_instances = 4   # Concurrent inference threads

# inference_iterations = 10
```

<details>
<summary><strong>Variable Reference</strong></summary>

| Variable | Required | Default | Description |
|---|---|---|---|
| `owner_email` | Yes | — | Email for resource tagging |
| `region` | No | `us-east-1` | AWS region |
| `name` | No | `intel-lambda-resnet50` | Name prefix for all resources |
| `vpc_id` | Yes | — | Existing VPC ID |
| `subnet_ids` | Yes | — | List of private subnet IDs |
| `security_group_ids` | No | `[]` | Existing SG IDs (empty = create new) |
| `input_bucket_name` | No | `""` (auto) | Custom S3 input bucket name |
| `output_bucket_name` | No | `""` (auto) | Custom S3 output bucket name |
| `inference_iterations` | No | `10` | Inference iterations per instance |
| `batch_size` | No | `4` | Images per forward pass (BSX INT8) |
| `num_instances` | No | `4` | Concurrent inference threads |

</details>

### Step 4: Deploy with Terraform

```bash
terraform init
terraform plan
terraform apply
```

This will:

1. Create an **ECR repository** and build/push the Docker image (ResNet-50 v1.5 INT8 + OpenVINO Runtime)
2. Deploy the **Managed Instance Lambda** (Intel Xeon 7i via capacity provider) using the root module
3. Deploy a **Standard Serverless Lambda** as a baseline comparison
4. Create **S3 input and output buckets** with event notifications
5. Configure S3 notifications to route `managed/*` and `standard/*` uploads to the respective Lambda functions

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

**Batch mode (recommended — 500 images):**

```bash
python benchmark.py \
    --input-bucket $(terraform output -raw input_bucket_name) \
    --output-bucket $(terraform output -raw output_bucket_name) \
    --warmup \
    --timeout 600
```

**Single image mode:**

```bash
python benchmark.py \
    --input-bucket $(terraform output -raw input_bucket_name) \
    --output-bucket $(terraform output -raw output_bucket_name) \
    --image-path images/image_0001.jpg \
    --iterations 5 \
    --warmup
```

<details>
<summary><strong>Benchmark Options</strong></summary>

| Option | Default | Description |
|---|---|---|
| `--input-bucket` | *(required)* | S3 input bucket name |
| `--output-bucket` | *(required)* | S3 output bucket name |
| `--image-dir` | `./images` | Directory of images for batch mode |
| `--image-path` | — | Single image (overrides `--image-dir`) |
| `--iterations` | `5` | Number of benchmark iterations |
| `--warmup` | off | Run warmup invocations before timing |
| `--timeout` | `120` | Seconds to wait per result before timeout |
| `--live-pricing` | **on** | Queries AWS Pricing API for current rates |
| `--no-live-pricing` | — | Use hardcoded default rates |
| `--instance-type` | `c7i.xlarge` | EC2 instance type for cost lookup |

</details>

---

## Interpreting the Results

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

## Troubleshooting

| Issue | Solution |
|---|---|
| `ModuleNotFoundError: No module named 'boto3'` | `pip install boto3` |
| Benchmark timeouts | Increase `--timeout` (e.g., 300). Use `--warmup` on first runs. |
| Docker build fails | Ensure Docker is running and ECR login is configured. The OpenVINO model download during build requires internet access. |
| `Error: Image directory not found` | Run `python download_images.py` to populate `./images/`. |
| S3 notification errors | Run `terraform apply` again — the standard Lambda version may still be provisioning. |
| Lambda returns "unsupported_format" | Only `.jpg`, `.jpeg`, `.png`, `.bmp`, `.tiff`, and `.webp` are supported. |
| OpenVINO model download fails during Docker build | The Dockerfile uses Intel Open Model Zoo tools (`omz_downloader`). Ensure the build environment has internet access. |
