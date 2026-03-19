"""
Video Super Resolution Lambda — Intel Xeon 7i vs Standard Lambda vs AMD.

Triggered by S3 ObjectCreated events.  Downloads each video file, runs RAISR
2x super resolution via FFmpeg with the Intel VSR Library plugin, and uploads
the upscaled video plus a JSON result with granular timing metrics to the
output bucket.

Intel Xeon 7i advantage
-----------------------
Lambda Managed Instances backed by Intel Xeon 7i benefit from Intel AVX-512
and AVX-512FP16 instructions.  The RAISR algorithm is a native C++
implementation optimised for Intel AVX-512, achieving real-time or faster
2x upscaling on Intel Xeon Scalable processors.  On managed instances with
dedicated Intel hardware, RAISR processes video frames significantly faster
than on standard serverless Lambda (shared, heterogeneous infrastructure)
or AMD instances (which lack AVX-512FP16 support).

Key features
------------
- **RAISR FFmpeg plugin**: Native C++ 2x/1.5x upscaling via trained filters
- **AVX-512 optimised**: Leverages Intel AVX-512 / AVX-512FP16 on Xeon 7i
- **Configurable quality**: Thread count, passes, filter folder, codec, CRF
- **Full pipeline**: decode → RAISR upscale → re-encode (x264/x265)
"""

import json
import logging
import os
import subprocess
import tempfile
import time
import urllib.parse

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3 = boto3.client("s3")

INPUT_BUCKET = os.environ.get("INPUT_BUCKET", "")
OUTPUT_BUCKET = os.environ.get("OUTPUT_BUCKET", "")
EXECUTION_MODE = os.environ.get("EXECUTION_MODE", "unknown")
RAISR_THREAD_COUNT = int(os.environ.get("RAISR_THREAD_COUNT", "20"))
RAISR_PASSES = int(os.environ.get("RAISR_PASSES", "2"))
RAISR_FILTER_FOLDER = os.environ.get("RAISR_FILTER_FOLDER", "filters_2x/filters_highres")
VIDEO_CODEC = os.environ.get("VIDEO_CODEC", "libx264")
CRF_QUALITY = int(os.environ.get("CRF_QUALITY", "17"))

FFMPEG_BIN = "/usr/local/bin/ffmpeg"
FFMPEG_BIN_AVX512 = "/usr/local/bin/ffmpeg-avx512"
FFPROBE_BIN = "/usr/local/bin/ffprobe"
FFPROBE_BIN_AVX512 = "/usr/local/bin/ffprobe-avx512"
RAISR_BASE_DIR = "/opt/raisrfolder"

# Use AVX-512 optimised binaries on Intel Managed Instances (c7i Sapphire Rapids).
# Standard serverless Lambda uses the portable AVX2 build.
if EXECUTION_MODE == "managed" and os.path.exists(FFMPEG_BIN_AVX512):
    FFMPEG_BIN = FFMPEG_BIN_AVX512
    FFPROBE_BIN = FFPROBE_BIN_AVX512

# FFmpeg/ffprobe binaries are patched with patchelf to use their own dynamic
# linker (/opt/ffmpeg-libs/ld-linux-x86-64.so.2) and rpath (/opt/ffmpeg-libs/).
# We also pass LD_LIBRARY_PATH for transitive dlopen deps (e.g. libnuma).
FFMPEG_ENV = {**os.environ, "LD_LIBRARY_PATH": "/opt/ffmpeg-libs"}

SUPPORTED_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".webm", ".mpg", ".mpeg"}

# Module-level cache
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
# Video metadata helpers
# ---------------------------------------------------------------------------

def _get_video_metadata(filepath):
    """Probe a video file and return metadata dict using ffprobe."""
    try:
        cmd = [
            FFPROBE_BIN,
            "-v", "quiet",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            filepath,
        ]
        output = subprocess.check_output(cmd, text=True, timeout=60, env=FFMPEG_ENV)
        probe = json.loads(output)

        video_stream = None
        for stream in probe.get("streams", []):
            if stream.get("codec_type") == "video":
                video_stream = stream
                break

        if not video_stream:
            return {"error": "no video stream found"}

        fmt = probe.get("format", {})
        width = int(video_stream.get("width", 0))
        height = int(video_stream.get("height", 0))

        # Parse frame rate (e.g. "30/1" or "29.97")
        fps_str = video_stream.get("r_frame_rate", "0/1")
        if "/" in fps_str:
            num, den = fps_str.split("/")
            fps = float(num) / float(den) if float(den) > 0 else 0
        else:
            fps = float(fps_str)

        return {
            "width": width,
            "height": height,
            "resolution": f"{width}x{height}",
            "fps": round(fps, 2),
            "duration_sec": round(float(fmt.get("duration", 0)), 3),
            "codec": video_stream.get("codec_name", "unknown"),
            "format": fmt.get("format_name", "unknown"),
            "size_bytes": int(fmt.get("size", 0)),
        }
    except Exception as exc:
        logger.warning("ffprobe failed: %s", exc)
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# RAISR processing
# ---------------------------------------------------------------------------

