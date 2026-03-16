"""ViT-B/16 INT8 video transcoding + frame inference Lambda.

For each uploaded video object, this handler:
1) downloads the source from S3,
2) transcodes it to H.264 MP4 via FFmpeg,
3) samples frames from the transcoded output,
4) runs batched INT8 ViT-B/16 inference with multi-instance threading, and
5) uploads both the transcoded video and timing JSON to the output bucket.

The pipeline is tuned for Intel Xeon 7i managed instances where AMX improves
INT8 transformer throughput. Standard Lambda runs the same container and
settings for apples-to-apples comparison.
"""

import json
import logging
import os
import subprocess
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Tuple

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
FRAME_STRIDE = int(os.environ.get("FRAME_STRIDE", "12"))
MAX_FRAMES = int(os.environ.get("MAX_FRAMES", "64"))
TRANSCODE_PRESET = os.environ.get("TRANSCODE_PRESET", "medium")
TRANSCODE_CRF = int(os.environ.get("TRANSCODE_CRF", "23"))

MODEL_XML = "/opt/models/vit-int8.xml"
MODEL_BIN = "/opt/models/vit-int8.bin"
LABELS_PATH = "/opt/models/imagenet_classes.txt"
MODEL_NAME = "ViT-B/16 (INT8, OpenVINO IR, batched multi-instance)"

SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}

# Module-level cache for warm invocations
_compiled_model = None
_labels = None
_is_cold_start = True
_cpu_model = None
_ov_device_info = None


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
    """Load ViT-B/16 INT8 IR model and labels via OpenVINO."""
    global _compiled_model, _labels, _ov_device_info

    if _compiled_model is None:
        core = Core()

        # Read the IR model
        model = core.read_model(model=MODEL_XML, weights=MODEL_BIN)

        # Reshape to accept batch size (ONNX export uses dynamic batch)
        model.reshape([BATCH_SIZE, 3, 224, 224])

        # Configure pre-processing via PrePostProcessor so OpenVINO handles
        # layout/type conversion internally for optimal throughput.
        ppp = PrePostProcessor(model)
        ppp.input().tensor() \
            .set_element_type(Type.f32) \
            .set_layout(Layout("NCHW"))
        ppp.input().model().set_layout(Layout("NCHW"))
        model = ppp.build()

        # Some OpenVINO builds reject certain CPU plugin properties.
        # Try a tuned config first, then fall back to broadly supported keys.
        config_attempts = [
            {
                "PERFORMANCE_HINT": "THROUGHPUT",
                "NUM_STREAMS": str(max(NUM_INSTANCES, 1)),
                "INFERENCE_PRECISION_HINT": "i8",
                "ENABLE_CPU_PINNING": "YES",
            },
            {
                "PERFORMANCE_HINT": "THROUGHPUT",
                "NUM_STREAMS": str(max(NUM_INSTANCES, 1)),
                "INFERENCE_PRECISION_HINT": "i8",
            },
            {
                "PERFORMANCE_HINT": "THROUGHPUT",
                "NUM_STREAMS": str(max(NUM_INSTANCES, 1)),
            },
            {
                "PERFORMANCE_HINT": "THROUGHPUT",
            },
            {},
        ]

        last_error = None
        for cfg in config_attempts:
            try:
                _compiled_model = core.compile_model(model, "CPU", cfg)
                logger.info("Compiled OpenVINO model with config: %s", cfg)
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                logger.warning("OpenVINO compile failed with config %s: %s", cfg, exc)

        if _compiled_model is None and last_error is not None:
            raise last_error

        # Store device info for reporting
        try:
            _ov_device_info = core.get_property("CPU", "FULL_DEVICE_NAME")
        except Exception:
            _ov_device_info = "CPU"

    if _labels is None:
        with open(LABELS_PATH) as f:
            _labels = [line.strip() for line in f.readlines()]

    return _compiled_model, _labels


def _softmax(x):
    """Compute softmax probabilities."""
    e_x = np.exp(x - np.max(x, axis=-1, keepdims=True))
    return e_x / e_x.sum(axis=-1, keepdims=True)


def _preprocess_frame(frame_bgr: np.ndarray) -> np.ndarray:
    """Preprocess one frame to NCHW float32 expected by ViT."""
    resized = cv2.resize(frame_bgr, (224, 224)).astype(np.float32)
    # Keep channel order consistent with the converted IR pipeline.
    return resized.transpose(2, 0, 1)


