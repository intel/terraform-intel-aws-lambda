"""
File processing Lambda function for Intel 7i (Xeon 5 / Sapphire Rapids) showcase.

Triggered by S3 ObjectCreated events on the input bucket.  Downloads each new
.txt file, processes it (word count, line count, character frequency analysis,
uppercase conversion), and uploads the result to the output bucket.

Intel 7i advantage
------------------
Lambda Managed Instances backed by Intel 7i (Sapphire Rapids / Xeon 5) benefit
from AVX-512 and AMX instructions, delivering higher throughput and lower
per-invocation cost for compute-heavy workloads.
"""

import json
import logging
import os
import platform
import subprocess
import tempfile
import time
import urllib.parse
from collections import Counter

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3 = boto3.client("s3")

INPUT_BUCKET = os.environ.get("INPUT_BUCKET", "")
OUTPUT_BUCKET = os.environ.get("OUTPUT_BUCKET", "")

_cpu_model = None
_lscpu_details = None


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


def _get_lscpu_details():
    """Return full lscpu output as a dict, cached after first call.

    Falls back to /proc/cpuinfo if lscpu is not available.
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
    except Exception:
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
    info["Vendor ID"] = first.get("vendor_id", "?")
    info["CPU family"] = first.get("cpu family", "?")
    info["Model"] = first.get("model", "?")
    info["Stepping"] = first.get("stepping", "?")
    info["CPU MHz"] = first.get("cpu MHz", "?")
    info["BogoMIPS"] = first.get("bogomips", "?")

    physical_ids = set()
    core_ids_per_socket = {}
    for p in processors:
        phys = p.get("physical id", "0")
        physical_ids.add(phys)
        core_id = p.get("core id", p.get("processor", "0"))
        core_ids_per_socket.setdefault(phys, set()).add(core_id)

    num_sockets = len(physical_ids) if physical_ids else 1
    cores_per_socket = max(len(c) for c in core_ids_per_socket.values()) if core_ids_per_socket else cpu_count
    threads_per_core = cpu_count // (num_sockets * cores_per_socket) if (num_sockets * cores_per_socket) > 0 else 1

    info["Socket(s)"] = str(num_sockets)
    info["Core(s) per socket"] = str(cores_per_socket)
    info["Thread(s) per core"] = str(threads_per_core)

    cache_size = first.get("cache size", "")
    if cache_size:
        info["L3 cache"] = cache_size

    flags = first.get("flags", "")
    if flags:
        info["Flags"] = _summarize_flags(flags)

    return info


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------
def handler(event, context):
    """Lambda handler triggered by S3 ``ObjectCreated`` events.

    For each uploaded .txt file the function:
      1. Downloads the file from the input bucket.
      2. Analyses the text (word count, line count, character frequency).
      3. Converts the content to uppercase.
      4. Writes a processed output file (uppercase text + appended stats)
         to the output bucket.
    """
    logger.info("Received event: %s", json.dumps(event))

    results = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        size = record["s3"]["object"].get("size", 0)

        logger.info("Processing s3://%s/%s (%d bytes)", bucket, key, size)
        result = _process_s3_object(bucket, key)
        results.append(result)

    return {
        "statusCode": 200,
        "body": json.dumps({"message": "Processing complete", "results": results}),
    }


# ---------------------------------------------------------------------------
# Per-object processing
# ---------------------------------------------------------------------------
def _process_s3_object(bucket: str, key: str) -> dict:
    """Download, process, and re-upload a single S3 object."""
    ext = os.path.splitext(key)[1].lower()
    basename = os.path.basename(key)

    with tempfile.TemporaryDirectory(dir="/tmp") as tmpdir:
        local_input = os.path.join(tmpdir, f"input_{basename}")

        # 1. Download -------------------------------------------------------
        t0 = time.time()
        s3.download_file(bucket, key, local_input)
        dl_time = time.time() - t0
        logger.info("Downloaded in %.2fs: %s", dl_time, local_input)

        # Non-.txt files are copied as-is
        if ext != ".txt":
            logger.info("Not a .txt file ('%s'), copying as-is", ext)
            s3.upload_file(local_input, OUTPUT_BUCKET, key)
            return {"key": key, "file_type": "passthrough", "status": "copied"}

        # 2. Read & analyse -------------------------------------------------
        with open(local_input, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()

        stats = _analyse_text(content)
        logger.info("Text stats: %s", json.dumps(stats))

        # 3. Transform — uppercase + append stats --------------------------
        t0 = time.time()
        processed = _transform_text(content, stats)
        proc_time = time.time() - t0
        logger.info("Processed in %.4fs: %s", proc_time, basename)

        # 4. Write processed output locally ---------------------------------
        out_name = f"processed_{basename}"
        parts = key.rsplit("/", 1)
        out_key = f"{parts[0]}/{out_name}" if len(parts) > 1 else out_name
        local_output = os.path.join(tmpdir, out_name)

        with open(local_output, "w", encoding="utf-8") as f:
            f.write(processed)

        # 5. Upload ---------------------------------------------------------
        t0 = time.time()
        s3.upload_file(
            local_output,
            OUTPUT_BUCKET,
            out_key,
            ExtraArgs={"ContentType": "text/plain"},
        )
        ul_time = time.time() - t0
        logger.info("Uploaded in %.2fs to s3://%s/%s", ul_time, OUTPUT_BUCKET, out_key)

        input_size = os.path.getsize(local_input)
        output_size = os.path.getsize(local_output)

        return {
            "key": key,
            "output_key": out_key,
            "file_type": "txt",
            "status": "processed",
            "input_size_bytes": input_size,
            "output_size_bytes": output_size,
            "stats": stats,
            "download_time_s": round(dl_time, 3),
            "processing_time_s": round(proc_time, 3),
            "upload_time_s": round(ul_time, 3),
            "cpu_model": _get_cpu_model(),
            "lscpu": _get_lscpu_details(),
        }


# ---------------------------------------------------------------------------
# Text analysis
# ---------------------------------------------------------------------------
def _analyse_text(content: str) -> dict:
    """Return basic statistics about the text content."""
    lines = content.splitlines()
    words = content.split()
    char_freq = Counter(content.lower())
    # Top-10 most common characters (excluding whitespace)
    top_chars = [
        {"char": ch, "count": cnt}
        for ch, cnt in char_freq.most_common()
        if not ch.isspace()
    ][:10]

    return {
        "line_count": len(lines),
        "word_count": len(words),
        "char_count": len(content),
        "unique_words": len(set(w.lower() for w in words)),
        "top_characters": top_chars,
    }


# ---------------------------------------------------------------------------
# Text transformation
# ---------------------------------------------------------------------------
def _transform_text(content: str, stats: dict) -> str:
    """Convert text to uppercase and append a stats summary footer."""
    separator = "\n" + "=" * 60 + "\n"
    footer_lines = [
        "PROCESSING REPORT",
        f"  Lines        : {stats['line_count']}",
        f"  Words        : {stats['word_count']}",
        f"  Characters   : {stats['char_count']}",
        f"  Unique words : {stats['unique_words']}",
        "  Top characters:",
    ]
    for entry in stats.get("top_characters", []):
        footer_lines.append(f"    '{entry['char']}' : {entry['count']}")
    footer_lines.append("=" * 60)

    return content.upper() + separator + "\n".join(footer_lines) + "\n"