def _build_ffmpeg_cmd(input_path, output_path):
    """Build the FFmpeg command for RAISR upscaling."""
    filter_path = os.path.join(RAISR_BASE_DIR, RAISR_FILTER_FOLDER)

    vf_parts = [
        f"raisr=threadcount={RAISR_THREAD_COUNT}"
        f":passes={RAISR_PASSES}"
        f":filterfolder={filter_path}"
    ]
    vf_string = ",".join(vf_parts)

    cmd = [
        FFMPEG_BIN,
        "-y",                          # Overwrite output
        "-i", input_path,              # Input file
        "-vf", vf_string,              # RAISR video filter
        "-pix_fmt", "yuv420p",         # Output pixel format
        "-c:v", VIDEO_CODEC,           # Output video codec
        "-crf", str(CRF_QUALITY),      # Quality factor
        "-an",                         # Drop audio (not needed for benchmarking)
        output_path,
    ]
    return cmd


def _run_ffmpeg(input_path, output_path):
    """Execute FFmpeg with RAISR and return (duration_sec, stdout, stderr)."""
    cmd = _build_ffmpeg_cmd(input_path, output_path)
    logger.info("Running FFmpeg: %s", " ".join(cmd))

    t0 = time.perf_counter()
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=840,  # Leave margin below Lambda's 900s timeout
        env=FFMPEG_ENV,
    )
    duration = time.perf_counter() - t0

    if result.returncode != 0:
        logger.error("FFmpeg failed (rc=%d): %s", result.returncode, result.stderr[-2000:])
        raise RuntimeError(f"FFmpeg failed with return code {result.returncode}")

    return duration, result.stdout, result.stderr


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------

def handler(event, context):
    """Lambda handler triggered by S3 ``ObjectCreated`` events."""
    global _is_cold_start
    logger.info("Received event: %s", json.dumps(event))
    logger.info(
        "Execution mode: %s | Cold start: %s | Threads: %d | Passes: %d | "
        "Filter: %s | Codec: %s | CRF: %d",
        EXECUTION_MODE, _is_cold_start, RAISR_THREAD_COUNT, RAISR_PASSES,
        RAISR_FILTER_FOLDER, VIDEO_CODEC, CRF_QUALITY,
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
            "message": "RAISR video super resolution complete",
            "execution_mode": EXECUTION_MODE,
            "cold_start": cold,
            "results": results,
        }),
    }


# ---------------------------------------------------------------------------
# Video processing pipeline
# ---------------------------------------------------------------------------

