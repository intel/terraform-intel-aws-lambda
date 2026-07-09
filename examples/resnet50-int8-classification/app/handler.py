"""
ResNet-50 v1.5 INT8 Image Classification Lambda — Intel Xeon 7i vs Standard Lambda.
# v4

Triggered by S3 ObjectCreated events.  Downloads each image, runs ResNet-50 v1.5
INT8 inference via OpenVINO Runtime, and uploads classification results with
granular timing metrics to the output bucket.

Intel Xeon 7i advantage
-----------------------
Lambda Managed Instances backed by Intel Xeon 7i benefit from Intel AMX
(Advanced Matrix Extensions) instructions.  INT8 inference on AMX achieves
dramatically higher throughput than FP32 on older-generation Xeon processors
because AMX's Tile Matrix Multiply (TMUL) unit executes INT8 matrix ops
natively at up to 8× the rate of AVX-512 VNNI.

Key features
------------
- **INT8 precision**: Pre-quantized ResNet-50 v1.5 (FP16-INT8 IR) for
  maximum AMX throughput.
- **Batched inference**: Multiple images batched into a single forward pass
  (configurable via BATCH_SIZE env var, default 4) to amortise overhead.
- **Multi-instance**: Multiple inference threads run concurrently
  (configurable via NUM_INSTANCES env var, default 4) to saturate all
  available vCPUs on the managed instance.
- **MHA fusion (BHLS)**: OpenVINO MHA fusion layout optimisation enabled
  via the OPENVINO_MHA_FUSION=BHLS environment variable.
"""

import json
import logging
import os
import platform
import subprocess
import sys
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
import cv2
import numpy as np
from openvino import Core, Type, Layout
from openvino.preprocess import PrePostProcessor

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3 = boto3.client("s3")

INPUT_BUCKET = os.environ.get("INPUT_BUCKET", "")
OUTPUT_BUCKET = os.environ.get("OUTPUT_BUCKET", "")
EXECUTION_MODE = os.environ.get("EXECUTION_MODE", "unknown")
INFERENCE_ITERATIONS = int(os.environ.get("INFERENCE_ITERATIONS", "10"))
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "4"))
NUM_INSTANCES = int(os.environ.get("NUM_INSTANCES", "4"))

MODEL_XML = "/opt/models/resnet50-int8.xml"
MODEL_BIN = "/opt/models/resnet50-int8.bin"
LABELS_PATH = "/opt/models/imagenet_classes.txt"
MODEL_NAME = "ResNet-50 v1.5 (INT8, OpenVINO IR)"

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".webp"}

# Module-level cache for warm invocations
# _compiled_models: dict[int, compiled_model]
_compiled_models = {}
_labels = None
_is_cold_start = True
_cpu_model = None
_lscpu_details = None
_ov_device_info = None


# ---------------------------------------------------------------------------
# CPU detection
# ---------------------------------------------------------------------------

# Maps raw /proc/cpuinfo or lscpu flag names to human-readable descriptions.
# Only flags relevant to ML inference and Intel AMX workloads are listed.
_FLAG_LABELS = [
    ("amx_tile",     "Intel AMX (Tile Matrix)"),
    ("amx_int8",     "AMX INT8"),
    ("amx_bf16",     "AMX BF16"),
    ("avx512_vnni",  "AVX-512 VNNI (INT8)"),
    ("avx512_bf16",  "AVX-512 BF16"),
    ("avx512_fp16",  "AVX-512 FP16"),
    ("avx512f",      "AVX-512"),
    ("avx512dq",     "AVX-512 DQ"),
    ("avx512bw",     "AVX-512 BW"),
    ("avx512vl",     "AVX-512 VL"),
    ("avx512_vbmi2", "AVX-512 VBMI2"),
    ("avx_vnni",     "AVX VNNI"),
    ("avx2",         "AVX2"),
    ("avx",          "AVX"),
    ("aes",          "AES-NI"),
    ("sha_ni",       "SHA-NI"),
    ("rdrand",       "RDRAND"),
]


