#!/usr/bin/env python3
"""
Benchmark: ResNet-50 v1.5 INT8 — Dual Comparison.

Uploads test images to the managed/, amd/, and standard/ prefixes in the S3
input bucket, waits for each Lambda to produce results, then generates two
comparisons:
  1. Intel Managed Instance vs Standard Serverless (cost & performance)
  2. Intel Managed Instance vs AMD Managed Instance (competitive head-to-head)

Uses ResNet-50 v1.5 with INT8 precision, batched inference, and
multi-instance execution via OpenVINO Runtime.

Usage:
    python benchmark.py \
        --input-bucket  <bucket-name> \
        --output-bucket <bucket-name> \
        [--iterations 5] [--warmup] [--timeout 600]
"""

import argparse
import glob
import html
import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

s3 = boto3.client("s3")

# ---------------------------------------------------------------------------
# Cost estimation defaults (USD)
# ---------------------------------------------------------------------------
# Standard serverless Lambda: per-GB-second + per-request
DEFAULT_SERVERLESS_GB_SECOND_RATE = 0.0000166667   # us-east-1 x86
DEFAULT_SERVERLESS_REQUEST_RATE   = 0.20 / 1_000_000  # $0.20 per 1M
# Managed instance Lambda (aws_lambda_capacity_provider):
#   1) EC2 instance cost — standard on-demand pricing for the backing instance
#   2) 15% management fee — AWS charges 15% of the EC2 cost
#   3) Request charge — $0.20 per 1M requests (no per-duration GB-second fee)
DEFAULT_MANAGED_HOURLY_RATE = 0.178  # EC2 c7i.xlarge on-demand us-east-1
DEFAULT_AMD_MANAGED_HOURLY_RATE = 0.1530  # EC2 c7a.xlarge on-demand us-east-1
MANAGED_INSTANCE_MGMT_FEE_PCT = 0.15  # 15% management fee on EC2 cost
DEFAULT_MANAGED_REQUEST_RATE = 0.20 / 1_000_000  # $0.20 per 1M requests