def _process_video(bucket: str, key: str) -> dict:
    """Download a video from S3, upscale with RAISR, and upload results."""
    ext = os.path.splitext(key)[1].lower()
    basename = os.path.basename(key)

    if ext not in SUPPORTED_EXTENSIONS:
        logger.info("Unsupported format '%s', skipping", ext)
        return {"key": key, "status": "skipped", "reason": "unsupported_format"}

    # Check file size — Lambda /tmp is limited to 10GB
    # We need space for input + output, so limit input to ~4GB
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
        file_size = head.get("ContentLength", 0)
        if file_size > 4 * 1024 * 1024 * 1024:  # 4GB
            logger.warning("File too large (%d bytes), skipping", file_size)
            return {"key": key, "status": "skipped", "reason": "file_too_large"}
    except Exception:
        file_size = 0

    with tempfile.TemporaryDirectory(dir="/tmp") as tmpdir:
        local_input = os.path.join(tmpdir, f"input_{basename}")
        output_name = f"upscaled_{os.path.splitext(basename)[0]}.mp4"
        local_output = os.path.join(tmpdir, output_name)

        # 1. Download -------------------------------------------------------
        t0 = time.perf_counter()
        s3.download_file(bucket, key, local_input)
        download_ms = (time.perf_counter() - t0) * 1000

        # 2. Probe input video metadata -------------------------------------
        t0 = time.perf_counter()
        input_meta = _get_video_metadata(local_input)
        probe_ms = (time.perf_counter() - t0) * 1000

        # 3. Run RAISR upscaling --------------------------------------------
        t0 = time.perf_counter()
        try:
            processing_sec, _, ffmpeg_stderr = _run_ffmpeg(local_input, local_output)
        except RuntimeError as exc:
            processing_sec = time.perf_counter() - t0
            logger.error("RAISR processing failed: %s", exc)
            # Upload an error result so the benchmark can detect the failure
            error_result = {
                "source_file": key,
                "execution_mode": EXECUTION_MODE,
                "cold_start": _is_cold_start,
                "status": "error",
                "error": str(exc),
                "input_video": input_meta,
                "timing_ms": {
                    "download": round(download_ms, 3),
                    "probe_input": round(probe_ms, 3),
                    "processing": round(processing_sec * 1000, 3),
                },
                "lambda_memory_mb": int(os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "0")),
                "lambda_function_name": os.environ.get("AWS_LAMBDA_FUNCTION_NAME", ""),
                "cpu_model": _get_cpu_model(),
            }
            stripped_key = key.split("/", 1)[-1] if "/" in key else key
            result_filename = f"{os.path.splitext(os.path.basename(stripped_key))[0]}_result.json"
            result_key = f"results/{EXECUTION_MODE}/{result_filename}"
            local_result = os.path.join(tmpdir, result_filename)
            with open(local_result, "w", encoding="utf-8") as f:
                json.dump(error_result, f, indent=2)
            s3.upload_file(local_result, OUTPUT_BUCKET, result_key, ExtraArgs={"ContentType": "application/json"})
            logger.info("Uploaded error result to %s", result_key)
            return error_result
        processing_ms = processing_sec * 1000

        # 4. Probe output video metadata ------------------------------------
        t0 = time.perf_counter()
        output_meta = _get_video_metadata(local_output)
        output_probe_ms = (time.perf_counter() - t0) * 1000
        output_file_size = os.path.getsize(local_output) if os.path.exists(local_output) else 0

        # 5. Upload upscaled video ------------------------------------------
        stripped_key = key.split("/", 1)[-1] if "/" in key else key
        upscaled_key = f"upscaled/{EXECUTION_MODE}/{os.path.splitext(os.path.basename(stripped_key))[0]}_upscaled.mp4"

        t0 = time.perf_counter()
        s3.upload_file(
            local_output,
            OUTPUT_BUCKET,
            upscaled_key,
            ExtraArgs={"ContentType": "video/mp4"},
        )
        upload_video_ms = (time.perf_counter() - t0) * 1000

        # 6. Build result payload -------------------------------------------
        total_ms = download_ms + probe_ms + processing_ms + output_probe_ms + upload_video_ms

        # Calculate processing speed metrics
        input_duration = input_meta.get("duration_sec", 0)
        speed_ratio = input_duration / processing_sec if processing_sec > 0 else 0
        input_fps = input_meta.get("fps", 0)
        frames_estimated = input_duration * input_fps if input_duration and input_fps else 0
        fps_throughput = frames_estimated / processing_sec if processing_sec > 0 else 0

        result = {
            "source_file": key,
            "execution_mode": EXECUTION_MODE,
            "cold_start": _is_cold_start,
            "input_video": input_meta,
            "output_video": output_meta,
            "output_file_size_bytes": output_file_size,
            "upscaled_s3_key": upscaled_key,
            "raisr_config": {
                "thread_count": RAISR_THREAD_COUNT,
                "passes": RAISR_PASSES,
                "filter_folder": RAISR_FILTER_FOLDER,
                "video_codec": VIDEO_CODEC,
                "crf_quality": CRF_QUALITY,
            },
            "performance": {
                "speed_ratio": round(speed_ratio, 3),
                "fps_throughput": round(fps_throughput, 2),
                "frames_estimated": int(frames_estimated),
            },
            "timing_ms": {
                "download": round(download_ms, 3),
                "probe_input": round(probe_ms, 3),
                "processing": round(processing_ms, 3),
                "probe_output": round(output_probe_ms, 3),
                "upload_video": round(upload_video_ms, 3),
                "total": round(total_ms, 3),
            },
            "lambda_memory_mb": int(
                os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "0")
            ),
            "lambda_function_name": os.environ.get(
                "AWS_LAMBDA_FUNCTION_NAME", ""
            ),
            "cpu_model": _get_cpu_model(),
        }

        # 7. Upload results JSON --------------------------------------------
        result_filename = (
            f"{os.path.splitext(os.path.basename(stripped_key))[0]}_result.json"
        )
        result_key = f"results/{EXECUTION_MODE}/{result_filename}"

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
        upload_result_ms = (time.perf_counter() - t0) * 1000

        # Re-upload with accurate upload timing
        result["timing_ms"]["upload_result"] = round(upload_result_ms, 3)
        result["timing_ms"]["total"] = round(total_ms + upload_result_ms, 3)

        with open(local_result, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
        s3.upload_file(
            local_result,
            OUTPUT_BUCKET,
            result_key,
            ExtraArgs={"ContentType": "application/json"},
        )

        logger.info(
            "Processed %s → %s | processing=%.1fms speed=%.2fx total=%.1fms",
            key, upscaled_key, processing_ms, speed_ratio, total_ms,
        )
        return result