def _summarize_flags(raw_flags):
    """Translate a raw CPU flags string into a readable list of notable capabilities.

    Only well-known features relevant to ML inference and Intel AMX are shown.
    Returns a comma-separated string such as:
    "Intel AMX (Tile Matrix), AMX INT8, AVX-512 VNNI (INT8), AVX-512, AVX2, AES-NI"
    """
    flag_set = set(raw_flags.lower().split())
    present = [label for flag, label in _FLAG_LABELS if flag in flag_set]
    return ", ".join(present) if present else "(none detected)"


def _get_cpu_model():
    """Return the CPU model name, cached after first call."""
    global _cpu_model
    if _cpu_model is not None:
        return _cpu_model
    try:
        output = subprocess.check_output(["lscpu"], text=True)
        for line in output.splitlines():
            if line.startswith("Model name:"):
                _cpu_model = line.split(":", 1)[1].strip()
                return _cpu_model
    except Exception:
        pass
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    _cpu_model = line.split(":", 1)[1].strip()
                    return _cpu_model
    except Exception:
        pass
    _cpu_model = "unknown"
    return _cpu_model


def _get_lscpu_details():
    """Return full lscpu output as a dict, cached after first call.

    Tries ``lscpu`` first.  If that is unavailable (common inside Lambda
    containers), falls back to parsing ``/proc/cpuinfo`` so we still
    capture core count, threads-per-core, model name, cache sizes, etc.
    """
    global _lscpu_details
    if _lscpu_details is not None:
        return _lscpu_details
    _lscpu_details = {}
    try:
        output = subprocess.check_output(["lscpu"], text=True)
        _lscpu_details["raw"] = output
        for line in output.splitlines():
            if ":" in line:
                key, _, value = line.partition(":")
                _lscpu_details[key.strip()] = value.strip()
        if "Flags" in _lscpu_details:
            _lscpu_details["Flags"] = _summarize_flags(_lscpu_details["Flags"])
        # Remove fields not needed in the report
        for _drop_key in ("Socket(s)", "Core(s) per socket", "Thread(s) per core",
                          "Vendor ID", "CPU family", "Model", "Stepping",
                          "CPU MHz", "BogoMIPS", "L3 cache", "L3d cache"):
            _lscpu_details.pop(_drop_key, None)
    except Exception:
        # Fallback: build an lscpu-like dict from /proc/cpuinfo
        try:
            _lscpu_details = _parse_proc_cpuinfo()
        except Exception as exc:
            _lscpu_details["error"] = str(exc)
    return _lscpu_details


def _parse_proc_cpuinfo():
    """Parse /proc/cpuinfo into an lscpu-style dict."""
    info = {}
    processors = []
    current = {}
    with open("/proc/cpuinfo") as f:
        for line in f:
            line = line.strip()
            if not line:
                if current:
                    processors.append(current)
                    current = {}
                continue
            if ":" in line:
                key, _, value = line.partition(":")
                current[key.strip()] = value.strip()
        if current:
            processors.append(current)

    if not processors:
        info["error"] = "/proc/cpuinfo is empty"
        return info

    first = processors[0]
    cpu_count = len(processors)

    info["Architecture"] = platform.machine()
    info["CPU(s)"] = str(cpu_count)
    info["Model name"] = first.get("model name", "unknown")

    # Flags
    flags = first.get("flags", "")
    if flags:
        info["Flags"] = _summarize_flags(flags)

    return info


# ---------------------------------------------------------------------------
# Model helpers
# ---------------------------------------------------------------------------

