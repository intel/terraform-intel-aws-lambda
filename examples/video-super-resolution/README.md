# Video Super Resolution (RAISR) on AWS Lambda

Deploy and benchmark **Intel RAISR video super resolution** powered by the [Intel Video Super Resolution Library](https://github.com/OpenVisualCloud/Video-Super-Resolution-Library) on AWS Lambda — comparing a dedicated **Intel Xeon 7i managed instance** against **standard serverless Lambda** and **AMD managed instances** to quantify the performance and cost advantages of Intel AVX-512 hardware acceleration.

---

## Why This Is Important

Video super resolution — upscaling low-resolution video to high-resolution — is a critical preprocessing step in media transcoding pipelines, content delivery, and video analytics. Standard serverless Lambda provides instant scaling but runs on shared infrastructure with no guarantees about the underlying CPU's SIMD capabilities.

**Intel Xeon 4th Gen (Sapphire Rapids)** processors include **AVX-512** and **AVX-512FP16** — advanced SIMD instruction sets that the RAISR algorithm is specifically optimised to leverage. By deploying Lambda on a managed Intel Xeon 7i instance, you unlock:

- **Significantly faster upscaling** via AVX-512 / AVX-512FP16 optimised native C++ code
- **Real-time or faster processing** for 2x upscaling of SD/HD content
- **Deterministic performance** from dedicated hardware rather than shared infrastructure
- **Lower cost per video** at production throughput — faster execution means fewer GB-seconds billed

---

## Key Features

- **RAISR FFmpeg Plugin** — Native C++ implementation of the enhanced RAISR (Rapid and Accurate Image Super Resolution) algorithm, integrated as an FFmpeg video filter
- **2x Upscaling** — Upscales video from SD→HD or HD→4K using trained filter coefficients with configurable quality presets (highres, lowres, denoise)
- **Intel AVX-512 Optimised** — Leverages AVX-512 and AVX-512FP16 on Intel Xeon Scalable processors for maximum throughput
- **Three-Way Comparison** — Intel Xeon 7i managed instance vs AMD EPYC c7a managed instance vs standard serverless Lambda
- **Automated Benchmark** — Upload test videos, collect per-video timing and speed metrics, generate HTML report with cost analysis
- **Live Cost Analysis** — Queries AWS Pricing API for real-time rates with break-even analysis
- **Configurable Pipeline** — Thread count, filter passes, filter presets, output codec (x264/x265), CRF quality
- **Fully Reproducible** — Terraform provisions all infrastructure; `terraform destroy` tears it all down

---

## Architecture

```
                      ┌──────────────┐
                      │  S3 Input    │
        ┌─────────────│    Bucket    │─────────────┐
        │             └──────┬───────┘             │
        │ managed/*          │ amd/*        standard/*
        ▼                    ▼                     ▼
┌────────────────┐  ┌────────────────┐  ┌────────────────┐
│ Lambda Managed │  │ Lambda Managed │  │Lambda Standard │
│ (Intel Xeon 7i)│  │ (AMD EPYC c7a)│  │ (Serverless)   │
│  AVX-512       │  │  AVX2          │  │                │
│  RAISR+FFmpeg  │  │  RAISR+FFmpeg  │  │  RAISR+FFmpeg  │
└───────┬────────┘  └───────┬────────┘  └───────┬────────┘
        │                   │                    │
        └───────────────────┼────────────────────┘
                            ▼
                  ┌──────────────────┐
                  │  S3 Output       │
                  │  Bucket          │
                  │  upscaled/{mode}/│
                  │  results/{mode}/ │
                  └──────────────────┘
```

All three functions share the same container image (FFmpeg + RAISR compiled from the Intel VSR Library), S3 buckets, and handler code. S3 key prefixes (`managed/`, `amd/`, `standard/`) route uploads to the respective Lambda function. Upscaled videos land in `upscaled/{mode}/` and JSON timing results in `results/{mode}/`.

---

## Background

### RAISR (Rapid and Accurate Image Super Resolution)

[RAISR](https://arxiv.org/pdf/1606.01299.pdf) is a machine-learning-based super resolution algorithm that uses trained filter coefficients to upscale images and video frames. Unlike deep learning approaches (which require GPU inference), RAISR achieves good quality-vs-performance tradeoffs using efficient linear filtering operations that map well to CPU SIMD instructions.

The [Intel Video Super Resolution Library](https://github.com/OpenVisualCloud/Video-Super-Resolution-Library) provides an enhanced RAISR implementation as an FFmpeg plugin (`vf_raisr`), developed in C++ and optimised for:

- **Intel AVX-512** (Skylake and later)
- **Intel AVX-512FP16** (Sapphire Rapids / 4th Gen Xeon)
- **Intel IPP** (Integrated Performance Primitives)

### Why Intel Xeon 7i?

The RAISR algorithm's core compute loop is dominated by vector operations on filter coefficients. Intel Xeon 7i (Sapphire Rapids) provides:

1. **AVX-512FP16**: Native half-precision floating point operations at 2x the throughput of FP32 AVX-512
2. **AVX-512**: Wider SIMD registers (512-bit) process more data per instruction cycle
3. **Intel IPP**: Optimised image processing primitives used by the RAISR library

AMD EPYC processors support AVX2 (256-bit) but not AVX-512FP16, meaning the RAISR plugin falls back to narrower instruction paths, resulting in lower throughput.

---

## Prerequisites

- **AWS CLI** configured with credentials (`aws configure`)
- **Terraform** >= 1.0
- **Docker** (for building the Lambda container image — the build compiles FFmpeg + RAISR from source)
- **Python** >= 3.8 with `pip`
- **FFmpeg** (locally, for generating test videos via `download_videos.py`)
- An existing **VPC** with private subnets (and NAT Gateway for outbound internet access)

> **Note**: The Docker build compiles FFmpeg and the RAISR library from source using the Intel oneAPI Base Toolkit. The initial build takes 15-30 minutes and produces an image of ~2-3 GB. Subsequent builds are faster due to Docker layer caching.

---

## Directory Structure

```
video-super-resolution/
├── main.tf                  # Terraform config (three Lambda functions)
├── variables.tf             # Input variables
├── outputs.tf               # Terraform outputs
├── versions.tf              # Provider requirements
├── terraform.tfvars.example # Example variable values
├── Dockerfile               # Multi-stage build (RAISR+FFmpeg from source)
├── benchmark.py             # Benchmarking script with cost analysis
├── download_videos.py       # Generate synthetic test videos
├── videos/                  # Test videos (generated by download_videos.py)
├── app/
│   ├── handler.py           # Lambda handler (RAISR FFmpeg pipeline)
│   └── requirements.txt     # Python dependencies (boto3)
└── README.md                # This file
```

---

## How to Run

### Step 1: Install Python Dependencies

```bash
pip install boto3
```

### Step 2: Generate Test Videos

```bash
python download_videos.py
```

This generates 10 synthetic test videos (640x480, 10 seconds each) in `videos/` using FFmpeg's built-in test sources. No external downloads required.

Options:
```bash
python download_videos.py --count 20 --duration 15
```

### Step 3: Configure Terraform Variables

```bash
cp terraform.tfvars.example terraform.tfvars
```

Edit `terraform.tfvars`:

```hcl
owner_email = "your.email@domain.com"
region      = "us-east-1"
name        = "intel-lambda-vsr"

vpc_id = "vpc-xxxxxxxxxxxxxxxxx"

subnet_ids = [
  "subnet-xxxxxxxxxxxxxxxxx",
  "subnet-yyyyyyyyyyyyyyyyy",
]

security_group_ids = []

# RAISR configuration (defaults are recommended)
# raisr_thread_count  = 20
# raisr_passes        = 2
# raisr_filter_folder = "filters_2x/filters_highres"
# video_codec         = "libx264"
# crf_quality         = 17
```

<details>
<summary><strong>Variable Reference</strong></summary>

| Variable | Required | Default | Description |
|---|---|---|---|
| `owner_email` | Yes | — | Email for resource tagging |
| `region` | No | `us-east-1` | AWS region |
| `name` | No | `intel-lambda-vsr` | Name prefix for all resources |
| `vpc_id` | Yes | — | Existing VPC ID |
| `subnet_ids` | Yes | — | List of private subnet IDs |
| `security_group_ids` | No | `[]` | Existing SG IDs (empty = create new) |
| `input_bucket_name` | No | `""` (auto) | Custom S3 input bucket name |
| `output_bucket_name` | No | `""` (auto) | Custom S3 output bucket name |
| `raisr_thread_count` | No | `20` | FFmpeg RAISR thread count |
| `raisr_passes` | No | `2` | RAISR filter passes (1=fast, 2=quality) |
| `raisr_filter_folder` | No | `filters_2x/filters_highres` | RAISR filter preset |
| `video_codec` | No | `libx264` | Output video codec |
| `crf_quality` | No | `17` | Encoding quality (0=lossless, 23=default) |

</details>

### Step 4: Deploy Infrastructure

```bash
terraform init
terraform plan
terraform apply
```

This provisions:
- ECR repository + Docker image (builds FFmpeg+RAISR from source)
- Intel managed instance Lambda (Xeon 7i with AVX-512)
- AMD managed instance Lambda (EPYC c7a)
- Standard serverless Lambda
- S3 input/output buckets with prefix-based routing
- IAM roles, security groups, VPC endpoints

### Step 5: Run Benchmark

```bash
python benchmark.py \
    --input-bucket $(terraform output -raw input_bucket_name) \
    --output-bucket $(terraform output -raw output_bucket_name) \
    --warmup \
    --iterations 3
```

The benchmark:
1. Optionally runs warmup invocations to absorb cold starts
2. Uploads test videos to `managed/`, `amd/`, and `standard/` prefixes
3. Waits for Lambda to process each video and produce result JSONs
4. Collects per-video timing metrics (download, RAISR processing, encoding, upload)
5. Queries AWS Pricing API for live cost rates
6. Generates a comparison report with cost analysis and break-even calculations
7. Saves an HTML report with Chart.js visualisations

### Benchmark Options

```bash
python benchmark.py --help

  --input-bucket       S3 input bucket name (required)
  --output-bucket      S3 output bucket name (required)
  --video-path         Path to a single test video
  --video-dir          Directory with test videos (default: ./videos)
  --iterations         Number of benchmark iterations (default: 3)
  --timeout            Timeout per result in seconds (default: 900)
  --warmup             Run warmup invocations first
  --no-live-pricing    Skip AWS Pricing API lookups
  --report             HTML report output path (default: benchmark_report.html)
```

### Step 6: Clean Up

```bash
terraform destroy
```

---

## Customisation

### RAISR Filter Presets

| Filter Folder | Description |
|---|---|
| `filters_2x/filters_highres` | **Default** — Sharpest output, two-pass upscaling |
| `filters_2x/filters_lowres` | Fastest performance, single-pass |
| `filters_2x/filters_denoise` | Denoised output, two-pass |
| `filters_1.5x/filters_highres` | 1.5x upscaling (set `raisr_passes=2`) |

### Output Codecs

| Codec | Variable Value | Notes |
|---|---|---|
| H.264 (AVC) | `libx264` | **Default** — widest compatibility |
| H.265 (HEVC) | `libx265` | Better compression, smaller files |

### Quality (CRF)

| CRF | Quality | File Size |
|---|---|---|
| 0 | Lossless | Very large |
| 17 | **Visually lossless** (default) | Large |
| 23 | Good quality | Medium |
| 28 | Acceptable | Small |

---

## References

1. [Intel Video Super Resolution Library](https://github.com/OpenVisualCloud/Video-Super-Resolution-Library) — Source code and documentation
2. [RAISR: Rapid and Accurate Image Super Resolution](https://arxiv.org/pdf/1606.01299.pdf) — Original paper
3. [AWS Video Super Resolution Tool](https://github.com/aws-samples/video-super-resolution-tool) — AWS Batch reference implementation
4. [Intel/AWS VSR White Paper](https://www.intel.com/content/www/us/en/content-details/820769/aws-compute-video-super-resolution-powered-by-the-intel-library-for-video-super-resolution.html) — Performance analysis
5. [VSR Performance on AWS](https://github.com/OpenVisualCloud/Video-Super-Resolution-Library/blob/main/docs/performance.md) — Benchmark data on EC2 Intel instances