def fetch_live_pricing(region="us-east-1", instance_type="c7i.xlarge",
                       amd_instance_type="c7a.xlarge"):
    """Query the AWS Pricing API for current Lambda and EC2 rates.

    Returns a dict with keys matching estimate_costs() parameters, including
    both Intel and AMD managed instance hourly rates.
    """

    # The Pricing API uses long-form region names (e.g. "US East (N. Virginia)")
    region_map = {
        "us-east-1": "US East (N. Virginia)",
        "us-east-2": "US East (Ohio)",
        "us-west-1": "US West (N. California)",
        "us-west-2": "US West (Oregon)",
        "eu-west-1": "EU (Ireland)",
        "eu-west-2": "EU (London)",
        "eu-central-1": "EU (Frankfurt)",
        "ap-south-1": "Asia Pacific (Mumbai)",
        "ap-southeast-1": "Asia Pacific (Singapore)",
        "ap-southeast-2": "Asia Pacific (Sydney)",
        "ap-northeast-1": "Asia Pacific (Tokyo)",
    }
    location = region_map.get(region)
    if not location:
        print(f"  [live-pricing] Region '{region}' not in lookup table; using defaults.")
        return None

    pricing = boto3.client("pricing", region_name="us-east-1")
    rates = {}

    # --- Lambda GB-second rate ---
    try:
        resp = pricing.get_products(
            ServiceCode="AWSLambda",
            Filters=[
                {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                {"Type": "TERM_MATCH", "Field": "group", "Value": "AWS-Lambda-Duration"},
            ],
            MaxResults=10,
        )
        for item in resp.get("PriceList", []):
            product = json.loads(item) if isinstance(item, str) else item
            terms = product.get("terms", {}).get("OnDemand", {})
            for term in terms.values():
                for dim in term.get("priceDimensions", {}).values():
                    desc = dim.get("description", "")
                    if "GB-Second" in desc or "GB-second" in desc:
                        price = float(dim["pricePerUnit"]["USD"])
                        if price > 0:
                            rates["serverless_gb_sec_rate"] = price
                            break
    except Exception as exc:
        print(f"  [live-pricing] Lambda duration lookup failed: {exc}")

    # --- Lambda request rate ---
    try:
        resp = pricing.get_products(
            ServiceCode="AWSLambda",
            Filters=[
                {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                {"Type": "TERM_MATCH", "Field": "group", "Value": "AWS-Lambda-Requests"},
            ],
            MaxResults=10,
        )
        for item in resp.get("PriceList", []):
            product = json.loads(item) if isinstance(item, str) else item
            terms = product.get("terms", {}).get("OnDemand", {})
            for term in terms.values():
                for dim in term.get("priceDimensions", {}).values():
                    price = float(dim["pricePerUnit"]["USD"])
                    if price > 0:
                        rates["serverless_req_rate"] = price
                        break
    except Exception as exc:
        print(f"  [live-pricing] Lambda request lookup failed: {exc}")

    # --- EC2 on-demand hourly rates (Intel + AMD managed instance backing) ---
    for label, itype, rate_key in [
        ("Intel", instance_type, "managed_hourly_rate"),
        ("AMD", amd_instance_type, "amd_hourly_rate"),
    ]:
        try:
            resp = pricing.get_products(
                ServiceCode="AmazonEC2",
                Filters=[
                    {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                    {"Type": "TERM_MATCH", "Field": "instanceType", "Value": itype},
                    {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
                    {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
                    {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
                    {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
                ],
                MaxResults=10,
            )
            for item in resp.get("PriceList", []):
                product = json.loads(item) if isinstance(item, str) else item
                terms = product.get("terms", {}).get("OnDemand", {})
                for term in terms.values():
                    for dim in term.get("priceDimensions", {}).values():
                        price = float(dim["pricePerUnit"]["USD"])
                        if price > 0:
                            rates[rate_key] = price
                            break
        except Exception as exc:
            print(f"  [live-pricing] EC2 {itype} ({label}) lookup failed: {exc}")

    if not rates:
        print("  [live-pricing] No rates retrieved; falling back to defaults.")
        return None

    # Fill in any missing rates with defaults
    rates.setdefault("serverless_gb_sec_rate", DEFAULT_SERVERLESS_GB_SECOND_RATE)
    rates.setdefault("serverless_req_rate", DEFAULT_SERVERLESS_REQUEST_RATE)
    rates.setdefault("managed_hourly_rate", DEFAULT_MANAGED_HOURLY_RATE)
    rates.setdefault("amd_hourly_rate", DEFAULT_AMD_MANAGED_HOURLY_RATE)

    return rates


def estimate_costs(managed_results, standard_results,
                   serverless_gb_sec_rate=DEFAULT_SERVERLESS_GB_SECOND_RATE,
                   serverless_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                   managed_hourly_rate=DEFAULT_MANAGED_HOURLY_RATE,
                   managed_request_rate=DEFAULT_MANAGED_REQUEST_RATE,
                   mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT):
    """Return a dict with cost estimates for both execution modes.

    Serverless cost  = sum(duration_sec * memory_gb) * gb_sec_rate + n * req_rate
    Managed cost     = EC2 instance cost + 15% management fee + request charge
      instance_cost  = sum(duration_sec) * (hourly_rate / 3600)
      mgmt_fee       = instance_cost * 0.15
      requests       = n * request_rate
    (No per-duration GB-second charge for managed instances.)
    """
    def _lambda_cost(results):
        total_gb_sec = 0.0
        for r in results:
            dur_sec = r["timing_ms"].get("total", 0) / 1000.0
            mem_gb = r.get("lambda_memory_mb", 4096) / 1024.0
            total_gb_sec += dur_sec * mem_gb
        return total_gb_sec

    # Serverless
    s_gb_sec = _lambda_cost(standard_results)
    s_compute = s_gb_sec * serverless_gb_sec_rate
    s_requests = len(standard_results) * serverless_req_rate
    s_total = s_compute + s_requests

    # Managed — EC2 instance (amortised) + 15% management fee + request charge
    m_total_sec = sum(r["timing_ms"].get("total", 0) / 1000.0 for r in managed_results)
    m_instance_cost = m_total_sec * (managed_hourly_rate / 3600.0)
    m_mgmt_fee = m_instance_cost * mgmt_fee_pct
    m_requests = len(managed_results) * managed_request_rate
    m_total = m_instance_cost + m_mgmt_fee + m_requests

    per_image_s = s_total / max(len(standard_results), 1)
    per_image_m = m_total / max(len(managed_results), 1)

    # 24-hour projection: if each image takes avg_total ms on average,
    # how many images can be processed in 24h and at what cost?
    avg_m_sec = (sum(r["timing_ms"].get("total", 0) for r in managed_results)
                 / max(len(managed_results), 1)) / 1000.0
    avg_s_sec = (sum(r["timing_ms"].get("total", 0) for r in standard_results)
                 / max(len(standard_results), 1)) / 1000.0
    secs_24h = 86400
    imgs_24h_m = int(secs_24h / avg_m_sec) if avg_m_sec > 0 else 0
    imgs_24h_s = int(secs_24h / avg_s_sec) if avg_s_sec > 0 else 0
    cost_24h_m = imgs_24h_m * per_image_m
    cost_24h_s = imgs_24h_s * per_image_s

    return {
        "serverless_compute_cost": s_compute,
        "serverless_request_cost": s_requests,
        "serverless_total": s_total,
        "serverless_gb_seconds": s_gb_sec,
        "managed_total": m_total,
        "managed_instance_cost": m_instance_cost,
        "managed_mgmt_fee": m_mgmt_fee,
        "managed_request_cost": m_requests,
        "managed_compute_seconds": m_total_sec,
        "per_image_serverless": per_image_s,
        "per_image_managed": per_image_m,
        "savings_pct": round((1 - m_total / s_total) * 100, 1) if s_total > 0 else 0,
        "imgs_24h_managed": imgs_24h_m,
        "imgs_24h_serverless": imgs_24h_s,
        "cost_24h_managed": cost_24h_m,
        "cost_24h_serverless": cost_24h_s,
        "savings_24h_pct": round((1 - cost_24h_m / cost_24h_s) * 100, 1) if cost_24h_s > 0 else 0,
    }


def estimate_competitive_costs(intel_results, amd_results,
                               intel_hourly=DEFAULT_MANAGED_HOURLY_RATE,
                               amd_hourly=DEFAULT_AMD_MANAGED_HOURLY_RATE,
                               req_rate=DEFAULT_MANAGED_REQUEST_RATE,
                               mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT):
    """Return cost comparison dict for Intel managed vs AMD managed."""
    def _managed_cost(results, hourly_rate):
        total_sec = sum(r["timing_ms"].get("total", 0) / 1000.0 for r in results)
        inst_cost = total_sec * (hourly_rate / 3600.0)
        mgmt_fee = inst_cost * mgmt_fee_pct
        requests = len(results) * req_rate
        total = inst_cost + mgmt_fee + requests
        return {
            "total": total,
            "instance_cost": inst_cost,
            "mgmt_fee": mgmt_fee,
            "request_cost": requests,
            "compute_seconds": total_sec,
            "per_image": total / max(len(results), 1),
        }

    ic = _managed_cost(intel_results, intel_hourly)
    ac = _managed_cost(amd_results, amd_hourly)

    avg_i_sec = (sum(r["timing_ms"].get("total", 0) for r in intel_results)
                 / max(len(intel_results), 1)) / 1000.0
    avg_a_sec = (sum(r["timing_ms"].get("total", 0) for r in amd_results)
                 / max(len(amd_results), 1)) / 1000.0
    secs_24h = 86400
    imgs_24h_i = int(secs_24h / avg_i_sec) if avg_i_sec > 0 else 0
    imgs_24h_a = int(secs_24h / avg_a_sec) if avg_a_sec > 0 else 0

    return {
        "intel_total": ic["total"],
        "intel_instance_cost": ic["instance_cost"],
        "intel_mgmt_fee": ic["mgmt_fee"],
        "intel_request_cost": ic["request_cost"],
        "intel_compute_seconds": ic["compute_seconds"],
        "intel_per_image": ic["per_image"],
        "intel_hourly": intel_hourly,
        "amd_total": ac["total"],
        "amd_instance_cost": ac["instance_cost"],
        "amd_mgmt_fee": ac["mgmt_fee"],
        "amd_request_cost": ac["request_cost"],
        "amd_compute_seconds": ac["compute_seconds"],
        "amd_per_image": ac["per_image"],
        "amd_hourly": amd_hourly,
        "intel_savings_pct": round((1 - ic["total"] / ac["total"]) * 100, 1) if ac["total"] > 0 else 0,
        "intel_imgs_24h": imgs_24h_i,
        "amd_imgs_24h": imgs_24h_a,
        "intel_cost_24h": imgs_24h_i * ic["per_image"],
        "amd_cost_24h": imgs_24h_a * ac["per_image"],
        "intel_savings_24h_pct": round((1 - (imgs_24h_i * ic["per_image"]) / max(imgs_24h_a * ac["per_image"], 1e-12)) * 100, 1),
    }


def compute_breakeven(managed_results, standard_results,
                      managed_hourly_rate=DEFAULT_MANAGED_HOURLY_RATE,
                      serverless_gb_sec_rate=DEFAULT_SERVERLESS_GB_SECOND_RATE,
                      serverless_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                      managed_req_rate=DEFAULT_MANAGED_REQUEST_RATE,
                      mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT):
    """Compute break-even throughput where managed becomes cheaper than serverless.

    Managed: fixed hourly (EC2 * 1.15) + per-request.
    Serverless: per-GB-second duration + per-request.
    Break-even N = hourly_fixed / (serverless_per_image - managed_per_request).
    """
    avg_s_sec = (sum(r["timing_ms"].get("total", 0) for r in standard_results)
                 / max(len(standard_results), 1)) / 1000.0
    mem_gb = (standard_results[0].get("lambda_memory_mb", 4096) / 1024.0
              if standard_results else 4.0)

    managed_fixed_hourly = managed_hourly_rate * (1 + mgmt_fee_pct)
    serverless_per_image = avg_s_sec * mem_gb * serverless_gb_sec_rate + serverless_req_rate
    denominator = serverless_per_image - managed_req_rate
    breakeven = int(managed_fixed_hourly / denominator) if denominator > 0 else 0

    # Cost curve data points
    max_n = max(breakeven * 3, 5000)
    step = max(max_n // 50, 100)
    points = []
    for n in range(0, max_n + step, step):
        m_cost = managed_fixed_hourly + n * managed_req_rate
        s_cost = n * serverless_per_image
        points.append({"n": n, "managed": round(m_cost, 6), "serverless": round(s_cost, 6)})

    return {
        "breakeven_images_per_hour": breakeven,
        "managed_fixed_hourly": round(managed_fixed_hourly, 6),
        "serverless_per_image": serverless_per_image,
        "curve_points": points,
    }


def fetch_instance_comparison(managed_results, standard_results, region="us-east-1",
                              serverless_gb_sec_rate=DEFAULT_SERVERLESS_GB_SECOND_RATE,
                              serverless_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                              managed_req_rate=DEFAULT_MANAGED_REQUEST_RATE,
                              mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT):
    """Query pricing for c7i instance sizes and project per-image costs.

    Uses measured managed-instance timing as performance baseline.
    Actual performance on larger instances may differ.
    """
    instance_specs = [
        ("c7i.xlarge", 4, 8),
        ("c7i.2xlarge", 8, 16),
        ("c7i.4xlarge", 16, 32),
    ]
    avg_m_sec = (sum(r["timing_ms"].get("total", 0) for r in managed_results)
                 / max(len(managed_results), 1)) / 1000.0
    avg_s_sec = (sum(r["timing_ms"].get("total", 0) for r in standard_results)
                 / max(len(standard_results), 1)) / 1000.0
    mem_gb = (managed_results[0].get("lambda_memory_mb", 4096) / 1024.0
              if managed_results else 4.0)
    s_per_image = avg_s_sec * mem_gb * serverless_gb_sec_rate + serverless_req_rate

    region_map = {
        "us-east-1": "US East (N. Virginia)",
        "us-east-2": "US East (Ohio)",
        "us-west-1": "US West (N. California)",
        "us-west-2": "US West (Oregon)",
        "eu-west-1": "EU (Ireland)",
        "eu-west-2": "EU (London)",
        "eu-central-1": "EU (Frankfurt)",
        "ap-south-1": "Asia Pacific (Mumbai)",
        "ap-southeast-1": "Asia Pacific (Singapore)",
        "ap-southeast-2": "Asia Pacific (Sydney)",
        "ap-northeast-1": "Asia Pacific (Tokyo)",
    }
    location = region_map.get(region)
    if not location:
        return None

    pricing_client = boto3.client("pricing", region_name="us-east-1")
    results = []

    for itype, vcpus, mem in instance_specs:
        try:
            resp = pricing_client.get_products(
                ServiceCode="AmazonEC2",
                Filters=[
                    {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                    {"Type": "TERM_MATCH", "Field": "instanceType", "Value": itype},
                    {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
                    {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
                    {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
                    {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
                ],
                MaxResults=10,
            )
            hourly = None
            for item in resp.get("PriceList", []):
                product = json.loads(item) if isinstance(item, str) else item
                terms = product.get("terms", {}).get("OnDemand", {})
                for term in terms.values():
                    for dim in term.get("priceDimensions", {}).values():
                        price = float(dim["pricePerUnit"]["USD"])
                        if price > 0:
                            hourly = price
                            break
                    if hourly:
                        break
                if hourly:
                    break

            if hourly:
                inst_cost = avg_m_sec * (hourly / 3600.0)
                mgmt = inst_cost * mgmt_fee_pct
                per_image = inst_cost + mgmt + managed_req_rate
                hourly_with_fee = hourly * (1 + mgmt_fee_pct)
                denom = s_per_image - managed_req_rate
                be = int(hourly_with_fee / denom) if denom > 0 else 0
                results.append({
                    "instance_type": itype, "vcpus": vcpus, "memory_gb": mem,
                    "hourly_rate": hourly,
                    "hourly_with_fee": round(hourly_with_fee, 4),
                    "per_image_cost": per_image,
                    "breakeven_images_per_hour": be,
                })
        except Exception as exc:
            print(f"  [instance-comparison] {itype} lookup failed: {exc}")

    return results if results else None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def upload_image(bucket, prefix, image_path, run_id):
    """Upload test image to S3 under the given prefix with a unique key."""
    ext = os.path.splitext(image_path)[1]
    key = f"{prefix}test_{run_id}{ext}"
    s3.upload_file(image_path, bucket, key)
    return key


def wait_for_result(bucket, result_key, timeout=600):
    """Poll for result JSON in the output bucket with retry on transient errors."""
    deadline = time.time() + timeout
    consecutive_errors = 0
    while time.time() < deadline:
        try:
            response = s3.get_object(Bucket=bucket, Key=result_key)
            return json.loads(response["Body"].read().decode("utf-8"))
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "NoSuchKey":
                consecutive_errors = 0
                time.sleep(2)
            else:
                consecutive_errors += 1
                if consecutive_errors > 10:
                    raise
                time.sleep(5)
        except Exception:
            # Transient network/proxy errors — retry
            consecutive_errors += 1
            if consecutive_errors > 10:
                raise
            time.sleep(5)
    raise TimeoutError(f"Timeout waiting for s3://{bucket}/{result_key}")


# ---------------------------------------------------------------------------
# Benchmark
# ---------------------------------------------------------------------------

def collect_image_paths(args):
    """Return a list of image file paths from --image-path or --image-dir."""
    if args.image_path:
        return [args.image_path]
    patterns = ("*.jpg", "*.jpeg", "*.png", "*.bmp", "*.webp")
    paths = []
    for pat in patterns:
        paths.extend(glob.glob(os.path.join(args.image_dir, pat)))
    paths.sort()
    if not paths:
        print(f"Error: No images found in {args.image_dir}")
        sys.exit(1)
    return paths


def upload_batch(bucket, prefix, image_paths, run_id, max_workers=16):
    """Upload multiple images concurrently. Returns list of (image_basename, s3_key)."""
    uploaded = []
    failed = []

    def _upload(img_path):
        basename = os.path.splitext(os.path.basename(img_path))[0]
        ext = os.path.splitext(img_path)[1]
        key = f"{prefix}{basename}_{run_id}{ext}"
        s3.upload_file(img_path, bucket, key)
        return (basename, key)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_upload, p): p for p in image_paths}
        for fut in as_completed(futures):
            try:
                uploaded.append(fut.result())
            except Exception as exc:
                failed.append((futures[fut], str(exc)))
    if failed:
        print(f"  Warning: {len(failed)} uploads failed")
    return uploaded


def wait_for_results_batch(bucket, result_keys, timeout=600, max_workers=16):
    """Poll for multiple result JSONs concurrently. Returns list of results."""
    results = []
    timed_out = []

    def _wait(key):
        return wait_for_result(bucket, key, timeout=timeout)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_key = {pool.submit(_wait, k): k for k in result_keys}
        for fut in as_completed(future_to_key):
            key = future_to_key[fut]
            try:
                results.append(fut.result())
            except TimeoutError:
                timed_out.append(key)
            except Exception as exc:
                print(f"  Error fetching {key}: {exc}")
                timed_out.append(key)
    return results, timed_out


def run_benchmark(args):
    """Execute benchmark iterations and print comparison."""
    image_paths = collect_image_paths(args)
    batch_size = len(image_paths)
    is_batch = batch_size > 1

    if is_batch:
        print(f"Batch mode: {batch_size} images per iteration")
    print()

    # Optional warmup (absorb cold-start / EC2 provisioning latency)
    if args.warmup:
        print("Running warmup invocations (results excluded from benchmark)...")
        warmup_id = str(uuid.uuid4())[:8]
        warmup_image = image_paths[0]  # single image for warmup
        for prefix, label in [("managed/", "Managed "), ("amd/", "AMD     "), ("standard/", "Standard")]:
            mode = prefix.rstrip("/")
            upload_image(args.input_bucket, prefix, warmup_image, f"warmup_{warmup_id}")
            result_key = f"results/{mode}/test_warmup_{warmup_id}_result.json"
            try:
                wait_for_result(args.output_bucket, result_key, timeout=180)
                print(f"  {label.strip()} warmup complete")
            except TimeoutError:
                print(f"  {label.strip()} warmup timed out (may still be provisioning)")
        print()

    managed_results = []
    standard_results = []
    amd_results = []
    managed_wall_times = []
    standard_wall_times = []
    amd_wall_times = []

    for i in range(args.iterations):
        run_id = str(uuid.uuid4())[:8]
        print(f"Iteration {i + 1}/{args.iterations} (run_id={run_id}, images={batch_size})...")

        # Upload to all three prefixes (concurrently for batch)
        if is_batch:
            t0 = time.time()
            managed_uploads = upload_batch(args.input_bucket, "managed/", image_paths, run_id)
            amd_uploads = upload_batch(args.input_bucket, "amd/", image_paths, run_id)
            standard_uploads = upload_batch(args.input_bucket, "standard/", image_paths, run_id)
            upload_time = time.time() - t0
            print(f"  Uploaded {batch_size * 3} images in {upload_time:.1f}s")

            # Build expected result keys
            managed_keys = [
                f"results/managed/{basename}_{run_id}_result.json"
                for basename, _ in managed_uploads
            ]
            amd_keys = [
                f"results/amd/{basename}_{run_id}_result.json"
                for basename, _ in amd_uploads
            ]
            standard_keys = [
                f"results/standard/{basename}_{run_id}_result.json"
                for basename, _ in standard_uploads
            ]

            # Collect results concurrently, track wall-clock time per function
            for label, keys, store, wall_store in [
                ("Managed ", managed_keys, managed_results, managed_wall_times),
                ("AMD     ", amd_keys, amd_results, amd_wall_times),
                ("Standard", standard_keys, standard_results, standard_wall_times),
            ]:
                t_start = time.time()
                results, timed_out = wait_for_results_batch(
                    args.output_bucket, keys, timeout=args.timeout
                )
                wall_s = time.time() - t_start
                wall_store.append(wall_s)
                store.extend(results)
                if results:
                    avgs = [r["timing_ms"].get("inference_avg_per_iteration", 0) for r in results]
                    totals = [r["timing_ms"].get("total", 0) for r in results]
                    print(
                        f"  {label}: {len(results)}/{batch_size} ok  "
                        f"inference_avg={sum(avgs)/len(avgs):.1f}ms  "
                        f"total_avg={sum(totals)/len(totals):.1f}ms  "
                        f"wall={wall_s:.1f}s"
                    )
                if timed_out:
                    print(f"  {label}: {len(timed_out)} TIMEOUTS")
        else:
            # Single-image mode (original behaviour)
            upload_image(args.input_bucket, "managed/", image_paths[0], run_id)
            upload_image(args.input_bucket, "amd/", image_paths[0], run_id)
            upload_image(args.input_bucket, "standard/", image_paths[0], run_id)

            managed_key = f"results/managed/test_{run_id}_result.json"
            amd_key = f"results/amd/test_{run_id}_result.json"
            standard_key = f"results/standard/test_{run_id}_result.json"

            for label, key, store, wall_store in [
                ("Managed ", managed_key, managed_results, managed_wall_times),
                ("AMD     ", amd_key, amd_results, amd_wall_times),
                ("Standard", standard_key, standard_results, standard_wall_times),
            ]:
                try:
                    t_start = time.time()
                    result = wait_for_result(args.output_bucket, key, timeout=args.timeout)
                    wall_s = time.time() - t_start
                    wall_store.append(wall_s)
                    store.append(result)
                    avg = result["timing_ms"].get("inference_avg_per_iteration", 0)
                    total = result["timing_ms"].get("total", 0)
                    print(f"  {label}: inference_avg={avg:.1f}ms  total={total:.1f}ms  wall={wall_s:.1f}s")
                except TimeoutError:
                    print(f"  {label}: TIMEOUT")

    # Cost estimation
    gb_sec_rate = args.serverless_gb_second_rate
    req_rate = DEFAULT_SERVERLESS_REQUEST_RATE
    hourly_rate = args.managed_hourly_rate
    amd_hourly_rate = args.amd_hourly_rate
    pricing_source = "hardcoded defaults"

    if not args.no_live_pricing:
        region = s3.meta.region_name or "us-east-1"
        print(f"\nFetching live pricing from AWS Pricing API (region: {region}) ...")
        live = fetch_live_pricing(region=region, instance_type=args.instance_type,
                                  amd_instance_type=args.amd_instance_type)
        if live:
            gb_sec_rate = live["serverless_gb_sec_rate"]
            req_rate = live["serverless_req_rate"]
            hourly_rate = live["managed_hourly_rate"]
            amd_hourly_rate = live["amd_hourly_rate"]
            pricing_source = "AWS Pricing API (live)"
            print(f"  Lambda GB-second        : ${gb_sec_rate}")
            print(f"  Lambda request          : ${req_rate}")
            print(f"  EC2 {args.instance_type} hourly : ${hourly_rate}")
            print(f"  EC2 {args.amd_instance_type} hourly: ${amd_hourly_rate}")
            print(f"  Management fee          : {MANAGED_INSTANCE_MGMT_FEE_PCT*100:.0f}% of EC2 cost")
        else:
            print("  Falling back to hardcoded defaults.")

    cost = estimate_costs(
        managed_results, standard_results,
        serverless_gb_sec_rate=gb_sec_rate,
        serverless_req_rate=req_rate,
        managed_hourly_rate=hourly_rate,
    )
    cost["pricing_source"] = pricing_source

    # Break-even analysis
    breakeven = compute_breakeven(
        managed_results, standard_results,
        managed_hourly_rate=hourly_rate,
        serverless_gb_sec_rate=gb_sec_rate,
        serverless_req_rate=req_rate,
    )

    # Instance size comparison
    instance_comparison = None
    if not args.no_live_pricing:
        region = s3.meta.region_name or "us-east-1"
        print("\nFetching instance size comparison pricing...")
        instance_comparison = fetch_instance_comparison(
            managed_results, standard_results, region=region,
            serverless_gb_sec_rate=gb_sec_rate,
            serverless_req_rate=req_rate,
        )

    # Intel vs AMD competitive cost
    competitive_cost = None
    if amd_results:
        competitive_cost = estimate_competitive_costs(
            managed_results, amd_results,
            intel_hourly=hourly_rate,
            amd_hourly=amd_hourly_rate,
        )
        competitive_cost["pricing_source"] = pricing_source

    print_results(
        managed_results, standard_results,
        amd_results=amd_results,
        batch_size=batch_size,
        managed_wall_times=managed_wall_times,
        standard_wall_times=standard_wall_times,
        amd_wall_times=amd_wall_times,
        cost=cost,
        breakeven=breakeven,
        instance_comparison=instance_comparison,
        competitive_cost=competitive_cost,
    )

    generate_html_report(
        managed_results, standard_results,
        amd_results=amd_results,
        batch_size=batch_size,
        iterations=args.iterations,
        managed_wall_times=managed_wall_times,
        standard_wall_times=standard_wall_times,
        amd_wall_times=amd_wall_times,
        report_path=args.report,
        cost=cost,
        breakeven=breakeven,
        instance_comparison=instance_comparison,
        competitive_cost=competitive_cost,
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_results(managed, standard, amd_results=None, batch_size=1,
                  managed_wall_times=None, standard_wall_times=None,
                  amd_wall_times=None, cost=None, breakeven=None,
                  instance_comparison=None, competitive_cost=None):
    """Print formatted comparison tables."""
    if not managed or not standard:
        print("\nInsufficient results for comparison.")
        return

    managed_wall_times = managed_wall_times or []
    standard_wall_times = standard_wall_times or []
    amd_wall_times = amd_wall_times or []
    amd_results = amd_results or []
    cost = cost or {}

    def avg(results, key):
        vals = [r["timing_ms"].get(key, 0) for r in results]
        return sum(vals) / len(vals) if vals else 0

    def total_sum(results, key):
        return sum(r["timing_ms"].get(key, 0) for r in results)

    metrics = [
        ("Inference (avg/iter)", "inference_avg_per_iteration"),
        ("Inference (total)",    "inference_total"),
        ("Preprocessing",       "preprocess"),
        ("Model Load",          "model_load"),
        ("Download",            "download"),
        ("Upload",              "upload"),
        ("Total",               "total"),
    ]

    w = 78
    print(f"\n{'=' * w}")
    print("  COMPARISON 1: Intel Managed Instance vs Standard Serverless")
    print(f"  Results: managed={len(managed)}, standard={len(standard)}")
    if batch_size > 1:
        print(f"  Batch size: {batch_size} images per iteration")
    iters = managed[0].get("inference_iterations", "?")
    bs = managed[0].get("batch_size", "?")
    n_inst = managed[0].get("num_instances", "?")
    print(f"  Inference iterations per invocation: {iters}")
    print(f"  INT8 batch size: {bs} | Instances: {n_inst}")

    model = managed[0].get("model_name", "N/A")
    precision = managed[0].get("precision", "N/A")
    m_cpu = managed[0].get("cpu_model", "N/A")
    s_cpu = standard[0].get("cpu_model", "N/A")
    print(f"  Model: {model} | Precision: {precision}")
    print(f"  CPU (managed):  {m_cpu}")
    print(f"  CPU (standard): {s_cpu}")

    print(f"{'=' * w}")

    # --- Per-image average metrics ---
    print(f"\n  Per-Image Averages (across all invocations):")
    print(f"  {'Metric':<25} {'Managed (ms)':>14} {'Standard (ms)':>14} {'Speedup':>10}")
    print(f"  {'-' * 25} {'-' * 14} {'-' * 14} {'-' * 10}")

    for label, key in metrics:
        m = avg(managed, key)
        s = avg(standard, key)
        speedup = s / m if m > 0 else float("inf")
        print(f"  {label:<25} {m:>14.1f} {s:>14.1f} {speedup:>9.2f}x")

    print(f"  {'-' * 25} {'-' * 14} {'-' * 14} {'-' * 10}")

    # --- Aggregate totals ---
    print(f"\n  Aggregate Processing Totals:")
    print(f"  {'Metric':<35} {'Managed':>14} {'Standard':>14} {'Speedup':>10}")
    print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")

    m_total_ms = total_sum(managed, "total")
    s_total_ms = total_sum(standard, "total")
    speedup = s_total_ms / m_total_ms if m_total_ms > 0 else float("inf")
    print(f"  {'Sum of Lambda processing (ms)':<35} {m_total_ms:>14.0f} {s_total_ms:>14.0f} {speedup:>9.2f}x")

    m_inf_ms = total_sum(managed, "inference_total")
    s_inf_ms = total_sum(standard, "inference_total")
    speedup = s_inf_ms / m_inf_ms if m_inf_ms > 0 else float("inf")
    print(f"  {'Sum of inference time (ms)':<35} {m_inf_ms:>14.0f} {s_inf_ms:>14.0f} {speedup:>9.2f}x")

    print(f"  {'Images processed':<35} {len(managed):>14} {len(standard):>14}")

    if managed_wall_times and standard_wall_times:
        m_wall = sum(managed_wall_times)
        s_wall = sum(standard_wall_times)
        speedup = s_wall / m_wall if m_wall > 0 else float("inf")
        print(f"  {'Wall-clock total (s)':<35} {m_wall:>14.1f} {s_wall:>14.1f} {speedup:>9.2f}x")
        m_avg_wall = m_wall / len(managed_wall_times)
        s_avg_wall = s_wall / len(standard_wall_times)
        speedup = s_avg_wall / m_avg_wall if m_avg_wall > 0 else float("inf")
        print(f"  {'Wall-clock avg per iteration (s)':<35} {m_avg_wall:>14.1f} {s_avg_wall:>14.1f} {speedup:>9.2f}x")

    print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")

    # --- Compute cost comparison ---
    if cost:
        source_label = cost.get("pricing_source", "hardcoded defaults")
        print(f"\n  Estimated Compute Cost (USD)  [rates: {source_label}]")
        print(f"  {'Metric':<35} {'Managed':>14} {'Standard':>14} {'Savings':>10}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        print(f"  {'Total cost':<35} ${cost['managed_total']:>13.6f} ${cost['serverless_total']:>13.6f} {cost['savings_pct']:>8.1f}%")
        print(f"  {'  EC2 instance (amortised)':<35} ${cost['managed_instance_cost']:>13.6f} {'—':>14}")
        print(f"  {'  15% management fee':<35} ${cost['managed_mgmt_fee']:>13.6f} {'—':>14}")
        print(f"  {'  Request charge':<35} ${cost['managed_request_cost']:>13.6f} {'—':>14}")
        print(f"  {'Cost per image':<35} ${cost['per_image_managed']:>13.8f} ${cost['per_image_serverless']:>13.8f}")
        print(f"  {'GB-seconds (serverless)':<35} {'—':>14} {cost['serverless_gb_seconds']:>14.2f}")
        print(f"  {'Compute seconds (managed)':<35} {cost['managed_compute_seconds']:>14.2f} {'—':>14}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        print(f"\n  24-Hour Continuous Processing Projection:")
        print(f"  {'Metric':<35} {'Managed':>14} {'Standard':>14} {'Savings':>10}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        print(f"  {'Images processed in 24h':<35} {cost['imgs_24h_managed']:>14,} {cost['imgs_24h_serverless']:>14,}")
        print(f"  {'Projected 24h cost':<35} ${cost['cost_24h_managed']:>13.4f} ${cost['cost_24h_serverless']:>13.4f} {cost['savings_24h_pct']:>8.1f}%")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        print(f"  Note: Managed cost = EC2 instance (amortised) + 15% management fee + request charge.")
        print(f"  Serverless cost = GB-second duration charge + request charge.")

    # --- Break-even analysis ---
    if breakeven:
        be = breakeven["breakeven_images_per_hour"]
        print(f"\n  Break-Even Analysis:")
        print(f"  {'-' * 75}")
        print(f"  Managed instance fixed hourly cost (EC2 + 15%): ${breakeven['managed_fixed_hourly']:.4f}")
        print(f"  Serverless cost per image:                      ${breakeven['serverless_per_image']:.10f}")
        print(f"  Break-even throughput: {be:,} images/hour")
        print(f"  Below {be:,} img/hr → serverless is cheaper")
        print(f"  Above {be:,} img/hr → managed is cheaper")
        print(f"  {'-' * 75}")

    # --- Instance size comparison ---
    if instance_comparison:
        s_per_image = cost.get("per_image_serverless", 0) if cost else 0
        print(f"\n  Instance Size Cost Comparison (projected):")
        print(f"  {'Instance':<16} {'vCPUs':>6} {'RAM (GB)':>9} {'$/hr':>10} {'$/hr+15%':>10} {'$/image':>14} {'Break-Even':>14}")
        print(f"  {'-' * 16} {'-' * 6} {'-' * 9} {'-' * 10} {'-' * 10} {'-' * 14} {'-' * 14}")
        for ic in instance_comparison:
            print(f"  {ic['instance_type']:<16} {ic['vcpus']:>6} {ic['memory_gb']:>9} ${ic['hourly_rate']:>9.4f} ${ic['hourly_with_fee']:>9.4f} ${ic['per_image_cost']:>13.10f} {ic['breakeven_images_per_hour']:>10,} /hr")
        print(f"  {'Serverless':<16} {'—':>6} {'—':>9} {'—':>10} {'—':>10} ${s_per_image:>13.10f} {'—':>14}")
        print(f"  {'-' * 16} {'-' * 6} {'-' * 9} {'-' * 10} {'-' * 10} {'-' * 14} {'-' * 14}")
        print(f"  Note: Per-image costs assume same processing time as measured on the deployed instance.")
        print(f"  Larger instances may process faster, reducing actual per-image cost.")

    # ===================================================================
    # SECTION 2: Intel Managed vs AMD Managed
    # ===================================================================
    if amd_results:
        m_cpu = managed[0].get("cpu_model", "N/A")
        a_cpu = amd_results[0].get("cpu_model", "N/A")
        print(f"\n{'=' * w}")
        print("  COMPARISON 2: Intel Managed vs AMD Managed (Competitive)")
        print(f"  Results: intel={len(managed)}, amd={len(amd_results)}")
        print(f"  CPU (Intel): {m_cpu}")
        print(f"  CPU (AMD):   {a_cpu}")
        print(f"{'=' * w}")

        print(f"\n  Per-Image Averages:")
        print(f"  {'Metric':<25} {'Intel (ms)':>14} {'AMD (ms)':>14} {'Intel Adv':>10}")
        print(f"  {'-' * 25} {'-' * 14} {'-' * 14} {'-' * 10}")
        for label, key in metrics:
            m = avg(managed, key)
            a = avg(amd_results, key)
            speedup_val = a / m if m > 0 else float("inf")
            print(f"  {label:<25} {m:>14.1f} {a:>14.1f} {speedup_val:>9.2f}x")
        print(f"  {'-' * 25} {'-' * 14} {'-' * 14} {'-' * 10}")

        m_total_ms = total_sum(managed, "total")
        a_total_ms = total_sum(amd_results, "total")
        m_inf_ms = total_sum(managed, "inference_total")
        a_inf_ms = total_sum(amd_results, "inference_total")
        print(f"\n  Aggregate Totals:")
        print(f"  {'Metric':<35} {'Intel':>14} {'AMD':>14} {'Intel Adv':>10}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        speedup_val = a_total_ms / m_total_ms if m_total_ms > 0 else float("inf")
        print(f"  {'Sum of Lambda processing (ms)':<35} {m_total_ms:>14.0f} {a_total_ms:>14.0f} {speedup_val:>9.2f}x")
        speedup_val = a_inf_ms / m_inf_ms if m_inf_ms > 0 else float("inf")
        print(f"  {'Sum of inference time (ms)':<35} {m_inf_ms:>14.0f} {a_inf_ms:>14.0f} {speedup_val:>9.2f}x")
        print(f"  {'Images processed':<35} {len(managed):>14} {len(amd_results):>14}")
        if managed_wall_times and amd_wall_times:
            m_wall = sum(managed_wall_times)
            a_wall = sum(amd_wall_times)
            speedup_val = a_wall / m_wall if m_wall > 0 else float("inf")
            print(f"  {'Wall-clock total (s)':<35} {m_wall:>14.1f} {a_wall:>14.1f} {speedup_val:>9.2f}x")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")

        if competitive_cost:
            cc = competitive_cost
            print(f"\n  Cost Comparison (Intel vs AMD managed)  [rates: {cc.get('pricing_source', '?')}]")
            print(f"  {'Metric':<35} {'Intel':>14} {'AMD':>14} {'Intel Saves':>12}")
            print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 12}")
            print(f"  {'Total cost':<35} ${cc['intel_total']:>13.6f} ${cc['amd_total']:>13.6f} {cc['intel_savings_pct']:>10.1f}%")
            print(f"  {'Cost per image':<35} ${cc['intel_per_image']:>13.8f} ${cc['amd_per_image']:>13.8f}")
            print(f"  {'EC2 hourly rate':<35} ${cc['intel_hourly']:>13.4f} ${cc['amd_hourly']:>13.4f}")
            print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 12}")

    # Top prediction from first managed result
    preds = managed[0].get("top5_predictions")
    if preds:
        top = preds[0]
        print(f"\n  Top prediction: {top['class']} ({top['confidence'] * 100:.1f}%)")

    print(f"{'=' * w}")


# ---------------------------------------------------------------------------
# HTML Report
# ---------------------------------------------------------------------------

def generate_html_report(managed, standard, amd_results=None, batch_size=1,
                         iterations=5, managed_wall_times=None,
                         standard_wall_times=None, amd_wall_times=None,
                         report_path="benchmark_report.html", cost=None,
                         breakeven=None, instance_comparison=None,
                         competitive_cost=None):
    """Generate an HTML report with two comparison sections."""
    if not managed or not standard:
        return

    managed_wall_times = managed_wall_times or []
    standard_wall_times = standard_wall_times or []
    amd_wall_times = amd_wall_times or []
    amd_results = amd_results or []
    cost = cost or {}
    competitive_cost = competitive_cost or {}
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    iters = managed[0].get("inference_iterations", "?")
    model = managed[0].get("model_name", "N/A")
    precision = managed[0].get("precision", "N/A")
    bs = managed[0].get("batch_size", "?")
    n_inst = managed[0].get("num_instances", "?")
    m_cpu = managed[0].get("cpu_model", "N/A")
    s_cpu = standard[0].get("cpu_model", "N/A")
    a_cpu = amd_results[0].get("cpu_model", "N/A") if amd_results else "N/A"

    def _avg(results, key):
        vals = [r["timing_ms"].get(key, 0) for r in results]
        return round(sum(vals) / len(vals), 2) if vals else 0

    def _total(results, key):
        return round(sum(r["timing_ms"].get(key, 0) for r in results), 2)

    # --- Data for charts ---
    bar_metrics = [
        ("Inference (avg/iter)", "inference_avg_per_iteration", "lower"),
        ("Inference (total)", "inference_total", "lower"),
        ("Preprocessing", "preprocess", "lower"),
        ("Model Load", "model_load", "lower"),
        ("Download", "download", "lower"),
        ("Upload", "upload", "lower"),
        ("Total", "total", "lower"),
    ]

    bar_labels = json.dumps([m[0] for m in bar_metrics])
    bar_managed = json.dumps([_avg(managed, m[1]) for m in bar_metrics])
    bar_standard = json.dumps([_avg(standard, m[1]) for m in bar_metrics])
    bar_amd = json.dumps([_avg(amd_results, m[1]) for m in bar_metrics]) if amd_results else "[]"
    bar_direction = json.dumps([m[2] for m in bar_metrics])

    # Speedup data (Intel managed vs standard)
    speedups = []
    speedup_labels = []
    for label, key, _ in bar_metrics:
        m = _avg(managed, key)
        s = _avg(standard, key)
        sp = round(s / m, 2) if m > 0 else 0
        speedups.append(sp)
        speedup_labels.append(label)

    # Competitive speedups (Intel vs AMD)
    comp_speedups = []
    if amd_results:
        for label, key, _ in bar_metrics:
            m = _avg(managed, key)
            a = _avg(amd_results, key)
            comp_speedups.append(round(a / m, 2) if m > 0 else 0)

    # Per-iteration wall-clock times
    wall_iter_labels = json.dumps([f"Iter {i+1}" for i in range(len(managed_wall_times))])
    wall_managed = json.dumps([round(t, 2) for t in managed_wall_times])
    wall_standard = json.dumps([round(t, 2) for t in standard_wall_times])
    wall_amd = json.dumps([round(t, 2) for t in amd_wall_times])

    # Distribution of per-image total times (histogram data)
    m_totals = sorted([r["timing_ms"].get("total", 0) for r in managed])
    s_totals = sorted([r["timing_ms"].get("total", 0) for r in standard])

    # Aggregate stats
    m_total_sum = _total(managed, "total")
    s_total_sum = _total(standard, "total")
    m_inf_sum = _total(managed, "inference_total")
    s_inf_sum = _total(standard, "inference_total")
    m_wall_total = round(sum(managed_wall_times), 1) if managed_wall_times else 0
    s_wall_total = round(sum(standard_wall_times), 1) if standard_wall_times else 0
    a_wall_total = round(sum(amd_wall_times), 1) if amd_wall_times else 0

    # Top predictions summary
    top_preds = {}
    for r in managed:
        preds = r.get("top5_predictions", [])
        if preds:
            cls = preds[0]["class"]
            top_preds[cls] = top_preds.get(cls, 0) + 1
    top_preds_sorted = sorted(top_preds.items(), key=lambda x: -x[1])[:10]

    # Timing breakdown for stacked chart
    breakdown_keys = ["download", "model_load", "preprocess", "inference_total", "upload"]
    breakdown_labels = ["Download", "Model Load", "Preprocessing", "Inference", "Upload"]
    m_breakdown = [_avg(managed, k) for k in breakdown_keys]
    s_breakdown = [_avg(standard, k) for k in breakdown_keys]
    a_breakdown = [_avg(amd_results, k) for k in breakdown_keys] if amd_results else []

    def _safe_speedup(a, b):
        return round(b / a, 2) if a > 0 else 0

    # Pre-compute instance comparison HTML rows (avoids nested f-string issues)
    ic_rows_html = ""
    if instance_comparison:
        for ic in instance_comparison:
            ic_rows_html += (
                f'<tr><td><strong>{ic["instance_type"]}</strong></td>'
                f'<td>{ic["vcpus"]}</td><td>{ic["memory_gb"]}</td>'
                f'<td>${ic["hourly_rate"]:.4f}</td>'
                f'<td>${ic["hourly_with_fee"]:.4f}</td>'
                f'<td>${ic["per_image_cost"]:.10f}</td>'
                f'<td>{ic["breakeven_images_per_hour"]:,}</td></tr>\n      '
            )
        s_per_img = cost.get("per_image_serverless", 0) if cost else 0
        ic_rows_html += (
            f'<tr style="background:var(--bg);"><td><strong>Serverless</strong></td>'
            f'<td>&mdash;</td><td>&mdash;</td><td>&mdash;</td><td>&mdash;</td>'
            f'<td>${s_per_img:.10f}</td><td>&mdash;</td></tr>'
        )

    # Pre-compute competitive cost HTML blocks (avoids nested f-string issues)
    comp_cost_cards_html = ""
    comp_cost_insights_html = ""
    comp_cost_table_html = ""
    comp_cost_24h_html = ""
    if competitive_cost:
        cc = competitive_cost
        comp_cost_cards_html = (
            f'<div class="grid">\n'
            f'  <div class="card">\n'
            f'    <h3>Intel Cost / Image</h3>\n'
            f'    <div class="value" style="color:var(--intel-blue)">${cc["intel_per_image"]:.8f}</div>\n'
            f'    <div class="sub">EC2 c7i + 15% fee + requests</div>\n'
            f'  </div>\n'
            f'  <div class="card">\n'
            f'    <h3>AMD Cost / Image</h3>\n'
            f'    <div class="value" style="color:var(--amd-red)">${cc["amd_per_image"]:.8f}</div>\n'
            f'    <div class="sub">EC2 c7a + 15% fee + requests</div>\n'
            f'  </div>\n'
            f'  <div class="card">\n'
            f'    <h3>Cost Advantage</h3>\n'
            f'    <div class="value speedup">{cc["intel_savings_pct"]}%</div>\n'
            f'    <div class="sub">{"Intel cheaper per image" if cc["intel_savings_pct"] > 0 else "AMD cheaper per image"}</div>\n'
            f'  </div>\n'
            f'</div>\n'
        )
        comp_cost_insights_html = (
            f'<li>Cost per image: Intel <strong>${cc["intel_per_image"]:.8f}</strong> vs AMD '
            f'<strong>${cc["amd_per_image"]:.8f}</strong> &mdash; Intel is '
            f'<strong>{cc["intel_savings_pct"]}%</strong> '
            f'{"cheaper" if cc["intel_savings_pct"] > 0 else "more expensive"}.</li>\n'
            f'    <li>24-hour projection: Intel <strong>{cc["intel_imgs_24h"]:,}</strong> images '
            f'(${cc["intel_cost_24h"]:.4f}) vs AMD <strong>{cc["amd_imgs_24h"]:,}</strong> images '
            f'(${cc["amd_cost_24h"]:.4f}).</li>'
        )
        comp_cost_table_html = (
            f'<div class="chart-card">\n'
            f'  <h2>Intel vs AMD: Compute Cost Comparison (USD)</h2>\n'
            f'  <p style="font-size:0.85rem;color:var(--text-muted);margin-bottom:12px;">Both use EC2 (amortised) + 15% management fee + request charge model.</p>\n'
            f'  <table>\n'
            f'    <thead><tr><th>Metric</th><th>Intel (c7i)</th><th>AMD (c7a)</th></tr></thead>\n'
            f'    <tbody>\n'
            f'      <tr><td>Total compute cost</td><td>${cc["intel_total"]:.6f}</td><td>${cc["amd_total"]:.6f}</td></tr>\n'
            f'      <tr><td>EC2 instance (amortised)</td><td>${cc["intel_instance_cost"]:.6f}</td><td>${cc["amd_instance_cost"]:.6f}</td></tr>\n'
            f'      <tr><td>15% management fee</td><td>${cc["intel_mgmt_fee"]:.6f}</td><td>${cc["amd_mgmt_fee"]:.6f}</td></tr>\n'
            f'      <tr><td>Request charge</td><td>${cc["intel_request_cost"]:.6f}</td><td>${cc["amd_request_cost"]:.6f}</td></tr>\n'
            f'      <tr><td>Cost per image</td><td>${cc["intel_per_image"]:.8f}</td><td>${cc["amd_per_image"]:.8f}</td></tr>\n'
            f'      <tr><td>Compute seconds</td><td>{cc["intel_compute_seconds"]:.2f}</td><td>{cc["amd_compute_seconds"]:.2f}</td></tr>\n'
            f'      <tr style="font-weight:600;"><td>Intel savings vs AMD</td><td colspan="2" class="speedup">{cc["intel_savings_pct"]}%</td></tr>\n'
            f'    </tbody>\n'
            f'  </table>\n'
            f'</div>\n'
        )
        comp_cost_24h_html = (
            f'<div class="chart-card">\n'
            f'  <h2>Intel vs AMD: 24-Hour Continuous Processing Projection</h2>\n'
            f'  <table>\n'
            f'    <thead><tr><th>Metric</th><th>Intel (c7i)</th><th>AMD (c7a)</th></tr></thead>\n'
            f'    <tbody>\n'
            f'      <tr><td>Images in 24 hours</td><td>{cc["intel_imgs_24h"]:,}</td><td>{cc["amd_imgs_24h"]:,}</td></tr>\n'
            f'      <tr><td>Projected 24h cost</td><td>${cc["intel_cost_24h"]:.4f}</td><td>${cc["amd_cost_24h"]:.4f}</td></tr>\n'
            f'      <tr><td>Cost per image</td><td>${cc["intel_per_image"]:.8f}</td><td>${cc["amd_per_image"]:.8f}</td></tr>\n'
            f'      <tr style="font-weight:600;"><td>24h Intel savings vs AMD</td><td colspan="2" class="speedup">{cc["intel_savings_24h_pct"]}%</td></tr>\n'
            f'    </tbody>\n'
            f'  </table>\n'
            f'</div>\n'
        )

    # Pre-compute competitive per-image metric rows
    comp_metric_rows_html = ""
    if amd_results:
        for lbl, key, _ in bar_metrics:
            m_val = _avg(managed, key)
            a_val = _avg(amd_results, key)
            sp = _safe_speedup(m_val, a_val)
            comp_metric_rows_html += (
                f'<tr><td>{lbl}</td><td>{m_val}</td><td>{a_val}</td>'
                f'<td class="speedup">{sp}x</td>'
                f'<td>&#9660; Lower is better</td></tr>\n      '
            )

    # Pre-compute competitive wall-clock chart HTML
    comp_wall_html = ""
    comp_wall_chart_js = ""
    if amd_results and managed_wall_times:
        comp_wall_html = (
            f'<div class="chart-card">\n'
            f'  <h2>Intel vs AMD: Wall-Clock Time Per Iteration</h2>\n'
            f'  <div class="direction">&#9660; Lower is better &mdash; '
            f'real-world time per batch of {batch_size} images</div>\n'
            f'  <div class="chart-wrap"><canvas id="chartCompWall"></canvas></div>\n'
            f'</div>\n'
        )
        comp_wall_chart_js = (
            f'// Competitive Chart 4: Wall-clock per iteration Intel vs AMD\n'
            f'new Chart(document.getElementById("chartCompWall"), {{\n'
            f'  type: "line",\n'
            f'  data: {{\n'
            f'    labels: {wall_iter_labels},\n'
            f'    datasets: [\n'
            f'      {{ label: "Intel (c7i Xeon 7i)", data: {wall_managed}, borderColor: MANAGED_COLOR, backgroundColor: "rgba(0,104,181,0.1)", fill: true, tension: 0.3 }},\n'
            f'      {{ label: "AMD (c7a EPYC)", data: {wall_amd}, borderColor: AMD_COLOR, backgroundColor: "rgba(237,28,36,0.1)", fill: true, tension: 0.3 }},\n'
            f'    ]\n'
            f'  }},\n'
            f'  options: {{\n'
            f'    responsive: true,\n'
            f'    plugins: {{ legend: {{ position: "top" }} }},\n'
            f'    scales: {{ y: {{ beginAtZero: true, title: {{ display: true, text: "Seconds (lower is better)" }} }} }}\n'
            f'  }}\n'
            f'}});\n'
        )

    report_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ResNet-50 v1.5 INT8 Benchmark — Intel vs AMD vs Standard Lambda</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<style>
  :root {{
    --intel-blue: #0068B5;
    --intel-light: #00AEEF;
    --amd-red: #ED1C24;
    --amd-light: #F4737A;
    --standard-gray: #6C757D;
    --standard-light: #ADB5BD;
    --bg: #F8F9FA;
    --card-bg: #FFFFFF;
    --text: #212529;
    --text-muted: #6C757D;
    --green: #28A745;
    --border: #DEE2E6;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.6; }}
  .container {{ max-width: 1200px; margin: 0 auto; padding: 24px; }}
  header {{ background: linear-gradient(135deg, var(--intel-blue), #004A8F); color: white; padding: 32px 0; margin-bottom: 24px; border-radius: 8px; }}
  header .container {{ padding: 0 32px; }}
  header h1 {{ font-size: 1.8rem; margin-bottom: 8px; }}
  header p {{ opacity: 0.85; font-size: 0.95rem; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; margin-bottom: 24px; }}
  .card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 20px; }}
  .card h3 {{ font-size: 0.85rem; text-transform: uppercase; color: var(--text-muted); margin-bottom: 8px; letter-spacing: 0.5px; }}
  .card .value {{ font-size: 2rem; font-weight: 700; }}
  .card .sub {{ font-size: 0.85rem; color: var(--text-muted); margin-top: 4px; }}
  .speedup {{ color: var(--green); font-weight: 600; }}
  .chart-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 24px; margin-bottom: 24px; }}
  .chart-card h2 {{ font-size: 1.15rem; margin-bottom: 4px; }}
  .chart-card .direction {{ font-size: 0.8rem; color: var(--text-muted); margin-bottom: 16px; font-style: italic; }}
  .chart-wrap {{ position: relative; width: 100%; max-height: 400px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
  th, td {{ padding: 10px 14px; text-align: right; border-bottom: 1px solid var(--border); font-size: 0.9rem; }}
  th {{ background: var(--bg); font-weight: 600; text-align: right; }}
  th:first-child, td:first-child {{ text-align: left; }}
  tr:hover td {{ background: #F1F3F5; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.75rem; font-weight: 600; }}
  .badge-managed {{ background: #E7F3FF; color: var(--intel-blue); }}
  .badge-amd {{ background: #FDE8E8; color: var(--amd-red); }}
  .badge-standard {{ background: #F0F0F0; color: var(--standard-gray); }}
  .section-header {{ background: var(--card-bg); border: 2px solid var(--intel-blue); border-radius: 8px; padding: 16px 24px; margin: 32px 0 16px 0; }}
  .section-header h2 {{ font-size: 1.3rem; color: var(--intel-blue); margin: 0; }}
  .section-header.competitive {{ border-color: var(--amd-red); }}
  .section-header.competitive h2 {{ color: var(--amd-red); }}
  .insight {{ background: #E8F5E9; border-left: 4px solid var(--green); padding: 16px 20px; border-radius: 0 8px 8px 0; margin-bottom: 24px; }}
  .insight h3 {{ color: var(--green); margin-bottom: 8px; }}
  .insight.competitive {{ background: #E7F3FF; border-color: var(--intel-blue); }}
  .insight.competitive h3 {{ color: var(--intel-blue); }}
  .insight ul {{ margin-left: 20px; }}
  .insight li {{ margin-bottom: 4px; }}
  footer {{ text-align: center; color: var(--text-muted); font-size: 0.8rem; padding: 24px 0; border-top: 1px solid var(--border); margin-top: 32px; }}
  .pred-bar {{ display: flex; align-items: center; gap: 8px; margin: 4px 0; }}
  .pred-bar .bar {{ height: 18px; background: var(--intel-light); border-radius: 3px; min-width: 4px; }}
  .pred-bar .label {{ font-size: 0.85rem; min-width: 160px; }}
  .pred-bar .count {{ font-size: 0.8rem; color: var(--text-muted); }}
</style>
</head>
<body>
<header>
  <div class="container">
    <h1>ResNet-50 v1.5 INT8 Classification Benchmark</h1>
    <p>Intel Managed vs Standard Serverless + Intel vs AMD Competitive Comparison &mdash; {html.escape(timestamp)}</p>
    <p style="opacity:0.75;font-size:0.9rem">Model: {html.escape(str(model))} | Precision: {html.escape(str(precision))} | Batch Size: {bs} | Instances: {n_inst}</p>
  </div>
</header>

<div class="container">

<!-- ============================================================= -->
<!-- SECTION 1: Intel Managed vs Standard Serverless                -->
<!-- ============================================================= -->
<div class="section-header">
  <h2>Comparison 1: Intel Managed Instance vs Standard Serverless</h2>
</div>

<!-- Key Metrics Cards -->
<div class="grid">
  <div class="card">
    <h3>Images Processed</h3>
    <div class="value">{len(managed) + len(standard)}</div>
    <div class="sub">{len(managed)} managed &middot; {len(standard)} standard &middot; {batch_size} per batch &middot; {iterations} iterations</div>
  </div>
  <div class="card">
    <h3>CPU Model (Managed)</h3>
    <div class="value" style="font-size:1rem;word-break:break-word">{html.escape(str(m_cpu))}</div>
    <div class="sub">Reported by Lambda via lscpu</div>
  </div>
  <div class="card">
    <h3>CPU Model (Standard)</h3>
    <div class="value" style="font-size:1rem;word-break:break-word">{html.escape(str(s_cpu))}</div>
    <div class="sub">Reported by Lambda via lscpu</div>
  </div>
  <div class="card">
    <h3>Inference Speedup</h3>
    <div class="value speedup">{_safe_speedup(_avg(managed, 'inference_avg_per_iteration'), _avg(standard, 'inference_avg_per_iteration'))}x</div>
    <div class="sub">Avg per-iteration inference: <span class="badge badge-managed">{_avg(managed, 'inference_avg_per_iteration')} ms</span> vs <span class="badge badge-standard">{_avg(standard, 'inference_avg_per_iteration')} ms</span></div>
  </div>
  <div class="card">
    <h3>End-to-End Speedup</h3>
    <div class="value speedup">{_safe_speedup(_avg(managed, 'total'), _avg(standard, 'total'))}x</div>
    <div class="sub">Avg total per image: <span class="badge badge-managed">{_avg(managed, 'total')} ms</span> vs <span class="badge badge-standard">{_avg(standard, 'total')} ms</span></div>
  </div>
  <div class="card">
    <h3>Wall-Clock Total</h3>
    <div class="value">{m_wall_total}s <span style="font-size:0.9rem;color:var(--text-muted)">vs</span> {s_wall_total}s</div>
    <div class="sub"><span class="badge badge-managed">Managed</span> vs <span class="badge badge-standard">Standard</span> &mdash; <span class="speedup">{_safe_speedup(m_wall_total, s_wall_total)}x</span></div>
  </div>
</div>

<!-- Cost Estimation Cards -->
{"" if not cost else f'''
<div class="grid">
  <div class="card">
    <h3>Managed Instance Cost</h3>
    <div class="value">${cost["managed_total"]:.6f}</div>
    <div class="sub">${cost["per_image_managed"]:.8f} per image &middot; {cost["managed_compute_seconds"]:.1f}s compute</div>
  </div>
  <div class="card">
    <h3>Serverless Cost</h3>
    <div class="value">${cost["serverless_total"]:.6f}</div>
    <div class="sub">${cost["per_image_serverless"]:.8f} per image &middot; {cost["serverless_gb_seconds"]:.1f} GB-sec</div>
  </div>
  <div class="card">
    <h3>Cost Savings (Managed)</h3>
    <div class="value {"speedup" if cost["savings_pct"] > 0 else ""}">{cost["savings_pct"]}%</div>
    <div class="sub">Managed vs Serverless &mdash; {"managed is cheaper" if cost["savings_pct"] > 0 else "serverless is cheaper"}</div>
  </div>
</div>
'''}

<!-- Key Insights -->
<div class="insight">
  <h3>Key Insights</h3>
  <ul>
    <li>Intel Xeon 7i managed instances achieved <strong>{_safe_speedup(_avg(managed, 'inference_avg_per_iteration'), _avg(standard, 'inference_avg_per_iteration'))}x faster inference</strong> per iteration thanks to Intel AMX hardware acceleration.</li>
    <li>End-to-end per-image processing was <strong>{_safe_speedup(_avg(managed, 'total'), _avg(standard, 'total'))}x faster</strong> on managed instances.</li>
    <li>Across all {len(managed)} managed invocations, total Lambda compute time was <strong>{round(m_total_sum/1000, 1)}s</strong> vs <strong>{round(s_total_sum/1000, 1)}s</strong> for standard.</li>
    <li>Each invocation ran <strong>{iters} inference iterations</strong> of MobileNet V2 (ONNX) via OpenCV DNN.</li>
    <li>Wall-clock processing of all {batch_size} images per iteration averaged <strong>{round(m_wall_total / max(len(managed_wall_times),1), 1)}s</strong> (managed) vs <strong>{round(s_wall_total / max(len(standard_wall_times),1), 1)}s</strong> (standard).</li>
    {f'<li>Estimated compute cost: <strong>${cost["managed_total"]:.6f}</strong> (managed) vs <strong>${cost["serverless_total"]:.6f}</strong> (serverless) — <strong>{cost["savings_pct"]}% savings</strong> with managed instances.</li>' if cost else ''}
    {f'<li>24-hour projection: <strong>{cost["imgs_24h_managed"]:,}</strong> images (managed) vs <strong>{cost["imgs_24h_serverless"]:,}</strong> (serverless) — <strong>${cost["cost_24h_managed"]:.4f}</strong> vs <strong>${cost["cost_24h_serverless"]:.4f}</strong> ({cost["savings_24h_pct"]}% savings).</li>' if cost else ''}
  </ul>
</div>

<!-- Chart 1: Per-Image Average Comparison (grouped bar) -->
<div class="chart-card">
  <h2>Per-Image Average Timing Comparison</h2>
  <div class="direction">&#9660; Lower is better for all metrics</div>
  <div class="chart-wrap"><canvas id="chartAvg"></canvas></div>
</div>

<!-- Chart 2: Speedup Factor -->
<div class="chart-card">
  <h2>Speedup Factor (Standard / Managed)</h2>
  <div class="direction">&#9650; Higher is better &mdash; values above 1.0x indicate managed instance advantage</div>
  <div class="chart-wrap"><canvas id="chartSpeedup"></canvas></div>
</div>

<!-- Chart 3: Timing Breakdown Stacked Bar -->
<div class="chart-card">
  <h2>Average Processing Time Breakdown</h2>
  <div class="direction">&#9660; Lower is better &mdash; shows where time is spent per image</div>
  <div class="chart-wrap"><canvas id="chartBreakdown"></canvas></div>
</div>

<!-- Chart 4: Wall-Clock Per Iteration -->
{"" if not managed_wall_times else f'''
<div class="chart-card">
  <h2>Wall-Clock Time Per Iteration ({batch_size} images each)</h2>
  <div class="direction">&#9660; Lower is better &mdash; real-world time from upload to last result collected</div>
  <div class="chart-wrap"><canvas id="chartWall"></canvas></div>
</div>
'''}

<!-- Chart 5: Per-Image Total Time Distribution -->
<div class="chart-card">
  <h2>Per-Image Total Processing Time Distribution</h2>
  <div class="direction">&#9660; Lower is better &mdash; each point is one Lambda invocation's total time</div>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;">
    <div><canvas id="chartDistManaged"></canvas></div>
    <div><canvas id="chartDistStandard"></canvas></div>
  </div>
</div>

<!-- Detailed Results Table -->
<div class="chart-card">
  <h2>Detailed Per-Image Average Metrics</h2>
  <table>
    <thead>
      <tr>
        <th>Metric</th>
        <th>Managed (ms)</th>
        <th>Standard (ms)</th>
        <th>Speedup</th>
        <th>Direction</th>
      </tr>
    </thead>
    <tbody>
      {"".join(f'''<tr>
        <td>{lbl}</td>
        <td>{_avg(managed, key)}</td>
        <td>{_avg(standard, key)}</td>
        <td class="speedup">{_safe_speedup(_avg(managed, key), _avg(standard, key))}x</td>
        <td>&#9660; Lower is better</td>
      </tr>''' for lbl, key, _ in bar_metrics)}
    </tbody>
  </table>
</div>

<!-- Aggregate Totals Table -->
<div class="chart-card">
  <h2>Aggregate Processing Totals</h2>
  <table>
    <thead><tr><th>Metric</th><th>Managed</th><th>Standard</th><th>Speedup</th></tr></thead>
    <tbody>
      <tr><td>Sum of Lambda processing</td><td>{round(m_total_sum, 1)} ms</td><td>{round(s_total_sum, 1)} ms</td><td class="speedup">{_safe_speedup(m_total_sum, s_total_sum)}x</td></tr>
      <tr><td>Sum of inference time</td><td>{round(m_inf_sum, 1)} ms</td><td>{round(s_inf_sum, 1)} ms</td><td class="speedup">{_safe_speedup(m_inf_sum, s_inf_sum)}x</td></tr>
      <tr><td>Images processed</td><td>{len(managed)}</td><td>{len(standard)}</td><td>&mdash;</td></tr>
      <tr><td>Wall-clock total</td><td>{m_wall_total} s</td><td>{s_wall_total} s</td><td class="speedup">{_safe_speedup(m_wall_total, s_wall_total)}x</td></tr>
    </tbody>
  </table>
</div>

<!-- Cost Comparison Table -->
{"" if not cost else f'''
<div class="chart-card">
  <h2>Estimated Compute Cost Comparison (USD)</h2>
  <p style="font-size:0.85rem;color:var(--text-muted);margin-bottom:12px;">Managed cost = EC2 instance (amortised) + 15% management fee + request charge. No per-duration GB-second fee. Serverless cost = GB-second duration charge + request charge.</p>
  <table>
    <thead><tr><th>Metric</th><th>Managed</th><th>Standard (Serverless)</th></tr></thead>
    <tbody>
      <tr><td>Total compute cost</td><td>${cost["managed_total"]:.6f}</td><td>${cost["serverless_total"]:.6f}</td></tr>
      <tr><td>&nbsp;&nbsp;EC2 instance (amortised)</td><td>${cost["managed_instance_cost"]:.6f}</td><td>&mdash;</td></tr>
      <tr><td>&nbsp;&nbsp;15% management fee</td><td>${cost["managed_mgmt_fee"]:.6f}</td><td>&mdash;</td></tr>
      <tr><td>&nbsp;&nbsp;Request charge</td><td>${cost["managed_request_cost"]:.6f}</td><td>&mdash;</td></tr>
      <tr><td>Cost per image</td><td>${cost["per_image_managed"]:.8f}</td><td>${cost["per_image_serverless"]:.8f}</td></tr>
      <tr><td>GB-seconds consumed</td><td>&mdash;</td><td>{cost["serverless_gb_seconds"]:.2f}</td></tr>
      <tr><td>Compute seconds</td><td>{cost["managed_compute_seconds"]:.2f}</td><td>&mdash;</td></tr>
      <tr><td>Serverless compute charge</td><td>&mdash;</td><td>${cost["serverless_compute_cost"]:.6f}</td></tr>
      <tr><td>Serverless request charge</td><td>&mdash;</td><td>${cost["serverless_request_cost"]:.6f}</td></tr>
      <tr style="font-weight:600;"><td>Savings (managed vs serverless)</td><td colspan="2" class="speedup">{cost["savings_pct"]}%</td></tr>
    </tbody>
  </table>
</div>

<div class="chart-card">
  <h2>24-Hour Continuous Processing Projection</h2>
  <p style="font-size:0.85rem;color:var(--text-muted);margin-bottom:12px;">Projected throughput and cost if processing images continuously for 24 hours based on observed per-image averages.</p>
  <table>
    <thead><tr><th>Metric</th><th>Managed</th><th>Standard (Serverless)</th></tr></thead>
    <tbody>
      <tr><td>Images in 24 hours</td><td>{cost["imgs_24h_managed"]:,}</td><td>{cost["imgs_24h_serverless"]:,}</td></tr>
      <tr><td>Projected 24h cost</td><td>${cost["cost_24h_managed"]:.4f}</td><td>${cost["cost_24h_serverless"]:.4f}</td></tr>
      <tr><td>Cost per image</td><td>${cost["per_image_managed"]:.8f}</td><td>${cost["per_image_serverless"]:.8f}</td></tr>
      <tr style="font-weight:600;"><td>24h savings (managed vs serverless)</td><td colspan="2" class="speedup">{cost["savings_24h_pct"]}%</td></tr>
    </tbody>
  </table>
</div>
'''}

{"" if not breakeven else f'''
<!-- Break-Even Analysis Chart -->
<div class="chart-card">
  <h2>Break-Even Analysis: Managed vs Serverless Cost</h2>
  <div class="direction">The crossover point where managed instances become cheaper than serverless</div>
  <div style="background:#E8F5E9;border-left:4px solid #28A745;padding:12px 16px;border-radius:0 8px 8px 0;margin-bottom:16px;">
    <strong>Break-even throughput: {breakeven["breakeven_images_per_hour"]:,} images/hour</strong><br>
    <span style="font-size:0.9rem;color:var(--text-muted);">
      Below this &rarr; serverless is cheaper (pay only for what you use).<br>
      Above this &rarr; managed is cheaper (fixed EC2 cost is amortised across more images).
    </span>
  </div>
  <div class="chart-wrap"><canvas id="chartBreakeven"></canvas></div>
  <table style="margin-top:16px;">
    <thead><tr><th>Metric</th><th>Value</th></tr></thead>
    <tbody>
      <tr><td>Managed fixed hourly cost (EC2 + 15%)</td><td>${breakeven["managed_fixed_hourly"]:.4f}/hr</td></tr>
      <tr><td>Serverless cost per image</td><td>${breakeven["serverless_per_image"]:.10f}</td></tr>
      <tr><td>Break-even throughput</td><td>{breakeven["breakeven_images_per_hour"]:,} images/hour</td></tr>
    </tbody>
  </table>
</div>
'''}

{"" if not instance_comparison else f'''
<!-- Instance Size Cost Comparison -->
<div class="chart-card">
  <h2>Intel c7i Instance Size Cost Comparison</h2>
  <p style="font-size:0.85rem;color:var(--text-muted);margin-bottom:12px;">Projected cost-per-image and break-even throughput across c7i instance sizes. Per-image costs assume the same processing time as measured on the deployed instance &mdash; larger instances may process faster, reducing actual per-image cost.</p>
  <table>
    <thead><tr><th>Instance Type</th><th>vCPUs</th><th>RAM (GB)</th><th>On-Demand $/hr</th><th>$/hr + 15% Fee</th><th>Cost per Image</th><th>Break-Even (img/hr)</th></tr></thead>
    <tbody>
      {ic_rows_html}
    </tbody>
  </table>
</div>
'''}

<!-- Top Predictions -->
{"" if not top_preds_sorted else f'''
<div class="chart-card">
  <h2>Top Predicted Classes (Managed Lambda)</h2>
  <div style="margin-top:12px;">
    {"".join(f'<div class="pred-bar"><span class="label">{html.escape(cls)}</span><div class="bar" style="width:{count*100//max(top_preds_sorted[0][1],1)}%"></div><span class="count">{count} images</span></div>' for cls, count in top_preds_sorted)}
  </div>
</div>
'''}

{"" if not amd_results else f'''
<!-- ================================================================== -->
<!-- COMPARISON 2: Intel Managed vs AMD Managed (Competitive)           -->
<!-- ================================================================== -->
<div class="section-header competitive">
  <h2>Comparison 2: Intel Managed Instance vs AMD Managed Instance</h2>
</div>

<!-- Competitive Summary Cards -->
<div class="grid">
  <div class="card">
    <h3>Intel Avg Total (ms)</h3>
    <div class="value" style="color:var(--intel-blue)">{_avg(managed, "total")}</div>
    <div class="sub">{len(managed)} images on c7i (Intel Xeon 7i)</div>
  </div>
  <div class="card">
    <h3>AMD Avg Total (ms)</h3>
    <div class="value" style="color:var(--amd-red)">{_avg(amd_results, "total")}</div>
    <div class="sub">{len(amd_results)} images on c7a (AMD EPYC)</div>
  </div>
  <div class="card">
    <h3>Intel vs AMD Speedup</h3>
    <div class="value speedup">{_safe_speedup(_avg(managed, "total"), _avg(amd_results, "total"))}x</div>
    <div class="sub">{"Intel is faster" if _avg(managed, "total") < _avg(amd_results, "total") else "AMD is faster"}</div>
  </div>
</div>

{comp_cost_cards_html}

<!-- Competitive Key Insights -->
<div class="insight competitive" style="border-left-color:var(--amd-red);">
  <h3>Competitive Insights</h3>
  <ul>
    <li>Intel Xeon 7i managed instances achieved <strong>{_safe_speedup(_avg(managed, "inference_avg_per_iteration"), _avg(amd_results, "inference_avg_per_iteration"))}x</strong> inference speedup vs AMD EPYC thanks to Intel AMX hardware acceleration.</li>
    <li>End-to-end per-image processing: Intel <strong>{_avg(managed, "total")} ms</strong> vs AMD <strong>{_avg(amd_results, "total")} ms</strong> ({_safe_speedup(_avg(managed, "total"), _avg(amd_results, "total"))}x).</li>
    <li>Aggregate processing: Intel <strong>{round(_total(managed, "total"), 1)} ms</strong> vs AMD <strong>{round(_total(amd_results, "total"), 1)} ms</strong>.</li>
    {comp_cost_insights_html}
  </ul>
</div>

<!-- Competitive Per-Image Comparison Chart -->
<div class="chart-card">
  <h2>Intel vs AMD: Per-Image Average Timing</h2>
  <div class="direction">&#9660; Lower is better for all metrics</div>
  <div class="chart-wrap"><canvas id="chartCompAvg"></canvas></div>
</div>

<!-- Competitive Speedup Chart -->
<div class="chart-card">
  <h2>Intel vs AMD: Speedup Factor (AMD / Intel)</h2>
  <div class="direction">&#9650; Higher is better &mdash; values above 1.0x indicate Intel advantage</div>
  <div class="chart-wrap"><canvas id="chartCompSpeedup"></canvas></div>
</div>

<!-- Competitive Breakdown Stacked Chart -->
<div class="chart-card">
  <h2>Intel vs AMD: Processing Time Breakdown</h2>
  <div class="direction">&#9660; Lower is better &mdash; comparison of where time is spent</div>
  <div class="chart-wrap"><canvas id="chartCompBreakdown"></canvas></div>
</div>

{comp_wall_html}

<!-- Competitive Detailed Per-Image Metrics Table -->
<div class="chart-card">
  <h2>Intel vs AMD: Detailed Per-Image Average Metrics</h2>
  <table>
    <thead>
      <tr>
        <th>Metric</th>
        <th>Intel (ms)</th>
        <th>AMD (ms)</th>
        <th>Speedup</th>
        <th>Direction</th>
      </tr>
    </thead>
    <tbody>
      {comp_metric_rows_html}
    </tbody>
  </table>
</div>

<!-- Competitive Aggregate Totals -->
<div class="chart-card">
  <h2>Intel vs AMD: Aggregate Processing Totals</h2>
  <table>
    <thead><tr><th>Metric</th><th>Intel</th><th>AMD</th><th>Speedup</th></tr></thead>
    <tbody>
      <tr><td>Sum of Lambda processing</td><td>{round(_total(managed, "total"), 1)} ms</td><td>{round(_total(amd_results, "total"), 1)} ms</td><td class="speedup">{_safe_speedup(_total(managed, "total"), _total(amd_results, "total"))}x</td></tr>
      <tr><td>Sum of inference time</td><td>{round(_total(managed, "inference_total"), 1)} ms</td><td>{round(_total(amd_results, "inference_total"), 1)} ms</td><td class="speedup">{_safe_speedup(_total(managed, "inference_total"), _total(amd_results, "inference_total"))}x</td></tr>
      <tr><td>Images processed</td><td>{len(managed)}</td><td>{len(amd_results)}</td><td>&mdash;</td></tr>
      <tr><td>Wall-clock total</td><td>{m_wall_total} s</td><td>{a_wall_total} s</td><td class="speedup">{_safe_speedup(m_wall_total, a_wall_total)}x</td></tr>
    </tbody>
  </table>
</div>

{comp_cost_table_html}
{comp_cost_24h_html}
'''}

</div><!-- /.container -->

<footer>
  <p>Generated by benchmark.py &mdash; ResNet-50 v1.5 INT8 Lambda Managed Instance Benchmark &mdash; {html.escape(timestamp)}</p>
</footer>

<script>
const MANAGED_COLOR = '#0068B5';
const MANAGED_BG = 'rgba(0, 104, 181, 0.7)';
const STANDARD_COLOR = '#6C757D';
const STANDARD_BG = 'rgba(108, 117, 125, 0.7)';

// Chart 1: Grouped bar — per-image averages
new Chart(document.getElementById('chartAvg'), {{
  type: 'bar',
  data: {{
    labels: {bar_labels},
    datasets: [
      {{ label: 'Managed (Intel Xeon 7i)', data: {bar_managed}, backgroundColor: MANAGED_BG, borderColor: MANAGED_COLOR, borderWidth: 1 }},
      {{ label: 'Standard (Serverless)', data: {bar_standard}, backgroundColor: STANDARD_BG, borderColor: STANDARD_COLOR, borderWidth: 1 }},
    ]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ position: 'top' }} }},
    scales: {{ y: {{ beginAtZero: true, title: {{ display: true, text: 'Milliseconds (lower is better)' }} }} }}
  }}
}});

// Chart 2: Speedup horizontal bar
const speedups = {json.dumps(speedups)};
new Chart(document.getElementById('chartSpeedup'), {{
  type: 'bar',
  data: {{
    labels: {json.dumps(speedup_labels)},
    datasets: [{{
      label: 'Speedup (x)',
      data: speedups,
      backgroundColor: speedups.map(v => v >= 1 ? 'rgba(40, 167, 69, 0.7)' : 'rgba(220, 53, 69, 0.7)'),
      borderColor: speedups.map(v => v >= 1 ? '#28A745' : '#DC3545'),
      borderWidth: 1
    }}]
  }},
  options: {{
    indexAxis: 'y',
    responsive: true,
    plugins: {{
      legend: {{ display: false }},
      annotation: {{ annotations: {{ line1: {{ type: 'line', xMin: 1, xMax: 1, borderColor: '#999', borderWidth: 1, borderDash: [4,4] }} }} }}
    }},
    scales: {{ x: {{ beginAtZero: true, title: {{ display: true, text: 'Speedup factor (higher is better)' }} }} }}
  }}
}});

// Chart 3: Stacked breakdown
new Chart(document.getElementById('chartBreakdown'), {{
  type: 'bar',
  data: {{
    labels: ['Managed (Intel Xeon 7i)', 'Standard (Serverless)'],
    datasets: [
      {",".join(f'{{ label: "{breakdown_labels[i]}", data: [{m_breakdown[i]}, {s_breakdown[i]}], backgroundColor: ["rgba(0,104,181,{0.3+i*0.15})","rgba(108,117,125,{0.3+i*0.15})"] }}' for i in range(len(breakdown_keys)))}
    ]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ position: 'top' }} }},
    scales: {{
      x: {{ stacked: true }},
      y: {{ stacked: true, beginAtZero: true, title: {{ display: true, text: 'Milliseconds (lower is better)' }} }}
    }}
  }}
}});

// Chart 4: Wall-clock per iteration
{"" if not managed_wall_times else f'''
new Chart(document.getElementById('chartWall'), {{
  type: 'line',
  data: {{
    labels: {wall_iter_labels},
    datasets: [
      {{ label: 'Managed (Intel Xeon 7i)', data: {wall_managed}, borderColor: MANAGED_COLOR, backgroundColor: 'rgba(0,104,181,0.1)', fill: true, tension: 0.3 }},
      {{ label: 'Standard (Serverless)', data: {wall_standard}, borderColor: STANDARD_COLOR, backgroundColor: 'rgba(108,117,125,0.1)', fill: true, tension: 0.3 }},
    ]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ position: 'top' }} }},
    scales: {{ y: {{ beginAtZero: true, title: {{ display: true, text: 'Seconds (lower is better)' }} }} }}
  }}
}});
'''}

// Chart 5: Distribution scatter
function drawDist(canvasId, data, label, color) {{
  new Chart(document.getElementById(canvasId), {{
    type: 'scatter',
    data: {{
      datasets: [{{
        label: label,
        data: data.map((v, i) => ({{ x: i + 1, y: v }})),
        backgroundColor: color,
        pointRadius: 3,
      }}]
    }},
    options: {{
      responsive: true,
      plugins: {{ legend: {{ position: 'top' }}, title: {{ display: true, text: label }} }},
      scales: {{
        x: {{ title: {{ display: true, text: 'Image #' }} }},
        y: {{ beginAtZero: true, title: {{ display: true, text: 'Total ms (lower is better)' }} }}
      }}
    }}
  }});
}}
drawDist('chartDistManaged', {json.dumps(m_totals)}, 'Managed (Intel Xeon 7i)', MANAGED_BG);
drawDist('chartDistStandard', {json.dumps(s_totals)}, 'Standard (Serverless)', STANDARD_BG);

{"" if not breakeven else f'''
// Chart: Break-Even Analysis
(function() {{
  const canvas = document.getElementById('chartBreakeven');
  if (!canvas) return;
  const points = {json.dumps(breakeven["curve_points"])};
  const labels = points.map(p => p.n);
  const managedData = points.map(p => p.managed);
  const serverlessData = points.map(p => p.serverless);
  const breakEvenN = {breakeven["breakeven_images_per_hour"]};

  new Chart(canvas, {{
    type: "line",
    data: {{
      labels: labels,
      datasets: [
        {{
          label: "Managed (EC2 + 15% fee + requests)",
          data: managedData,
          borderColor: MANAGED_COLOR,
          backgroundColor: "rgba(0,104,181,0.05)",
          fill: true,
          tension: 0.1,
          pointRadius: 0,
          borderWidth: 2,
        }},
        {{
          label: "Serverless (GB-sec + requests)",
          data: serverlessData,
          borderColor: STANDARD_COLOR,
          backgroundColor: "rgba(108,117,125,0.05)",
          fill: true,
          tension: 0.1,
          pointRadius: 0,
          borderWidth: 2,
        }}
      ]
    }},
    options: {{
      responsive: true,
      plugins: {{
        legend: {{ position: "top" }},
        annotation: {{
          annotations: {{
            breakEvenLine: {{
              type: "line",
              xMin: labels.indexOf(labels.reduce((prev, curr) => Math.abs(curr - breakEvenN) < Math.abs(prev - breakEvenN) ? curr : prev)),
              xMax: labels.indexOf(labels.reduce((prev, curr) => Math.abs(curr - breakEvenN) < Math.abs(prev - breakEvenN) ? curr : prev)),
              borderColor: "#DC3545",
              borderWidth: 2,
              borderDash: [6, 4],
              label: {{
                display: true,
                content: "Break-even: " + breakEvenN.toLocaleString() + " img/hr",
                position: "start",
                backgroundColor: "#DC3545",
                color: "#fff",
                font: {{ size: 11 }}
              }}
            }}
          }}
        }}
      }},
      scales: {{
        x: {{
          title: {{ display: true, text: "Images per Hour" }},
          ticks: {{
            callback: function(val) {{ return labels[val] ? labels[val].toLocaleString() : ""; }},
            maxTicksLimit: 10
          }}
        }},
        y: {{
          beginAtZero: true,
          title: {{ display: true, text: "Cost per Hour (USD)" }},
          ticks: {{ callback: function(val) {{ return "$" + val.toFixed(4); }} }}
        }}
      }}
    }}
  }});
}})();
'''}

{"" if not amd_results else f'''
// ================================================================
// COMPARISON 2 CHARTS: Intel vs AMD
// ================================================================
const AMD_COLOR = "#ED1C24";
const AMD_BG = "rgba(237, 28, 36, 0.7)";

// Competitive Chart 1: Grouped bar — Intel vs AMD per-image averages
new Chart(document.getElementById("chartCompAvg"), {{
  type: "bar",
  data: {{
    labels: {bar_labels},
    datasets: [
      {{ label: "Intel (c7i Xeon 7i)", data: {bar_managed}, backgroundColor: MANAGED_BG, borderColor: MANAGED_COLOR, borderWidth: 1 }},
      {{ label: "AMD (c7a EPYC)", data: {bar_amd}, backgroundColor: AMD_BG, borderColor: AMD_COLOR, borderWidth: 1 }},
    ]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ position: "top" }} }},
    scales: {{ y: {{ beginAtZero: true, title: {{ display: true, text: "Milliseconds (lower is better)" }} }} }}
  }}
}});

// Competitive Chart 2: Speedup horizontal bar (AMD / Intel)
const compSpeedups = {json.dumps(comp_speedups)};
new Chart(document.getElementById("chartCompSpeedup"), {{
  type: "bar",
  data: {{
    labels: {json.dumps(speedup_labels)},
    datasets: [{{
      label: "Speedup (x)",
      data: compSpeedups,
      backgroundColor: compSpeedups.map(v => v >= 1 ? "rgba(40,167,69,0.7)" : "rgba(220,53,69,0.7)"),
      borderColor: compSpeedups.map(v => v >= 1 ? "#28A745" : "#DC3545"),
      borderWidth: 1
    }}]
  }},
  options: {{
    indexAxis: "y",
    responsive: true,
    plugins: {{
      legend: {{ display: false }},
      annotation: {{ annotations: {{ line1: {{ type: "line", xMin: 1, xMax: 1, borderColor: "#999", borderWidth: 1, borderDash: [4,4] }} }} }}
    }},
    scales: {{ x: {{ beginAtZero: true, title: {{ display: true, text: "Speedup factor — AMD/Intel (higher = Intel is faster)" }} }} }}
  }}
}});

// Competitive Chart 3: Stacked breakdown Intel vs AMD
new Chart(document.getElementById("chartCompBreakdown"), {{
  type: "bar",
  data: {{
    labels: ["Intel (c7i Xeon 7i)", "AMD (c7a EPYC)"],
    datasets: [
      {",".join(f'{{ label: "{breakdown_labels[i]}", data: [{m_breakdown[i]}, {a_breakdown[i] if i < len(a_breakdown) else 0}], backgroundColor: ["rgba(0,104,181,{0.3+i*0.15})","rgba(237,28,36,{0.3+i*0.15})"] }}' for i in range(len(breakdown_keys)))}
    ]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ position: "top" }} }},
    scales: {{
      x: {{ stacked: true }},
      y: {{ stacked: true, beginAtZero: true, title: {{ display: true, text: "Milliseconds (lower is better)" }} }}
    }}
  }}
}});

{comp_wall_chart_js}
'''}
</script>
</body>
</html>"""

    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report_html)
    print(f"\n  HTML report saved to: {report_path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Benchmark managed-instance vs standard Lambda ResNet-50 v1.5 INT8 classification",
    )
    parser.add_argument("--input-bucket", required=True, help="S3 input bucket name")
    parser.add_argument("--output-bucket", required=True, help="S3 output bucket name")
    parser.add_argument("--image-path", help="Path to a single local test image")
    parser.add_argument(
        "--image-dir", default="./images",
        help="Path to directory of images (default: ./images)",
    )
    parser.add_argument(
        "--iterations", type=int, default=5,
        help="Number of benchmark iterations (default: 5)",
    )
    parser.add_argument(
        "--warmup", action="store_true",
        help="Run warmup invocations before benchmark to absorb cold-start latency",
    )
    parser.add_argument(
        "--timeout", type=int, default=600,
        help="Seconds to wait per result before timeout (default: 600)",
    )
    parser.add_argument(
        "--report", default="benchmark_report.html",
        help="Path for the HTML report (default: benchmark_report.html)",
    )
    parser.add_argument(
        "--managed-hourly-rate", type=float, default=DEFAULT_MANAGED_HOURLY_RATE,
        help=f"Managed instance hourly cost in USD (default: {DEFAULT_MANAGED_HOURLY_RATE})",
    )
    parser.add_argument(
        "--serverless-gb-second-rate", type=float, default=DEFAULT_SERVERLESS_GB_SECOND_RATE,
        help=f"Serverless Lambda per-GB-second rate in USD (default: {DEFAULT_SERVERLESS_GB_SECOND_RATE})",
    )
    parser.add_argument(
        "--no-live-pricing", action="store_true",
        help="Disable live AWS Pricing API lookups and use hardcoded default rates instead",
    )
    parser.add_argument(
        "--instance-type", default="c7i.xlarge",
        help="EC2 instance type for managed-instance cost lookup (default: c7i.xlarge)",
    )
    parser.add_argument(
        "--amd-hourly-rate", type=float, default=DEFAULT_AMD_MANAGED_HOURLY_RATE,
        help=f"AMD managed instance hourly cost in USD (default: {DEFAULT_AMD_MANAGED_HOURLY_RATE})",
    )
    parser.add_argument(
        "--amd-instance-type", default="c7a.xlarge",
        help="AMD EC2 instance type for cost lookup (default: c7a.xlarge)",
    )
    args = parser.parse_args()

    if args.image_path and not os.path.isfile(args.image_path):
        print(f"Error: Image file not found: {args.image_path}")
        sys.exit(1)
    if not args.image_path and not os.path.isdir(args.image_dir):
        print(f"Error: Image directory not found: {args.image_dir}")
        sys.exit(1)

    run_benchmark(args)


if __name__ == "__main__":
    main()