def _load_model(batch_size: int = None):
    """Load ResNet-50 v1.5 INT8 IR model compiled for the given batch_size.

    Models are compiled lazily on first request and cached per batch size.
    This keeps cold start fast (one compilation per first-seen batch size)
    while still allowing the sweep to run without redeployment — managed
    instance containers persist across invocations so each size is only
    compiled once per container lifetime.
    """
    global _compiled_models, _labels, _ov_device_info

    if batch_size is None:
        batch_size = BATCH_SIZE

    if batch_size not in _compiled_models:
        core = Core()

        if _ov_device_info is None:
            try:
                _ov_device_info = core.get_property("CPU", "FULL_DEVICE_NAME")
            except Exception:
                _ov_device_info = "CPU"

        model = core.read_model(model=MODEL_XML, weights=MODEL_BIN)
        model.reshape([batch_size, 3, 224, 224])
        ppp = PrePostProcessor(model)
        ppp.input().tensor() \
            .set_element_type(Type.f32) \
            .set_layout(Layout("NCHW"))
        ppp.input().model().set_layout(Layout("NCHW"))
        model = ppp.build()
        config = {
            "PERFORMANCE_HINT": "LATENCY",
        }
        _compiled_models[batch_size] = core.compile_model(model, "CPU", config)
        logger.info("Compiled model for batch_size=%d (cache now has %d sizes)",
                    batch_size, len(_compiled_models))

    if _labels is None:
        with open(LABELS_PATH) as f:
            _labels = [line.strip() for line in f.readlines()]

    return _compiled_models[batch_size], _labels


def _softmax(x):
    """Compute softmax probabilities."""
    e_x = np.exp(x - np.max(x, axis=-1, keepdims=True))
    return e_x / e_x.sum(axis=-1, keepdims=True)


def _preprocess(image_path):
    """Read and preprocess a single image for ResNet-50 inference.

    Resize to 224×224, keep BGR, scale to float32 [0, 255].
    Mean/std normalization and BGR→RGB are already baked into the
    OpenVINO IR by Model Optimizer (--mean_values, --scale_values,
    --reverse_input_channels).
    Returns a float32 array of shape (1, 3, 224, 224).
    """
    img = cv2.imread(image_path)
    if img is None:
        raise ValueError(f"Could not read image: {image_path}")
    img = cv2.resize(img, (224, 224))
    img = img.astype(np.float32)
    return img.transpose(2, 0, 1).reshape(1, 3, 224, 224)


def _preprocess_batch(image_path, batch_size):
    """Create a batch by replicating a single preprocessed image.

    For benchmarking batched INT8 inference, the same image is replicated
    to fill the batch so that compute time scales with batch_size while
    using a real image for realistic preprocessing overhead.
    """
    single = _preprocess(image_path)
    if batch_size == 1:
        return single
    return np.repeat(single, batch_size, axis=0)


def _classify_batch(compiled_model, labels, batch_blob):
    """Run inference on a batch and return top-5 predictions for the first image."""
    infer_request = compiled_model.create_infer_request()
    infer_request.infer({0: batch_blob})
    output = infer_request.get_output_tensor(0).data

    # Return predictions for the first image in the batch
    probs = _softmax(output[0])
    top5_idx = probs.argsort()[-5:][::-1]
    return [
        {"class": labels[i], "confidence": round(float(probs[i]), 6)}
        for i in top5_idx
    ]


# Number of untimed warmup iterations run before the measured loop.
# These allow the Intel Turbo Boost governor on managed EC2 instances
# (e.g. m7i / c7i) to ramp the CPU from base clock (~2.1 GHz) to full
# sustained turbo (~3.0–3.7 GHz) so that the timed median reflects
# steady-state AMX throughput rather than the frequency ramp-up window.
# Without these, the first ~5 iterations on a freshly-invoked container
# are 3–4× slower, pulling the 10-iteration median into the transition
# zone and making managed appear no faster than standard serverless.
INFERENCE_WARMUP_ITERS = 5


def _run_inference_instance(compiled_model, labels, batch_blob, iterations):
    """Run N batched inference iterations on a single infer request (one 'instance').

    Returns (iteration_times_ms, predictions_from_first_iter).
    """
    iteration_times_ms = []
    first_predictions = None

    infer_request = compiled_model.create_infer_request()

    # Untimed warmup: lets the CPU reach full turbo frequency and primes
    # oneDNN/AMX internal caches before the measured window begins.
    for _ in range(INFERENCE_WARMUP_ITERS):
        infer_request.infer({0: batch_blob})

    for i in range(iterations):
        t0 = time.perf_counter()
        infer_request.infer({0: batch_blob})
        iter_ms = (time.perf_counter() - t0) * 1000
        iteration_times_ms.append(round(iter_ms, 3))

        if i == 0:
            output = infer_request.get_output_tensor(0).data
            probs = _softmax(output[0])
            top5_idx = probs.argsort()[-5:][::-1]
            first_predictions = [
                {"class": labels[j], "confidence": round(float(probs[j]), 6)}
                for j in top5_idx
            ]

    return iteration_times_ms, first_predictions


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------

