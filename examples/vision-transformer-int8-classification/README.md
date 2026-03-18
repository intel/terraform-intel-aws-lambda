# ViT-B/16 INT8 Video Transcoding - Intel Xeon 7i Managed Instance vs Standard Lambda

This example deploys two identical Lambda functions that process uploaded videos with the same containerized pipeline:

1. FFmpeg H.264 transcoding
2. ViT-B/16 INT8 frame inference via OpenVINO
3. Timing + result JSON upload for cost/perf comparison

The two execution modes are:

| Function | Compute | Purpose |
|---|---|---|
| Managed Instance | Intel Xeon 7i backing instance | Dedicated Intel path to capture AMX INT8 throughput advantage |
| Standard Serverless | Shared Lambda fleet | Baseline serverless comparison |

Both functions share the same ECR image and S3 pipeline.

- Upload to `managed/` -> managed instance Lambda
- Upload to `standard/` -> standard Lambda

Outputs are written to:

- `results/managed/`
- `results/standard/`
- `results/<mode>/transcoded/*.mp4`

## Runtime and Optimization Profile

- Python: `3.10.14`
- Model: ViT-B/16 INT8 (NNCF quantized OpenVINO IR)
- OpenVINO + oneDNN CPU path with:
  - `ONEDNN_MAX_CPU_ISA=AVX512_CORE_AMX`
  - `OPENVINO_INFERENCE_PRECISION_HINT=i8`
  - `OPENVINO_MHA_FUSION=BHLS`
- Batched frame inference (`batch_size`)
- Multi-instance inference threads (`num_instances`)

## Open Source Framework Stack & Model Provenance

### Framework Sources & GitHub Links

This example uses Intel-backed open source projects throughout the pipeline:

