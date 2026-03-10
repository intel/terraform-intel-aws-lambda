"""
DNN Image Classification Lambda — Intel Xeon 7i vs Standard Lambda comparison.

Triggered by S3 ObjectCreated events.  Downloads each image, runs MobileNet V2
inference via OpenCV DNN, and uploads classification results with granular
timing metrics to the output bucket.

Intel Xeon 7i advantage
-----------------------
Lambda Managed Instances backed by Intel Xeon 7i benefit from Intel AMX
(Advanced Matrix Extensions) instructions, providing hardware-accelerated
matrix multiplication that significantly speeds up DNN inference workloads.
"""

import json
import logging
import os
import subprocess
import tempfile
import time
import urllib.parse

import boto3
import cv2
import numpy as np

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3 = boto3.client("s3")

INPUT_BUCKET = os.environ.get("INPUT_BUCKET", "")
OUTPUT_BUCKET = os.environ.get("OUTPUT_BUCKET", "")
EXECUTION_MODE = os.environ.get("EXECUTION_MODE", "unknown")
INFERENCE_ITERATIONS = int(os.environ.get("INFERENCE_ITERATIONS", "10"))

MODEL_PATH = "/opt/models/mobilenetv2-7.onnx"
LABELS_PATH = "/opt/models/imagenet_classes.txt"
MODEL_NAME = "MobileNet V2 (ONNX)"

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".webp"}

# Module-level cache for warm invocations
_net = None
_labels = None
_is_cold_start = True
_cpu_model = None


# ---------------------------------------------------------------------------
# CPU detection
# ---------------------------------------------------------------------------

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
    # Fallback: parse /proc/cpuinfo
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


# ---------------------------------------------------------------------------
# Model helpers
# ---------------------------------------------------------------------------

def _load_model():
    """Load MobileNet V2 ONNX model and ImageNet labels.  Cached after first call."""
    global _net, _labels
    if _net is None:
        _net = cv2.dnn.readNetFromONNX(MODEL_PATH)
        with open(LABELS_PATH) as f:
            _labels = [line.strip() for line in f.readlines()]
    return _net, _labels


def _softmax(x):
    """Compute softmax probabilities."""
    e_x = np.exp(x - np.max(x))
    return e_x / e_x.sum()


def _preprocess(image_path):
    """Read and preprocess image for MobileNet V2 inference.

    Resize to 224x224, convert BGR→RGB, normalize with ImageNet mean/std.
    Returns a float32 NCHW blob ready for ``net.setInput()``.
    """
    img = cv2.imread(image_path)
    if img is None:
        raise ValueError(f"Could not read image: {image_path}")
    img = cv2.resize(img, (224, 224))
    img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    img = img.astype(np.float32) / 255.0
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    img = (img - mean) / std
    return img.transpose(2, 0, 1).reshape(1, 3, 224, 224).astype(np.float32)


def _classify(net, labels, blob):
    """Run a single forward pass and return top-5 predictions."""
    net.setInput(blob)
    output = net.forward()
    probs = _softmax(output[0])
    top5_idx = probs.argsort()[-5:][::-1]
    return [
        {"class": labels[i], "confidence": round(float(probs[i]), 6)}
        for i in top5_idx
    ]


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------

def handler(event, context):
    """Lambda handler triggered by S3 ``ObjectCreated`` events."""
    global _is_cold_start
    logger.info("Received event: %s", json.dumps(event))
    logger.info(
        "Execution mode: %s | Cold start: %s | Iterations: %d",
        EXECUTION_MODE, _is_cold_start, INFERENCE_ITERATIONS,
    )

    results = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        size = record["s3"]["object"].get("size", 0)
        logger.info("Processing s3://%s/%s (%d bytes)", bucket, key, size)
        result = _process_image(bucket, key)
        results.append(result)

    cold = _is_cold_start
    _is_cold_start = False

    return {
        "statusCode": 200,
        "body": json.dumps({
            "message": "DNN image classification complete",
            "execution_mode": EXECUTION_MODE,
            "cold_start": cold,
            "results": results,
        }),
    }


# ---------------------------------------------------------------------------
# Image classification pipeline
# ---------------------------------------------------------------------------

def _process_image(bucket: str, key: str) -> dict:
    """Download an image from S3, classify it, and upload timing results."""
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

        # 2. Load model (cached after first cold start) --------------------
        t0 = time.perf_counter()
        net, labels = _load_model()
        model_load_ms = (time.perf_counter() - t0) * 1000

        # 3. Preprocess image -----------------------------------------------
        t0 = time.perf_counter()
        blob = _preprocess(local_input)
        preprocess_ms = (time.perf_counter() - t0) * 1000

        # 4. Inference — run N iterations to accumulate compute time --------
        iteration_times_ms = []
        final_predictions = None

        for i in range(INFERENCE_ITERATIONS):
            t0 = time.perf_counter()
            predictions = _classify(net, labels, blob)
            iter_ms = (time.perf_counter() - t0) * 1000
            iteration_times_ms.append(round(iter_ms, 3))
            if i == 0:
                final_predictions = predictions

        total_inference_ms = sum(iteration_times_ms)
        avg_inference_ms = total_inference_ms / INFERENCE_ITERATIONS

        # 5. Build result payload -------------------------------------------
        result = {
            "source_file": key,
            "execution_mode": EXECUTION_MODE,
            "cold_start": _is_cold_start,
            "inference_iterations": INFERENCE_ITERATIONS,
            "top5_predictions": final_predictions,
            "timing_ms": {
                "download": round(download_ms, 3),
                "model_load": round(model_load_ms, 3),
                "preprocess": round(preprocess_ms, 3),
                "inference_total": round(total_inference_ms, 3),
                "inference_avg_per_iteration": round(avg_inference_ms, 3),
                "inference_iterations": iteration_times_ms,
            },
            "lambda_memory_mb": int(
                os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "0")
            ),
            "lambda_function_name": os.environ.get(
                "AWS_LAMBDA_FUNCTION_NAME", ""
            ),
            "cpu_model": _get_cpu_model(),
            "model_name": MODEL_NAME,
        }

        # 6. Upload results JSON --------------------------------------------
        # Strip the prefix (managed/ or standard/) for the output path
        stripped_key = key.split("/", 1)[-1] if "/" in key else key
        result_filename = (
            f"{os.path.splitext(os.path.basename(stripped_key))[0]}_result.json"
        )
        result_key = f"results/{EXECUTION_MODE}/{result_filename}"

        # First upload: write result with upload=0 to measure upload latency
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

        # Re-upload with accurate upload timing included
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
            "inference_avg=%.1fms | total=%.1fms | iterations=%d",
            EXECUTION_MODE,
            final_predictions[0]["class"],
            final_predictions[0]["confidence"] * 100,
            avg_inference_ms,
            total_ms,
            INFERENCE_ITERATIONS,
        )

        return {
            "key": key,
            "status": "classified",
            "top_prediction": final_predictions[0]["class"],
            "confidence": final_predictions[0]["confidence"],
            "inference_avg_ms": round(avg_inference_ms, 3),
            "total_ms": round(total_ms, 3),
            "result_key": result_key,
        }