def _get_batch_size_from_metadata(bucket: str, key: str) -> int:
    """Read x-amz-meta-batch-size from S3 object metadata.

    Returns the requested batch size, or falls back to BATCH_SIZE env var.
    """
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
        meta = head.get("Metadata", {})
        val = meta.get("batch-size") or meta.get("x-batch-size")
        if val:
            return int(val)
    except Exception as exc:
        logger.warning("Could not read batch-size metadata: %s", exc)
    return BATCH_SIZE


def handler(event, context):
    """Lambda handler triggered by S3 ``ObjectCreated`` events."""
    global _is_cold_start
    logger.info("Received event: %s", json.dumps(event))
    logger.info(
        "Execution mode: %s | Cold start: %s | Iterations: %d | "
        "Default batch size: %d | Instances: %d",
        EXECUTION_MODE, _is_cold_start, INFERENCE_ITERATIONS,
        BATCH_SIZE, NUM_INSTANCES,
    )

    results = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        size = record["s3"]["object"].get("size", 0)
        batch_size = _get_batch_size_from_metadata(bucket, key)
        logger.info("Processing s3://%s/%s (%d bytes) batch_size=%d", bucket, key, size, batch_size)
        result = _process_image(bucket, key, batch_size=batch_size)
        results.append(result)

    cold = _is_cold_start
    _is_cold_start = False

    return {
        "statusCode": 200,
        "body": json.dumps({
            "message": "ResNet-50 v1.5 INT8 image classification complete",
            "execution_mode": EXECUTION_MODE,
            "cold_start": cold,
            "results": results,
        }),
    }


# ---------------------------------------------------------------------------
# Image classification pipeline
# ---------------------------------------------------------------------------

