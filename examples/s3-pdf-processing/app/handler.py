"""
PDF document processing Lambda function for Intel 7i (Xeon 5 / Sapphire Rapids).

Triggered by S3 ObjectCreated events on the input bucket.  Downloads each new
PDF, extracts text from all pages, generates a summary report, and uploads the
extracted text to the output bucket.

Intel 7i advantage
------------------
Lambda Managed Instances backed by Intel 7i (Sapphire Rapids / Xeon 5) benefit
from AVX-512 and AMX instructions, providing faster PDF parsing and text
extraction for document-heavy workloads.
"""

import json
import logging
import os
import tempfile
import time
import urllib.parse

import boto3
import pypdf

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3 = boto3.client("s3")

INPUT_BUCKET = os.environ.get("INPUT_BUCKET", "")
OUTPUT_BUCKET = os.environ.get("OUTPUT_BUCKET", "")

SUPPORTED_EXTENSIONS = {".pdf"}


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
        result = _process_pdf(bucket, key)
        results.append(result)

    return {
        "statusCode": 200,
        "body": json.dumps({"message": "PDF processing complete", "results": results}),
    }


# ---------------------------------------------------------------------------
# PDF processing pipeline
# ---------------------------------------------------------------------------
def _process_pdf(bucket: str, key: str) -> dict:
    """Download a PDF from S3, extract text, and upload results."""
    ext = os.path.splitext(key)[1].lower()
    basename = os.path.basename(key)
    name_no_ext = os.path.splitext(basename)[0]

    if ext not in SUPPORTED_EXTENSIONS:
        logger.info("Not a PDF ('%s'), copying as-is", ext)
        s3.copy_object(
            Bucket=OUTPUT_BUCKET,
            Key=key,
            CopySource={"Bucket": bucket, "Key": key},
        )
        return {"key": key, "status": "copied", "reason": "not_pdf"}

    with tempfile.TemporaryDirectory(dir="/tmp") as tmpdir:
        local_input = os.path.join(tmpdir, f"input_{basename}")

        # 1. Download -------------------------------------------------------
        t0 = time.time()
        s3.download_file(bucket, key, local_input)
        dl_time = time.time() - t0
        logger.info("Downloaded in %.2fs", dl_time)

        # 2. Extract text from all pages ------------------------------------
        t0 = time.time()
        reader = pypdf.PdfReader(local_input)
        num_pages = len(reader.pages)
        logger.info("PDF has %d pages", num_pages)

        extracted_pages = []
        total_chars = 0
        total_words = 0

        for i, page in enumerate(reader.pages):
            page_text = page.extract_text() or ""
            word_count = len(page_text.split())
            char_count = len(page_text)
            total_chars += char_count
            total_words += word_count
            extracted_pages.append({
                "page": i + 1,
                "word_count": word_count,
                "char_count": char_count,
                "text": page_text,
            })

        extract_time = time.time() - t0
        logger.info(
            "Extracted text in %.3fs: %d pages, %d words, %d chars",
            extract_time, num_pages, total_words, total_chars,
        )

        # 3. Build extracted text output ------------------------------------
        separator = "=" * 70
        output_lines = [
            f"DOCUMENT: {basename}",
            f"Pages: {num_pages}  |  Words: {total_words}  |  Characters: {total_chars}",
            separator,
            "",
        ]

        for pg in extracted_pages:
            output_lines.append(f"--- PAGE {pg['page']} ({pg['word_count']} words) ---")
            output_lines.append(pg["text"])
            output_lines.append("")

        output_lines.append(separator)
        output_lines.append("EXTRACTION REPORT")
        output_lines.append(f"  Total pages      : {num_pages}")
        output_lines.append(f"  Total words      : {total_words}")
        output_lines.append(f"  Total characters : {total_chars}")
        output_lines.append(f"  Extraction time  : {extract_time:.3f}s")
        output_lines.append(separator)

        extracted_text = "\n".join(output_lines) + "\n"

        # 4. Write and upload ------------------------------------------------
        out_filename = f"{name_no_ext}_extracted.txt"
        out_key = _output_key(key, out_filename)
        local_output = os.path.join(tmpdir, out_filename)

        with open(local_output, "w", encoding="utf-8") as f:
            f.write(extracted_text)

        t0 = time.time()
        s3.upload_file(
            local_output,
            OUTPUT_BUCKET,
            out_key,
            ExtraArgs={"ContentType": "text/plain"},
        )
        ul_time = time.time() - t0
        logger.info("Uploaded in %.2fs to s3://%s/%s", ul_time, OUTPUT_BUCKET, out_key)

        # 5. Also upload a JSON metadata file --------------------------------
        metadata = {
            "source_file": key,
            "num_pages": num_pages,
            "total_words": total_words,
            "total_chars": total_chars,
            "pages": [
                {"page": pg["page"], "word_count": pg["word_count"], "char_count": pg["char_count"]}
                for pg in extracted_pages
            ],
            "extraction_time_s": round(extract_time, 3),
        }
        meta_filename = f"{name_no_ext}_metadata.json"
        meta_key = _output_key(key, meta_filename)
        local_meta = os.path.join(tmpdir, meta_filename)

        with open(local_meta, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2)

        s3.upload_file(
            local_meta,
            OUTPUT_BUCKET,
            meta_key,
            ExtraArgs={"ContentType": "application/json"},
        )
        logger.info("Metadata uploaded to s3://%s/%s", OUTPUT_BUCKET, meta_key)

        return {
            "key": key,
            "status": "processed",
            "num_pages": num_pages,
            "total_words": total_words,
            "total_chars": total_chars,
            "output_text_key": out_key,
            "output_metadata_key": meta_key,
            "download_time_s": round(dl_time, 3),
            "extraction_time_s": round(extract_time, 3),
            "upload_time_s": round(ul_time, 3),
        }


# ---------------------------------------------------------------------------
# Key helper
# ---------------------------------------------------------------------------
def _output_key(original_key: str, new_filename: str) -> str:
    """Preserve the original S3 prefix but replace the filename."""
    parts = original_key.rsplit("/", 1)
    return f"{parts[0]}/{new_filename}" if len(parts) > 1 else new_filename
