"""
Image processing Lambda function for Intel 7i (Xeon 5 / Sapphire Rapids) showcase.

Triggered by S3 ObjectCreated events on the input bucket.  Downloads each new
image, processes it (resize to thumbnail, watermark, format conversion), and
uploads the results to the output bucket.

Intel 7i advantage
------------------
Lambda Managed Instances backed by Intel 7i (Sapphire Rapids / Xeon 5) benefit
from AVX-512 and AMX instructions, delivering higher throughput for image
processing workloads that rely on vectorised operations in Pillow/libjpeg.
"""

import json
import logging
import os
import tempfile
import time
import urllib.parse

import boto3
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3 = boto3.client("s3")

INPUT_BUCKET = os.environ.get("INPUT_BUCKET", "")
OUTPUT_BUCKET = os.environ.get("OUTPUT_BUCKET", "")

# Processing configuration (override via env vars)
THUMBNAIL_SIZE = int(os.environ.get("THUMBNAIL_SIZE", "256"))
WATERMARK_TEXT = os.environ.get("WATERMARK_TEXT", "Intel 7i Lambda")
OUTPUT_FORMAT = os.environ.get("OUTPUT_FORMAT", "JPEG")

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".webp"}


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------
def handler(event, context):
    """Lambda handler triggered by S3 ``ObjectCreated`` events."""
    logger.info("Received event: %s", json.dumps(event))

    results = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        size = record["s3"]["object"].get("size", 0)

        logger.info("Processing s3://%s/%s (%d bytes)", bucket, key, size)
        result = _process_image(bucket, key)
        results.append(result)

    return {
        "statusCode": 200,
        "body": json.dumps({"message": "Image processing complete", "results": results}),
    }


# ---------------------------------------------------------------------------
# Image processing pipeline
# ---------------------------------------------------------------------------
def _process_image(bucket: str, key: str) -> dict:
    """Download an image from S3, process it, and upload results."""
    ext = os.path.splitext(key)[1].lower()
    basename = os.path.basename(key)
    name_no_ext = os.path.splitext(basename)[0]

    if ext not in SUPPORTED_EXTENSIONS:
        logger.info("Unsupported format '%s', copying as-is", ext)
        s3.copy_object(
            Bucket=OUTPUT_BUCKET,
            Key=key,
            CopySource={"Bucket": bucket, "Key": key},
        )
        return {"key": key, "status": "copied", "reason": "unsupported_format"}

    with tempfile.TemporaryDirectory(dir="/tmp") as tmpdir:
        local_input = os.path.join(tmpdir, f"input_{basename}")

        # 1. Download -------------------------------------------------------
        t0 = time.time()
        s3.download_file(bucket, key, local_input)
        dl_time = time.time() - t0
        logger.info("Downloaded in %.2fs", dl_time)

        # 2. Open image ------------------------------------------------------
        img = Image.open(local_input)
        original_size = img.size
        original_mode = img.mode
        logger.info(
            "Image: %s, size=%s, mode=%s", basename, original_size, original_mode
        )

        outputs = {}

        # 3a. Thumbnail -------------------------------------------------------
        t0 = time.time()
        thumb = img.copy()
        thumb.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.LANCZOS)
        thumb_path = os.path.join(tmpdir, f"{name_no_ext}_thumb.{OUTPUT_FORMAT.lower()}")
        thumb_rgb = thumb.convert("RGB") if thumb.mode == "RGBA" else thumb
        thumb_rgb.save(thumb_path, format=OUTPUT_FORMAT, quality=85)
        thumb_time = time.time() - t0
        logger.info("Thumbnail created in %.3fs: %s", thumb_time, thumb.size)

        thumb_key = _output_key(key, f"{name_no_ext}_thumb.{OUTPUT_FORMAT.lower()}")
        s3.upload_file(thumb_path, OUTPUT_BUCKET, thumb_key)
        outputs["thumbnail"] = {
            "key": thumb_key,
            "size": thumb.size,
            "processing_time_s": round(thumb_time, 3),
        }

        # 3b. Watermarked full image ------------------------------------------
        t0 = time.time()
        watermarked = _add_watermark(img, WATERMARK_TEXT)
        wm_path = os.path.join(tmpdir, f"{name_no_ext}_watermarked.{OUTPUT_FORMAT.lower()}")
        wm_rgb = watermarked.convert("RGB") if watermarked.mode == "RGBA" else watermarked
        wm_rgb.save(wm_path, format=OUTPUT_FORMAT, quality=90)
        wm_time = time.time() - t0
        logger.info("Watermark applied in %.3fs", wm_time)

        wm_key = _output_key(key, f"{name_no_ext}_watermarked.{OUTPUT_FORMAT.lower()}")
        s3.upload_file(wm_path, OUTPUT_BUCKET, wm_key)
        outputs["watermarked"] = {
            "key": wm_key,
            "processing_time_s": round(wm_time, 3),
        }

        # 3c. Format conversion -----------------------------------------------
        t0 = time.time()
        converted_ext = OUTPUT_FORMAT.lower()
        conv_path = os.path.join(tmpdir, f"{name_no_ext}_converted.{converted_ext}")
        conv_img = img.convert("RGB") if img.mode == "RGBA" else img
        conv_img.save(conv_path, format=OUTPUT_FORMAT, quality=90)
        conv_time = time.time() - t0
        logger.info("Format conversion in %.3fs", conv_time)

        conv_key = _output_key(key, f"{name_no_ext}_converted.{converted_ext}")
        s3.upload_file(conv_path, OUTPUT_BUCKET, conv_key)
        outputs["converted"] = {
            "key": conv_key,
            "format": OUTPUT_FORMAT,
            "processing_time_s": round(conv_time, 3),
        }

        return {
            "key": key,
            "status": "processed",
            "original_size": list(original_size),
            "original_mode": original_mode,
            "download_time_s": round(dl_time, 3),
            "outputs": outputs,
        }


# ---------------------------------------------------------------------------
# Watermark helper
# ---------------------------------------------------------------------------
def _add_watermark(img: Image.Image, text: str) -> Image.Image:
    """Add a semi-transparent text watermark to the lower-right corner."""
    watermarked = img.copy()
    if watermarked.mode != "RGBA":
        watermarked = watermarked.convert("RGBA")

    overlay = Image.new("RGBA", watermarked.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Use default font scaled to ~3% of image height
    font_size = max(16, watermarked.height // 30)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", font_size)
    except (OSError, IOError):
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    margin = 20
    x = watermarked.width - text_w - margin
    y = watermarked.height - text_h - margin

    # Semi-transparent white text with dark shadow
    draw.text((x + 2, y + 2), text, fill=(0, 0, 0, 128), font=font)
    draw.text((x, y), text, fill=(255, 255, 255, 180), font=font)

    watermarked = Image.alpha_composite(watermarked, overlay)
    return watermarked


# ---------------------------------------------------------------------------
# Key helper
# ---------------------------------------------------------------------------
def _output_key(original_key: str, new_filename: str) -> str:
    """Preserve the original S3 prefix but replace the filename."""
    parts = original_key.rsplit("/", 1)
    return f"{parts[0]}/{new_filename}" if len(parts) > 1 else new_filename