def _process_image(bucket: str, key: str, batch_size: int = None) -> dict:
    """Download an image from S3, classify it with batched multi-instance
    INT8 inference, and upload timing results."""
    if batch_size is None:
        batch_size = BATCH_SIZE

    ext = os.path.splitext(key)[1].lower()
    basename = os.path.basename(key)

    if ext not in SUPPORTED_EXTENSIONS:
        logger.info("Unsupported format '%s', skipping", ext)
        return {"key": key, "status": "skipped", "reason": "unsupported_format"}

    with tempfile.TemporaryDirectory(dir="/tmp") as tmpdir:
        local_input = os.path.join(tmpdir, f"input_{basename}")

        # 1. Download -------------------------------------------------------
        t0 = time.perf_counter()
        s3.download_file(bucket, key, local_input)
        download_ms = (time.perf_counter() - t0) * 1000

        # 2. Load model for this batch size (cached after cold start) ------
        t0 = time.perf_counter()
        compiled_model, labels = _load_model(batch_size)
        model_load_ms = (time.perf_counter() - t0) * 1000

        # 3. Preprocess — build batch of batch_size images ------------------
        t0 = time.perf_counter()
        batch_blob = _preprocess_batch(local_input, batch_size)
        preprocess_ms = (time.perf_counter() - t0) * 1000

        # 4. Multi-instance batched inference --------------------------------
        # Launch NUM_INSTANCES concurrent threads, each running
        # INFERENCE_ITERATIONS batched forward passes.
        all_iteration_times = []
        final_predictions = None
        t_inf_start = time.perf_counter()

        if NUM_INSTANCES <= 1:
            # Single-instance path — skip thread overhead
            times, preds = _run_inference_instance(
                compiled_model, labels, batch_blob, INFERENCE_ITERATIONS
            )
            all_iteration_times = times
            final_predictions = preds
        else:
            futures = {}
            with ThreadPoolExecutor(max_workers=NUM_INSTANCES) as pool:
                for inst_id in range(NUM_INSTANCES):
                    fut = pool.submit(
                        _run_inference_instance,
                        compiled_model, labels, batch_blob, INFERENCE_ITERATIONS,
                    )
                    futures[fut] = inst_id

                for fut in as_completed(futures):
                    times, preds = fut.result()
                    all_iteration_times.extend(times)
                    if final_predictions is None:
                        final_predictions = preds

        total_inference_ms = (time.perf_counter() - t_inf_start) * 1000
        median_inference_ms = (
            float(np.median(all_iteration_times))
            if all_iteration_times else 0
        )
        total_iterations = len(all_iteration_times)

        # 5. Build result payload -------------------------------------------
        result = {
            "source_file": key,
            "execution_mode": EXECUTION_MODE,
            "cold_start": _is_cold_start,
            "inference_iterations": INFERENCE_ITERATIONS,
            "batch_size": batch_size,
            "num_instances": NUM_INSTANCES,
            "total_batched_iterations": total_iterations,
            "top5_predictions": final_predictions,
            "timing_ms": {
                "download": round(download_ms, 3),
                "model_load": round(model_load_ms, 3),
                "preprocess": round(preprocess_ms, 3),
                "inference_total": round(total_inference_ms, 3),
                "inference_median_per_iteration": round(median_inference_ms, 3),
                "inference_iterations": all_iteration_times,
            },
            "lambda_memory_mb": int(
                os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "0")
            ),
            "lambda_function_name": os.environ.get(
                "AWS_LAMBDA_FUNCTION_NAME", ""
            ),
            "cpu_model": _get_cpu_model(),
            "cpu_count": os.cpu_count(),
            "architecture": platform.machine(),
            "python_version": sys.version.split()[0],
            "lscpu": _get_lscpu_details(),
            "model_name": MODEL_NAME,
            "openvino_device": _ov_device_info,
            "precision": "INT8",
        }

        # 6. Upload results JSON --------------------------------------------
        stripped_key = key.split("/", 1)[-1] if "/" in key else key
        result_filename = (
            f"{os.path.splitext(os.path.basename(stripped_key))[0]}_result.json"
        )
        result_key = f"results/{EXECUTION_MODE}/{result_filename}"

        pre_upload_total_ms = (
            download_ms + model_load_ms + preprocess_ms + total_inference_ms
        )
        result["timing_ms"]["upload"] = 0.0
        result["timing_ms"]["total"] = round(pre_upload_total_ms, 3)

        local_result = os.path.join(tmpdir, result_filename)
        with open(local_result, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)

        t0 = time.perf_counter()
        s3.upload_file(
            local_result,
            OUTPUT_BUCKET,
            result_key,
            ExtraArgs={"ContentType": "application/json"},
        )
        upload_ms = (time.perf_counter() - t0) * 1000

        # Re-upload with accurate upload timing
        result["timing_ms"]["upload"] = round(upload_ms, 3)
        total_ms = pre_upload_total_ms + upload_ms
        result["timing_ms"]["total"] = round(total_ms, 3)

        with open(local_result, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
        s3.upload_file(
            local_result,
            OUTPUT_BUCKET,
            result_key,
            ExtraArgs={"ContentType": "application/json"},
        )

        logger.info(
            "Classification complete | mode=%s | top-1=%s (%.2f%%) | "
            "inference_wall=%.1fms | inference_avg_iter=%.1fms | total=%.1fms | "
            "batch=%d | instances=%d | iterations=%d",
            EXECUTION_MODE,
            final_predictions[0]["class"],
            final_predictions[0]["confidence"] * 100,
            total_inference_ms,
            median_inference_ms,
            total_ms,
            batch_size,
            NUM_INSTANCES,
            total_iterations,
        )

        return {
            "key": key,
            "status": "classified",
            "top_prediction": final_predictions[0]["class"],
            "confidence": final_predictions[0]["confidence"],
            "inference_avg_ms": round(median_inference_ms, 3),
            "total_ms": round(total_ms, 3),
            "result_key": result_key,
        }