| Component | GitHub Repository | Purpose | Why Used |
|-----------|-------------------|---------|----------|
| **OpenVINO** | [github.com/openvinotoolkit/openvino](https://github.com/openvinotoolkit/openvino) | INT8 inference engine & IR model format | Optimized for Intel CPUs; supports AMX INT8 acceleration via oneDNN |
| **NNCF** | [github.com/openvinotoolkit/nncf](https://github.com/openvinotoolkit/nncf) | INT8 quantization with calibration | Post-training quantization with minimal accuracy loss (<0.5% ImageNet top-1) |
| **FFmpeg** | [github.com/FFmpeg/FFmpeg](https://github.com/FFmpeg/FFmpeg) | Video transcoding to H.264 MP4 | Standard video processing; cross-platform codec support |
| **OpenCV** | [github.com/opencv/opencv](https://github.com/opencv/opencv) | Frame extraction & preprocessing | Fast frame decoding and image resizing |
| **PyTorch** | [github.com/pytorch/pytorch](https://github.com/pytorch/pytorch) | Model training & ONNX export | Industry standard for vision models |
| **torchvision** | [github.com/pytorch/vision](https://github.com/pytorch/vision) | Pre-trained ViT-B/16 weights | ImageNet1K pre-trained weights via `torchvision.models.ViT_B_16_Weights.IMAGENET1K_V1` |

### Model Provenance: ViT-B/16

**Original Source**: [torchvision.models.vit_b_16](https://pytorch.org/vision/stable/models/generated/torchvision.models.vit_b_16.html)
- Pre-trained on ImageNet-1K with 81.072% top-1 accuracy
- Paper: [An Image is Worth 16x16 Words: Transformers for Image Recognition at Scale](https://arxiv.org/abs/2010.11929) (Dosovitskiy et al., 2021)

**Conversion Pipeline**:
```
torchvision ViT-B/16 (PyTorch)
    ↓ (Dockerfile Stage 1)
ONNX Export (with dynamic batch support)
    ↓
OpenVINO Model Optimizer (mo.convert_model)
OpenVINO IR Format (.xml + .bin)
    ↓
NNCF Quantization (PERFORMANCE preset, 200 synthetic samples)
    ↓
INT8 OpenVINO IR (vit-int8.xml + vit-int8.bin)
```

### Label Source

ImageNet-1K class labels downloaded at build time from:
```
https://raw.githubusercontent.com/pytorch/hub/master/imagenet_classes.txt
```

## Prerequisites

- AWS CLI configured
- Terraform >= 1.0
- Docker
- Python 3.10+ for local helper scripts
- Existing VPC + private subnets

## Directory Structure

```text
vision-transformer-int8-classification/
|- main.tf
|- variables.tf
|- outputs.tf
|- versions.tf
|- terraform.tfvars.example
|- Dockerfile
|- benchmark.py
|- app/
|  |- handler.py
|  |- requirements.txt
|- README.md
```

## Step 1: Configure Variables

```bash
cp terraform.tfvars.example terraform.tfvars
```

Edit `terraform.tfvars` with your environment values (`vpc_id`, `subnet_ids`, `owner_email`).

## Step 2: Deploy

```bash
terraform init
terraform plan
terraform apply
```

## Step 2.5: Download Free Stock Videos

```bash
python download_videos.py --count 24
```

This stores videos in `./videos` for benchmark uploads.

## Step 3: Upload Test Videos

```bash
for mode in managed standard; do aws s3 sync ./videos "s3://$(terraform output -raw input_bucket_name)/$mode" --exclude "SOURCES.txt"; done
```

Validate uploaded files:

```bash
aws s3 ls "s3://$(terraform output -raw input_bucket_name)/managed" --recursive
aws s3 ls "s3://$(terraform output -raw input_bucket_name)/standard" --recursive
```

## Step 4: Run Benchmark Script (optional)

The benchmark script still compares managed vs standard end-to-end latency/cost. Use it the same way as before, but provide video files/paths.

Report output is always written to:

- `benchmark_report.html`

```bash
python benchmark.py \
  --input-bucket  $(terraform output -raw input_bucket_name) \
  --output-bucket $(terraform output -raw output_bucket_name) \
  --quick \
  --timeout 600
```

To run the full benchmark with all uploaded videos processed, use:

```bash
python3 benchmark.py \
  --input-bucket "$(terraform output -raw input_bucket_name)" \
  --output-bucket "$(terraform output -raw output_bucket_name)" \
  --max-videos 0 \
  --iterations 5 \
  --warmup \
  --timeout 1200
```

## Key Variables

| Variable | Default | Description |
|---|---|---|
| `inference_iterations` | 6 | Repeats each sampled-frame batch (validation-friendly default) |
| `batch_size` | 4 | Frames per ViT forward pass |
| `num_instances` | 2 | Concurrent inference worker threads |
| `frame_stride` | 16 | Decode every Nth frame for inference |
| `max_frames` | 32 | Maximum sampled frames analyzed per video |
| `transcode_preset` | ultrafast | FFmpeg x264 preset (keeps transcode overhead lower) |
| `transcode_crf` | 30 | FFmpeg quality setting |

## Recommended Profiles

- Fast validation profile (default): tuned to finish managed and standard quickly for CI/dev loops.
- Thesis stress profile: increase compute knobs for AMX separation tests.
  - `inference_iterations=40`
  - `batch_size=8`
  - `num_instances=4`
  - `frame_stride=4`
  - `max_frames=192`
  - `transcode_crf=28`

## Outputs

- `managed_function_name`
- `standard_function_name`
- `input_bucket_name`
- `output_bucket_name`
- `ecr_repository_url`

## Notes

- This keeps the same Terraform architecture as the `resnet50-int8-classification` example for direct managed-vs-standard comparability.
- Managed instance advantage becomes clearer as `inference_iterations`, `batch_size`, and `num_instances` increase.
- Very short videos may show less compute separation because transcode overhead dominates.
- The container/runtime are tuned for AMX INT8 throughput (`ONEDNN_MAX_CPU_ISA=AVX512_CORE_AMX`, `OPENVINO_INFERENCE_PRECISION_HINT=i8`, throughput hint + CPU pinning).