def _transcode_video(local_input: str, local_output: str) -> None:
    """Transcode source video to H.264 MP4 with deterministic settings."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        local_input,
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        TRANSCODE_PRESET,
        "-crf",
        str(TRANSCODE_CRF),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        local_output,
    ]
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg transcode failed: {proc.stderr[-1200:]}")


def _extract_sampled_frames(video_path: str, frame_stride: int, max_frames: int):
    """Decode sampled frames from a video for inference benchmarking."""
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise ValueError(f"Could not open video: {video_path}")

    frames = []
    idx = 0
    while len(frames) < max_frames:
        ok, frame = cap.read()
        if not ok:
            break
        if idx % frame_stride == 0:
            frames.append(_preprocess_frame(frame))
        idx += 1
    cap.release()

    if not frames:
        raise ValueError("No frames extracted from video for inference")
    return frames


def _build_batches(frames: List[np.ndarray], batch_size: int) -> List[np.ndarray]:
    """Pack preprocessed frames into fixed-size NCHW batches."""
    blobs: List[np.ndarray] = []
    for i in range(0, len(frames), batch_size):
        chunk = frames[i:i + batch_size]
        if len(chunk) < batch_size:
            chunk.extend([chunk[-1]] * (batch_size - len(chunk)))
        blobs.append(np.stack(chunk, axis=0))
    return blobs


def _infer_worker(
    compiled_model,
    labels,
    assigned_batches: List[np.ndarray],
    iterations: int,
) -> Tuple[List[float], List[dict]]:
    """Run repeated batched inference for a worker thread."""
    infer_request = compiled_model.create_infer_request()
    iter_times: List[float] = []
    first_top5 = None

    for batch_blob in assigned_batches:
        for _ in range(iterations):
            t0 = time.perf_counter()
            infer_request.infer({0: batch_blob})
            iter_times.append(round((time.perf_counter() - t0) * 1000, 3))

            if first_top5 is None:
                output = infer_request.get_output_tensor(0).data
                probs = _softmax(output[0])
                top5_idx = probs.argsort()[-5:][::-1]
                first_top5 = [
                    {"class": labels[j], "confidence": round(float(probs[j]), 6)}
                    for j in top5_idx
                ]

    return iter_times, (first_top5 or [])


def _run_multi_instance_inference(
    compiled_model,
    labels,
    frame_batches: List[np.ndarray],
    iterations: int,
    num_instances: int,
) -> Tuple[List[float], List[dict]]:
    """Distribute frame batches across worker threads for throughput."""
    workers = max(1, min(num_instances, len(frame_batches)))
    partitions: List[List[np.ndarray]] = [[] for _ in range(workers)]
    for i, blob in enumerate(frame_batches):
        partitions[i % workers].append(blob)

    all_times: List[float] = []
    first_predictions: List[dict] = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_infer_worker, compiled_model, labels, part, iterations)
            for part in partitions
            if part
        ]
        for fut in as_completed(futures):
            times, preds = fut.result()
            all_times.extend(times)
            if not first_predictions and preds:
                first_predictions = preds

    return all_times, first_predictions


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------

def handler(event, context):
    """Lambda handler triggered by S3 ``ObjectCreated`` events."""
    global _is_cold_start
    logger.info("Received event: %s", json.dumps(event))
    logger.info(
        "Execution mode: %s | Cold start: %s | Iterations: %d | "
        "Batch size: %d | Instances: %d | Frame stride: %d | Max frames: %d",
        EXECUTION_MODE, _is_cold_start, INFERENCE_ITERATIONS,
        BATCH_SIZE, NUM_INSTANCES, FRAME_STRIDE, MAX_FRAMES,
    )

    results = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        size = record["s3"]["object"].get("size", 0)
        logger.info("Processing s3://%s/%s (%d bytes)", bucket, key, size)
        result = _process_video(bucket, key)
        results.append(result)

    cold = _is_cold_start
    _is_cold_start = False

    return {
        "statusCode": 200,
        "body": json.dumps({
            "message": "ViT-B/16 video transcoding + frame inference complete",
            "execution_mode": EXECUTION_MODE,
            "cold_start": cold,
            "results": results,
        }),
    }


# ---------------------------------------------------------------------------
# Video transcoding + frame inference pipeline
# ---------------------------------------------------------------------------

def _process_video(bucket: str, key: str) -> dict:
    """Download video, transcode, run sampled-frame ViT inference, upload outputs."""
    ext = os.path.splitext(key)[1].lower()
    basename = os.path.basename(key)

    if ext not in SUPPORTED_VIDEO_EXTENSIONS:
        logger.info("Unsupported format '%s', skipping", ext)
        return {
            "key": key,
            "status": "skipped",
            "reason": "unsupported_video_format",
        }

    with tempfile.TemporaryDirectory(dir="/tmp") as tmpdir:
        local_input = os.path.join(tmpdir, f"input_{basename}")
        local_transcoded = os.path.join(tmpdir, f"transcoded_{os.path.splitext(basename)[0]}.mp4")

        # 1) Download input video
        t0 = time.perf_counter()
        s3.download_file(bucket, key, local_input)
        download_ms = (time.perf_counter() - t0) * 1000

        # 2) Load model (cached for warm invocations)
        t0 = time.perf_counter()
        compiled_model, labels = _load_model()
        model_load_ms = (time.perf_counter() - t0) * 1000

        # 3) Transcode video to standard H.264 output
        t0 = time.perf_counter()
        _transcode_video(local_input, local_transcoded)
        transcode_ms = (time.perf_counter() - t0) * 1000

        # 4) Sample frames from transcoded video and build fixed-size batches.
        t0 = time.perf_counter()
        sampled_frames = _extract_sampled_frames(local_transcoded, FRAME_STRIDE, MAX_FRAMES)
        frame_batches = _build_batches(sampled_frames, BATCH_SIZE)
        preprocess_ms = (time.perf_counter() - t0) * 1000

        # 5) Multi-instance batched INT8 ViT inference over sampled frames.
        t_inf_start = time.perf_counter()
        all_iteration_times, final_predictions = _run_multi_instance_inference(
            compiled_model,
            labels,
            frame_batches,
            INFERENCE_ITERATIONS,
            NUM_INSTANCES,
        )

        total_inference_ms = (time.perf_counter() - t_inf_start) * 1000
        avg_inference_ms = (
            sum(all_iteration_times) / len(all_iteration_times)
            if all_iteration_times else 0
        )
        total_iterations = len(all_iteration_times)

        # 6) Build result payload
        transcoded_key = (
            f"results/{EXECUTION_MODE}/transcoded/"
            f"{os.path.splitext(os.path.basename(key))[0]}.mp4"
        )

        result = {
            "source_file": key,
            "execution_mode": EXECUTION_MODE,
            "cold_start": _is_cold_start,
            "inference_iterations": INFERENCE_ITERATIONS,
            "batch_size": BATCH_SIZE,
            "num_instances": NUM_INSTANCES,
            "frame_stride": FRAME_STRIDE,
            "max_frames": MAX_FRAMES,
            "sampled_frames": len(sampled_frames),
            "sampled_batches": len(frame_batches),
            "total_batched_iterations": total_iterations,
            "transcoded_video_key": transcoded_key,
            "top5_predictions": final_predictions,
            "timing_ms": {
                "download": round(download_ms, 3),
                "model_load": round(model_load_ms, 3),
                "preprocess": round(preprocess_ms, 3),
                "transcode": round(transcode_ms, 3),
                "inference_total": round(total_inference_ms, 3),
                "inference_avg_per_iteration": round(avg_inference_ms, 3),
                "inference_iterations": all_iteration_times,
            },
            "lambda_memory_mb": int(
                os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "0")
            ),
            "lambda_function_name": os.environ.get(
                "AWS_LAMBDA_FUNCTION_NAME", ""
            ),
            "cpu_model": _get_cpu_model(),
            "model_name": MODEL_NAME,
            "openvino_device": _ov_device_info,
            "precision": "INT8",
            "runtime_profile": {
                "container": "ww45-dlboost-compatible",
                "python": "3.10.14",
            },
        }

        # 7) Upload transcoded MP4 and results JSON
        s3.upload_file(
            local_transcoded,
            OUTPUT_BUCKET,
            transcoded_key,
            ExtraArgs={"ContentType": "video/mp4"},
        )

        stripped_key = key.split("/", 1)[-1] if "/" in key else key
        result_filename = (
            f"{os.path.splitext(os.path.basename(stripped_key))[0]}_result.json"
        )
        result_key = f"results/{EXECUTION_MODE}/{result_filename}"

        pre_upload_total_ms = (
            download_ms + model_load_ms + preprocess_ms + transcode_ms + total_inference_ms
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
            "Transcode+infer complete | mode=%s | top-1=%s (%.2f%%) | "
            "transcode=%.1fms | inference_wall=%.1fms | avg_iter=%.1fms | "
            "frames=%d | batch=%d | instances=%d | total=%.1fms",
            EXECUTION_MODE,
            final_predictions[0]["class"],
            final_predictions[0]["confidence"] * 100,
            transcode_ms,
            total_inference_ms,
            avg_inference_ms,
            len(sampled_frames),
            BATCH_SIZE,
            NUM_INSTANCES,
            total_ms,
        )

        return {
            "key": key,
            "status": "transcoded",
            "top_prediction": final_predictions[0]["class"],
            "confidence": final_predictions[0]["confidence"],
            "transcoded_video_key": transcoded_key,
            "inference_avg_ms": round(avg_inference_ms, 3),
            "total_ms": round(total_ms, 3),
            "result_key": result_key,
        }
