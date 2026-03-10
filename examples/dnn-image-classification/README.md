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

## Background

### AWS Lambda: Serverless vs Managed Instances

AWS Lambda traditionally runs functions on shared, ephemeral infrastructure that AWS manages entirely — this is the **serverless** model. You upload code, AWS allocates compute on demand, and you pay only for the milliseconds your function executes. The underlying hardware is opaque: you have no control over CPU generation, cache topology, or instruction set extensions available to your workload.

In late 2024, AWS introduced **Lambda Managed Instances** [[3]](#references), which allow a Lambda function to run on a **dedicated EC2 instance** that you specify. The Lambda programming model stays the same (S3 triggers, event-driven invocations, automatic scaling within the instance), but the compute substrate is now a known, persistent machine. Key differences:

| Aspect | Standard Serverless | Managed Instance |
|---|---|---|
| **Compute** | Shared fleet, hardware chosen by AWS | Dedicated EC2 instance you select (e.g., c7i.xlarge) |
| **CPU control** | None — may land on any generation | Full — specific instance family guarantees CPU features |
| **Pricing** | Per-GB-second + per-request | EC2 hourly rate + 15% management fee + per-request (no GB-second duration charge) |
| **Cold start** | Fast (~100-500 ms) but variable | Slower initial provision (EC2 launch), then consistently warm |
| **Concurrency** | Up to thousands of parallel executions | Bounded by instance vCPUs/memory |
| **Best for** | Bursty, low-compute, high-fanout workloads | Sustained compute-heavy workloads needing specific hardware (AI/ML inference, HPC, crypto) |

Managed instances are ideal when your workload benefits from specific hardware features — like Intel AMX — that standard serverless infrastructure may or may not provide.

### Intel Xeon Scalable Processors (7i / Sapphire Rapids)

The **Intel Xeon 7i** series (codenamed Sapphire Rapids, available on AWS as the `c7i` instance family) is Intel's 4th Generation Xeon Scalable processor [[4]](#references). For AI/ML inference workloads, the key differentiator is **Intel AMX (Advanced Matrix Extensions)**:

- **AMX** introduces dedicated matrix-multiply hardware (the Tile Matrix Multiply unit, or TMUL) directly on the CPU die. For INT8 and BF16 matrix operations, AMX delivers up to **8x higher throughput** per core compared to the previous generation's AVX-512 VNNI instructions.
- **Why it matters for this benchmark:** Neural network inference is dominated by matrix multiplications (convolutions are implemented as GEMMs). MobileNet V2's forward pass through OpenCV DNN uses these operations heavily. When running on a Xeon 7i managed instance, OpenCV's DNN backend automatically leverages AMX-accelerated paths, producing measurably faster inference with zero code changes.
- **No GPU required:** AMX delivers GPU-class inference acceleration on CPUs, eliminating the need for GPU instances (p3, g4, g5) for many real-time inference workloads — at a fraction of the cost.

The `c7i.xlarge` instance used in this benchmark provides 4 vCPUs and 8 GB memory with AMX support. The standard serverless Lambda runs on AWS's shared fleet, which typically uses older-generation Xeon processors without AMX. This hardware gap is what the benchmark quantifies.

### Why Use Lambda Managed Instances with Intel EC2

Lambda Managed Instances with Intel-based EC2 instances offer several advantages over standard serverless Lambda:

1. **Multi-concurrency per instance** — Each EC2 instance handles multiple concurrent invocations, unlike standard Lambda where each invocation runs in its own isolated microVM. This means higher throughput per dollar of compute.

2. **Intel hardware accelerators** — Users can select specific Intel-based EC2 instance types (e.g., `c7i` with Intel AMX) to leverage processor-specific accelerators for performance or cost optimization. Standard Lambda provides no control over the underlying CPU generation or instruction set extensions.

3. **EC2 pricing discounts** — Managed instances run on EC2, making them eligible for Savings Plans, Reserved Instances, and Spot pricing — discounts unavailable to standard serverless Lambda.

4. **Hybrid serverless + EC2 model** — Combines Lambda's event-driven programming model (S3 triggers, automatic invocation routing, zero infrastructure management) with EC2's control over instance type, CPU features, and predictable performance. You get serverless simplicity with EC2 flexibility.

5. **Predictable workload cost savings** — For steady, predictable workloads, the EC2 hourly rate + 15% management fee model is significantly cheaper than Lambda's per-invocation + per-GB-second duration billing, which penalizes sustained compute.

6. **No cold starts for steady workloads** — The underlying EC2 instance stays provisioned and warm, eliminating cold-start latency that affects standard Lambda. After initial instance provisioning, subsequent invocations execute immediately on pre-warmed compute.

### Why This Comparison Matters

By running the exact same container image and handler code on both compute substrates, this benchmark isolates the **hardware acceleration benefit** from all other variables. The only difference is the CPU executing the inference:

- Same Docker image (MobileNet V2 ONNX + OpenCV 4.x)
- Same Lambda memory allocation (4096 MB)
- Same S3 input/output flow
- Same Python handler code with identical preprocessing

This makes the speedup and cost savings directly attributable to the Intel Xeon 7i's AMX hardware.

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

Uploads all images from `./images/` per iteration, triggering 500+ concurrent Lambda invocations:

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
| `--live-pricing` | **on** (default) | Queries the AWS Pricing API for current Lambda and EC2 rates. Enabled by default |
| `--no-live-pricing` | — | Disable live lookups and use hardcoded default rates instead |
| `--instance-type` | `c7i.xlarge` | EC2 instance type for managed-instance cost lookup |
| `--managed-hourly-rate` | `0.178` | Override the managed instance hourly cost (USD) |
| `--serverless-gb-second-rate` | `0.0000166667` | Override the serverless Lambda per-GB-second rate (USD) |

> **Tip:** Use `--warmup` on first runs. Managed instances need time to provision the underlying EC2 instance on the first invocation. Use `--timeout 180` or higher for batch runs.

## Step 6: Interpret the Results

### How Metrics Are Measured

Every metric in the benchmark report originates from one of two measurement layers: **per-image Lambda timing** (measured inside the Lambda handler via `time.perf_counter()`) and **client-side wall-clock timing** (measured by `benchmark.py` from the machine running the script).

#### Per-Image Lambda Timing (handler.py)

Each Lambda invocation processes one image through a timed pipeline. Every phase is bracketed by `time.perf_counter()` calls (microsecond-precision monotonic clock) inside the Lambda handler:

| Phase | What Is Timed | How It's Measured |
|---|---|---|
| **Download** | S3 `download_file()` of the input image to `/tmp` | `time.perf_counter()` around `s3.download_file()` |
| **Model Load** | Loading the MobileNet V2 ONNX model via `cv2.dnn.readNetFromONNX()` | `time.perf_counter()` around `_load_model()`. The model is cached in a global after the first call, so warm invocations report ~0 ms |
| **Preprocess** | Reading the image with OpenCV, resizing to 224x224, BGR→RGB conversion, ImageNet mean/std normalization, and reshaping to NCHW float32 blob | `time.perf_counter()` around `_preprocess()` |
| **Inference (per-iteration)** | A single `net.setInput()` + `net.forward()` pass through MobileNet V2 | Each of the N iterations (default 10, controlled by `inference_iterations` Terraform variable) is individually timed. This is where Intel AMX hardware acceleration on the Xeon 7i produces the largest speedup |
| **Inference (total)** | Sum of all N individual iteration times | `sum(iteration_times_ms)` |
| **Inference (avg/iter)** | Arithmetic mean of the N iteration times | `total_inference_ms / N` |
| **Upload** | S3 `upload_file()` of the result JSON | `time.perf_counter()` around `s3.upload_file()`. Measured on the first upload, then the result JSON is re-uploaded with the accurate timing included |
| **Total** | Sum of Download + Model Load + Preprocess + Inference (total) | `download_ms + model_load_ms + preprocess_ms + total_inference_ms` |

Each Lambda writes its timing results as a JSON file to the S3 output bucket. The benchmark script collects all of these JSONs and aggregates them.

#### Aggregate Metrics (benchmark.py)

The benchmark script runs multiple iterations (default 5), each uploading all images to both `managed/` and `standard/` S3 prefixes. Results are aggregated as follows:

| Metric | How It's Computed |
|---|---|
| **Per-Image Averages** | Arithmetic mean of each timing field across all collected result JSONs (e.g., 2540 managed results → average of 2540 `inference_avg_per_iteration` values) |
| **Speedup** | `Standard_avg / Managed_avg` for each metric. Values > 1.0x mean managed is faster |
| **Wall-Clock Time Per Iteration** | Measured client-side with `time.time()` — the elapsed time from when result collection starts (after S3 uploads are complete) to when the last result JSON is received for that iteration. Upload time is reported separately in the console output. This reflects real-world result-collection latency including Lambda scheduling, execution, and S3 propagation |
| **Wall-Clock Total** | Sum of all per-iteration wall-clock times |
| **Sum of Lambda Processing** | Sum of all per-image `total` values across every invocation (pure compute time inside Lambda, no client overhead) |
| **Sum of Inference Time** | Sum of all per-image `inference_total` values across every invocation |
| **Per-Image Total Time Distribution** | Every individual image's `total` time plotted as a scatter chart, sorted by value, showing the spread and outliers |

#### Cost Estimation (benchmark.py)

Cost estimates are derived from the measured timing data and pricing rates. By default the script queries the [AWS Pricing API](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/price-changes.html) at runtime for **live** Lambda and EC2 rates in your deployment region. If the API call fails, it falls back to hardcoded defaults. Pass `--no-live-pricing` to skip the API call entirely.

The following rates are fetched (or used as fallback defaults*):

| Rate | Fallback Default* | Source |
|---|---|---|
| Serverless Lambda GB-second | $0.0000166667 | AWS Lambda pricing, us-east-1, x86 [[1]](#references) |
| Serverless Lambda request | $0.0000002 ($0.20 / 1M) | AWS Lambda pricing, us-east-1 [[1]](#references) |
| EC2 instance hourly (managed) | $0.178 | EC2 c7i.xlarge on-demand, us-east-1 [[2]](#references) |
| Management fee | 15% of EC2 cost | AWS Lambda Managed Instances pricing [[3]](#references) |
| Managed request | $0.0000002 ($0.20 / 1M) | AWS Lambda pricing, us-east-1 [[1]](#references) |

> \* Hardcoded fallback values were pulled from the AWS Pricing API on **March 9, 2026**. Actual rates may have changed since then — use live pricing (the default) for the most current figures.

**Managed instance cost** includes three components. Unlike standard serverless Lambda, managed instances do **not** incur a per-duration GB-second charge — the compute cost is absorbed by the EC2 instance:

| Component | Formula |
|---|---|
| **EC2 instance (amortised)** | `sum(duration_sec)` for all managed invocations × `(hourly_rate ÷ 3600)` |
| **15% management fee** | `EC2 instance cost × 0.15` |
| **Request charge** | `number_of_invocations × $0.20 / 1M` |
| **Managed total** | EC2 instance cost + management fee + request charge |

**Serverless cost**:

| Component | Formula |
|---|---|
| **Compute cost** | `sum(duration_sec × memory_GB)` for all standard invocations × GB-second rate |
| **Request cost** | `number_of_invocations × request_rate` |
| **Serverless total** | Compute cost + Request cost |

**Derived metrics**:

| Metric | Formula |
|---|---|
| **Cost per image** | Total cost ÷ number of images processed |
| **Savings %** | `(1 − managed_total / serverless_total) × 100` |
| **24-hour projection** | `86400 / avg_per_image_seconds` = images processable in 24h; multiplied by per-image cost |

#### Break-Even Analysis

The benchmark computes the **break-even throughput** — the number of images per hour at which managed instances become cheaper than serverless Lambda. This answers the key question: *"When should I use managed vs serverless?"*

The math:
- **Managed cost per hour** = EC2 hourly rate × 1.15 (management fee) + requests. This is a **fixed cost** — you pay it whether the instance processes 1 image or 10,000.
- **Serverless cost per hour** = images × (duration_sec × memory_GB × GB-second rate + request rate). This scales linearly with throughput.
- **Break-even** = managed fixed hourly cost ÷ serverless per-image cost

Below the break-even point, serverless is cheaper (you pay only for what you use). Above it, managed is cheaper (the fixed EC2 cost is amortised across enough images). The HTML report includes a line chart showing both cost curves with the crossover point marked.

#### Instance Size Cost Comparison

When live pricing is enabled (the default), the benchmark queries the AWS Pricing API for multiple `c7i` instance sizes (`c7i.xlarge`, `c7i.2xlarge`, `c7i.4xlarge`) and projects cost-per-image and break-even throughput for each. This helps you choose the right instance size for your workload:

| Instance | vCPUs | RAM | Trade-off |
|---|---|---|---|
| `c7i.xlarge` | 4 | 8 GB | Lowest hourly cost, best for moderate throughput |
| `c7i.2xlarge` | 8 | 16 GB | Higher concurrent capacity, potentially faster per-image |
| `c7i.4xlarge` | 16 | 32 GB | Maximum throughput, highest break-even threshold |

> **Note:** The projected per-image costs assume the same processing time as measured on the deployed instance. Larger instances may process images faster due to more cores and cache, which would reduce actual per-image costs.

To look up pricing for a different instance type:

```bash
python benchmark.py \
    --input-bucket ... --output-bucket ... \
    --instance-type c7i.2xlarge
```

**Disable live pricing** and use hardcoded fallback rates:

```bash
python benchmark.py \
    --input-bucket ... --output-bucket ... \
    --no-live-pricing
```

**Manual overrides** — specify exact rates directly (overrides both live and default):

```bash
python benchmark.py \
    --input-bucket ... --output-bucket ... \
    --no-live-pricing \
    --managed-hourly-rate 0.204 \
    --serverless-gb-second-rate 0.0000166667
```

> **\* Disclaimer:** All cost figures are estimates and should not be treated as exact billing amounts. Even with live pricing, actual AWS costs vary by:
> - **Pricing tier** — Savings Plans, Reserved Instances, and Spot pricing can significantly reduce EC2 costs
> - **Lambda free tier** — the first 1M requests and 400,000 GB-seconds per month are free
> - **Idle time** — the managed cost model assumes full utilization; in practice, provisioned instances incur cost even when idle
> - **Data transfer & S3** — S3 storage, PUT/GET requests, and cross-AZ/cross-region data transfer fees are not included
>
> Always consult the [AWS Lambda Pricing](https://aws.amazon.com/lambda/pricing/) and [EC2 Pricing](https://aws.amazon.com/ec2/pricing/) pages for current rates in your region.

## References

| # | Source | URL |
|---|---|---|
| [1] | AWS Lambda Pricing — Serverless (on-demand compute, requests) | https://aws.amazon.com/lambda/pricing/ |
| [2] | Amazon EC2 On-Demand Pricing — c7i instance family | https://aws.amazon.com/ec2/pricing/on-demand/ |
| [3] | AWS Lambda Managed Instances Pricing — EC2 cost + 15% management fee | https://aws.amazon.com/lambda/pricing/ ("Managed instances" tab) |
| [4] | Intel Xeon Scalable Processors — 4th Gen (Sapphire Rapids) with AMX | https://www.intel.com/content/www/us/en/products/details/processors/xeon/scalable.html |

#### Warmup Handling

When `--warmup` is passed, the benchmark script uploads a single test image to each Lambda before starting timed iterations. This absorbs:
- **Cold start latency** — the Lambda runtime initialization overhead
- **EC2 provisioning time** — for managed instances, the first invocation may need to provision the underlying Intel Xeon 7i EC2 instance
- **Model loading** — the ONNX model is loaded on first invocation and cached globally for subsequent warm calls

Warmup results are excluded from all timing aggregations and cost calculations.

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
    "inference_iterations": [12.1, 12.5, 12.3, 12.2, 12.4, 12.6, 12.1, 12.3, 12.5, 12.4],
    "upload": 18.901,
    "total": 177.281
  },
  "lambda_memory_mb": 4096,
  "lambda_function_name": "intel-lambda-dnn-managed"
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
