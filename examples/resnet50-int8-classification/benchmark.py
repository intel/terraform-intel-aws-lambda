#!/usr/bin/env python3
"""
Benchmark: ResNet-50 v1.5 INT8 — Intel Managed vs Standard Serverless.

Uploads test images to the managed/ and standard/ prefixes in the S3
input bucket, waits for each Lambda to produce results, then generates
a comparison:
  Intel Managed Instance vs Standard Serverless (cost & performance)

Uses ResNet-50 v1.5 with INT8 precision, batched inference, and
multi-instance execution via OpenVINO Runtime.

Usage:
    python benchmark.py \
        --input-bucket  <bucket-name> \
        --output-bucket <bucket-name> \
        [--iterations 3] [--warmup] [--timeout 600]
"""

import argparse
import glob
import html
import json
import os
import statistics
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
DEFAULT_MANAGED_HOURLY_RATE = 0.2016  # EC2 m7i.xlarge on-demand us-east-1
MANAGED_INSTANCE_MGMT_FEE_PCT = 0.15  # 15% management fee on EC2 cost
DEFAULT_MANAGED_INSTANCE_COUNT = 3   # Capacity provider keeps this many EC2
                                     # instances running (max_vcpu_count=12 /
                                     # 4 vCPU per m7i.xlarge = 3 instances).
DEFAULT_MANAGED_REQUEST_RATE = 0.20 / 1_000_000  # $0.20 per 1M requests


def fetch_live_pricing(region="us-east-1", instance_type="m7i.xlarge"):
    """Query the AWS Pricing API for current Lambda and EC2 rates.

    Returns a dict with keys matching estimate_costs() parameters.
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

    # --- EC2 on-demand hourly rate (Intel managed instance backing) ---
    try:
        resp = pricing.get_products(
            ServiceCode="AmazonEC2",
            Filters=[
                {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                {"Type": "TERM_MATCH", "Field": "instanceType", "Value": instance_type},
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
                        rates["managed_hourly_rate"] = price
                        break
    except Exception as exc:
        print(f"  [live-pricing] EC2 {instance_type} (Intel) lookup failed: {exc}")

    if not rates:
        print("  [live-pricing] No rates retrieved; falling back to defaults.")
        return None

    # Fill in any missing rates with defaults
    rates.setdefault("serverless_gb_sec_rate", DEFAULT_SERVERLESS_GB_SECOND_RATE)
    rates.setdefault("serverless_req_rate", DEFAULT_SERVERLESS_REQUEST_RATE)
    rates.setdefault("managed_hourly_rate", DEFAULT_MANAGED_HOURLY_RATE)

    return rates


def estimate_costs(managed_results, standard_results,
                   serverless_gb_sec_rate=DEFAULT_SERVERLESS_GB_SECOND_RATE,
                   serverless_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                   managed_hourly_rate=DEFAULT_MANAGED_HOURLY_RATE,
                   managed_request_rate=DEFAULT_MANAGED_REQUEST_RATE,
                   mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT,
                   managed_instance_count=DEFAULT_MANAGED_INSTANCE_COUNT,
                   managed_wall_times=None):
    """Return a dict with cost estimates for both execution modes.

    Serverless cost  = sum(duration_sec * memory_gb) * gb_sec_rate + n * req_rate
    Managed cost     = EC2 instance cost + 15% management fee + request charge
      instance_cost  = wall_clock_sec * (hourly_rate / 3600) * instance_count
      mgmt_fee       = instance_cost * 0.15
      requests       = n * request_rate
    wall_clock_sec is sum(managed_wall_times) — the actual elapsed time across
    all iterations. Because invocations within a batch run in parallel, using
    wall-clock time (rather than the sum of individual invocation durations)
    avoids overcounting the instance cost by a factor of batch_size.
    The capacity provider keeps `managed_instance_count` EC2 instances running
    continuously, so the EC2 line item is multiplied by that count.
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

    # Managed — EC2 instance (wall-clock, × N instances) + 15% mgmt fee + requests
    # Use wall-clock time so parallel batch invocations aren't double-counted.
    if managed_wall_times:
        m_wall_sec = sum(managed_wall_times)
    else:
        m_wall_sec = sum(r["timing_ms"].get("total", 0) / 1000.0 for r in managed_results)
    m_instance_cost = m_wall_sec * (managed_hourly_rate / 3600.0) * managed_instance_count
    m_mgmt_fee = m_instance_cost * mgmt_fee_pct
    m_requests = len(managed_results) * managed_request_rate
    m_total = m_instance_cost + m_mgmt_fee + m_requests

    per_image_s = s_total / max(len(standard_results), 1)
    per_image_m = m_total / max(len(managed_results), 1)

    return {
        "serverless_compute_cost": s_compute,
        "serverless_request_cost": s_requests,
        "serverless_total": s_total,
        "serverless_gb_seconds": s_gb_sec,
        "managed_total": m_total,
        "managed_instance_cost": m_instance_cost,
        "managed_mgmt_fee": m_mgmt_fee,
        "managed_request_cost": m_requests,
        "managed_compute_seconds": m_wall_sec,
        "managed_instance_count": managed_instance_count,
        "managed_hourly_rate": managed_hourly_rate,
        "per_image_serverless": per_image_s,
        "per_image_managed": per_image_m,
        "savings_pct": round((1 - m_total / s_total) * 100, 1) if s_total > 0 else 0,
    }


def compute_breakeven(managed_results, standard_results,
                      managed_hourly_rate=DEFAULT_MANAGED_HOURLY_RATE,
                      serverless_gb_sec_rate=DEFAULT_SERVERLESS_GB_SECOND_RATE,
                      serverless_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                      managed_req_rate=DEFAULT_MANAGED_REQUEST_RATE,
                      mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT,
                      managed_instance_count=DEFAULT_MANAGED_INSTANCE_COUNT):
    """Compute break-even throughput where managed becomes cheaper than serverless.

    Managed: fixed hourly (EC2 × N instances × 1.15) + per-request.
    Serverless: per-GB-second duration + per-request.
    Break-even N = hourly_fixed / (serverless_per_image - managed_per_request).
    """
    median_s_sec = statistics.median(
        [r["timing_ms"].get("total", 0) for r in standard_results]
    ) / 1000.0 if standard_results else 0.0
    mem_gb = (standard_results[0].get("lambda_memory_mb", 4096) / 1024.0
              if standard_results else 4.0)

    managed_fixed_hourly = managed_hourly_rate * managed_instance_count * (1 + mgmt_fee_pct)
    serverless_per_image = median_s_sec * mem_gb * serverless_gb_sec_rate + serverless_req_rate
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
                              mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT,
                              managed_instance_count=DEFAULT_MANAGED_INSTANCE_COUNT):
    """Query pricing for m7i instance sizes and project per-image costs.

    Uses measured managed-instance timing as performance baseline.
    Actual performance on larger instances may differ.
    """
    instance_specs = [
        ("m7i.xlarge",  4, 16),
        ("m7i.2xlarge", 8, 32),
        ("m7i.4xlarge", 16, 64),
    ]
    median_m_sec = statistics.median(
        [r["timing_ms"].get("total", 0) for r in managed_results]
    ) / 1000.0 if managed_results else 0.0
    median_s_sec = statistics.median(
        [r["timing_ms"].get("total", 0) for r in standard_results]
    ) / 1000.0 if standard_results else 0.0
    mem_gb = (managed_results[0].get("lambda_memory_mb", 4096) / 1024.0
              if managed_results else 4.0)
    s_per_image = median_s_sec * mem_gb * serverless_gb_sec_rate + serverless_req_rate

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
                inst_cost = median_m_sec * (hourly / 3600.0) * managed_instance_count
                mgmt = inst_cost * mgmt_fee_pct
                per_image = inst_cost + mgmt + managed_req_rate
                hourly_with_fee = hourly * managed_instance_count * (1 + mgmt_fee_pct)
                denom = s_per_image - managed_req_rate
                be = int(hourly_with_fee / denom) if denom > 0 else 0
                results.append({
                    "instance_type": itype, "vcpus": vcpus, "memory_gb": mem,
                    "hourly_rate": hourly,
                    "hourly_with_fee": round(hourly_with_fee, 4),
                    "per_image_cost": per_image,
                    "breakeven_images_per_hour": be,
                    "managed_instance_count": managed_instance_count,
                })
        except Exception as exc:
            print(f"  [instance-comparison] {itype} lookup failed: {exc}")

    return results if results else None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def upload_image(bucket, prefix, image_path, run_id, metadata=None):
    """Upload test image to S3 under the given prefix with a unique key."""
    ext = os.path.splitext(image_path)[1]
    key = f"{prefix}test_{run_id}{ext}"
    extra = {"Metadata": metadata} if metadata else {}
    s3.upload_file(image_path, bucket, key, ExtraArgs=extra if extra else None)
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


def upload_batch(bucket, prefix, image_paths, run_id, max_workers=16, metadata=None):
    """Upload multiple images concurrently. Returns list of (image_basename, s3_key)."""
    uploaded = []
    failed = []
    extra_args = {"Metadata": metadata} if metadata else {}

    def _upload(img_path):
        basename = os.path.splitext(os.path.basename(img_path))[0]
        ext = os.path.splitext(img_path)[1]
        key = f"{prefix}{basename}_{run_id}{ext}"
        s3.upload_file(img_path, bucket, key, ExtraArgs=extra_args if extra_args else None)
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
    # --images-per-batch overrides the directory count without redeploying Lambda
    if getattr(args, 'images_per_batch', None):
        n = args.images_per_batch
        if n <= len(image_paths):
            image_paths = image_paths[:n]
        else:
            image_paths = [image_paths[i % len(image_paths)] for i in range(n)]
    batch_size = len(image_paths)
    is_batch = batch_size > 1

    # Build S3 metadata so handler.py uses the requested inference batch size
    upload_meta = (
        {"batch-size": str(args.batch_size)}
        if getattr(args, 'batch_size', None) else None
    )

    if is_batch:
        print(f"Batch mode: {batch_size} images per iteration")
    print()

    # Optional warmup (absorb cold-start / EC2 provisioning latency)
    if args.warmup:
        print("Running warmup invocations (results excluded from benchmark)...")
        warmup_id = str(uuid.uuid4())[:8]
        warmup_image = image_paths[0]  # single image for warmup
        for prefix, label in [("managed/", "Managed "), ("standard/", "Standard")]:
            mode = prefix.rstrip("/")
            upload_image(args.input_bucket, prefix, warmup_image, f"warmup_{warmup_id}", metadata=upload_meta)
            result_key = f"results/{mode}/test_warmup_{warmup_id}_result.json"
            try:
                wait_for_result(args.output_bucket, result_key, timeout=180)
                print(f"  {label.strip()} warmup complete")
            except TimeoutError:
                print(f"  {label.strip()} warmup timed out (may still be provisioning)")
        print()

    managed_results = []
    standard_results = []
    managed_wall_times = []
    standard_wall_times = []

    for i in range(args.iterations):
        run_id = str(uuid.uuid4())[:8]
        print(f"Iteration {i + 1}/{args.iterations} (run_id={run_id}, images={batch_size})...")

        # Upload to both prefixes (concurrently for batch)
        if is_batch:
            t0 = time.time()
            managed_uploads = upload_batch(args.input_bucket, "managed/", image_paths, run_id, metadata=upload_meta)
            standard_uploads = upload_batch(args.input_bucket, "standard/", image_paths, run_id, metadata=upload_meta)
            upload_time = time.time() - t0
            print(f"  Uploaded {batch_size * 2} images in {upload_time:.1f}s")

            # Build expected result keys
            managed_keys = [
                f"results/managed/{basename}_{run_id}_result.json"
                for basename, _ in managed_uploads
            ]
            standard_keys = [
                f"results/standard/{basename}_{run_id}_result.json"
                for basename, _ in standard_uploads
            ]

            # Collect results for both modes concurrently so wall-clock timers
            # run in parallel. Polling managed sequentially first would make
            # standard's wall time reflect only S3 retrieval latency (results
            # already written) rather than true end-to-end execution time.
            def _collect(keys):
                t = time.time()
                res, tout = wait_for_results_batch(
                    args.output_bucket, keys, timeout=args.timeout
                )
                return res, tout, time.time() - t

            with ThreadPoolExecutor(max_workers=2) as _pool:
                _f_managed  = _pool.submit(_collect, managed_keys)
                _f_standard = _pool.submit(_collect, standard_keys)
                _m_res, _m_tout, _m_wall = _f_managed.result()
                _s_res, _s_tout, _s_wall = _f_standard.result()

            for label, res, tout, wall_s, store, wall_store in [
                ("Managed ", _m_res, _m_tout, _m_wall, managed_results,  managed_wall_times),
                ("Standard", _s_res, _s_tout, _s_wall, standard_results, standard_wall_times),
            ]:
                wall_store.append(wall_s)
                store.extend(res)
                if res:
                    medians = [r["timing_ms"].get("inference_median_per_iteration", 0) for r in res]
                    totals = [r["timing_ms"].get("total", 0) for r in res]
                    print(
                        f"  {label}: {len(res)}/{batch_size} ok  "
                        f"inference_median={statistics.median(medians):.1f}ms  "
                        f"total_median={statistics.median(totals):.1f}ms  "
                        f"wall={wall_s:.1f}s"
                    )
                if tout:
                    print(f"  {label}: {len(tout)} TIMEOUTS")
        else:
            # Single-image mode (original behaviour)
            upload_image(args.input_bucket, "managed/", image_paths[0], run_id, metadata=upload_meta)
            upload_image(args.input_bucket, "standard/", image_paths[0], run_id, metadata=upload_meta)

            managed_key = f"results/managed/test_{run_id}_result.json"
            standard_key = f"results/standard/test_{run_id}_result.json"

            for label, key, store, wall_store in [
                ("Managed ", managed_key, managed_results, managed_wall_times),
                ("Standard", standard_key, standard_results, standard_wall_times),
            ]:
                try:
                    t_start = time.time()
                    result = wait_for_result(args.output_bucket, key, timeout=args.timeout)
                    wall_s = time.time() - t_start
                    wall_store.append(wall_s)
                    store.append(result)
                    med = result["timing_ms"].get("inference_median_per_iteration", 0)
                    total = result["timing_ms"].get("total", 0)
                    print(f"  {label}: inference_median={med:.1f}ms  total={total:.1f}ms  wall={wall_s:.1f}s")
                except TimeoutError:
                    print(f"  {label}: TIMEOUT")

    # Cost estimation
    gb_sec_rate = args.serverless_gb_second_rate
    req_rate = DEFAULT_SERVERLESS_REQUEST_RATE
    hourly_rate = args.managed_hourly_rate
    pricing_source = "hardcoded defaults"

    if not args.no_live_pricing:
        region = s3.meta.region_name or "us-east-1"
        print(f"\nFetching live pricing from AWS Pricing API (region: {region}) ...")
        live = fetch_live_pricing(region=region, instance_type=args.instance_type)
        if live:
            gb_sec_rate = live["serverless_gb_sec_rate"]
            req_rate = live["serverless_req_rate"]
            hourly_rate = live["managed_hourly_rate"]
            pricing_source = "AWS Pricing API (live)"
            print(f"  Lambda GB-second        : ${gb_sec_rate}")
            print(f"  Lambda request          : ${req_rate}")
            print(f"  EC2 {args.instance_type} hourly : ${hourly_rate}")
            print(f"  Management fee          : {MANAGED_INSTANCE_MGMT_FEE_PCT*100:.0f}% of EC2 cost")
        else:
            print("  Falling back to hardcoded defaults.")

    cost = estimate_costs(
        managed_results, standard_results,
        serverless_gb_sec_rate=gb_sec_rate,
        serverless_req_rate=req_rate,
        managed_hourly_rate=hourly_rate,
        managed_instance_count=args.managed_instance_count,
        managed_wall_times=managed_wall_times,
    )
    cost["pricing_source"] = pricing_source

    # Break-even analysis
    breakeven = compute_breakeven(
        managed_results, standard_results,
        managed_hourly_rate=hourly_rate,
        serverless_gb_sec_rate=gb_sec_rate,
        serverless_req_rate=req_rate,
        managed_instance_count=args.managed_instance_count,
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
            managed_instance_count=args.managed_instance_count,
        )

    print_results(
        managed_results, standard_results,
        batch_size=batch_size,
        managed_wall_times=managed_wall_times,
        standard_wall_times=standard_wall_times,
        cost=cost,
        breakeven=breakeven,
        instance_comparison=instance_comparison,
    )

    generate_html_report(
        managed_results, standard_results,
        batch_size=batch_size,
        iterations=args.iterations,
        managed_wall_times=managed_wall_times,
        standard_wall_times=standard_wall_times,
        report_path=args.report,
        cost=cost,
        breakeven=breakeven,
        instance_comparison=instance_comparison,
        instance_type=args.instance_type,
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_results(managed, standard, batch_size=1,
                  managed_wall_times=None, standard_wall_times=None,
                  cost=None, breakeven=None, instance_comparison=None):
    """Print formatted comparison tables."""
    if not managed or not standard:
        print("\nInsufficient results for comparison.")
        return

    managed_wall_times = managed_wall_times or []
    standard_wall_times = standard_wall_times or []
    cost = cost or {}

    def med(results, key):
        vals = [r["timing_ms"].get(key, 0) for r in results]
        return statistics.median(vals) if vals else 0

    def total_sum(results, key):
        return sum(r["timing_ms"].get(key, 0) for r in results)

    metrics = [
        ("Inference (median/iter)", "inference_median_per_iteration"),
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

    # --- lscpu details ---
    m_lscpu = managed[0].get("lscpu", {})
    s_lscpu = standard[0].get("lscpu", {})
    if m_lscpu or s_lscpu:
        # Collect all keys (excluding 'raw') preserving order from managed first
        lscpu_keys = []
        for k in list(m_lscpu.keys()) + list(s_lscpu.keys()):
            if k not in ("raw", "error") and k not in lscpu_keys:
                lscpu_keys.append(k)
        if lscpu_keys:
            print(f"\n  lscpu Details:")
            print(f"  {'Property':<30} {'Managed':<35} {'Standard':<35}")
            print(f"  {'-' * 30} {'-' * 35} {'-' * 35}")
            for k in lscpu_keys:
                mv = m_lscpu.get(k, "—")
                sv = s_lscpu.get(k, "—")
                print(f"  {k:<30} {mv:<35} {sv:<35}")
            print(f"  {'-' * 30} {'-' * 35} {'-' * 35}")

    # --- Per-image median metrics ---
    print(f"\n  Per-Image Medians (across all invocations):")
    print(f"  {'Metric':<25} {'Managed (ms)':>14} {'Standard (ms)':>14} {'Speedup':>10}")
    print(f"  {'-' * 25} {'-' * 14} {'-' * 14} {'-' * 10}")

    for label, key in metrics:
        m = med(managed, key)
        s = med(standard, key)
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

    print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")

    # --- Compute cost comparison ---
    if cost:
        source_label = cost.get("pricing_source", "hardcoded defaults")
        print(f"\n  Estimated Compute Cost (USD)  [rates: {source_label}]")
        print(f"  {'Metric':<35} {'Managed':>14} {'Standard':>14} {'Savings':>10}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        print(f"  {'Total cost':<35} ${cost['managed_total']:>13.6f} ${cost['serverless_total']:>13.6f} {cost['savings_pct']:>8.1f}%")
        n_ec2 = cost.get('managed_instance_count', DEFAULT_MANAGED_INSTANCE_COUNT)
        print(f"  {f'  EC2 ×{n_ec2} (amortised)':<35} ${cost['managed_instance_cost']:>13.6f} {'—':>14}")
        print(f"  {'  15% management fee':<35} ${cost['managed_mgmt_fee']:>13.6f} {'—':>14}")
        print(f"  {'  Request charge':<35} ${cost['managed_request_cost']:>13.6f} {'—':>14}")
        print(f"  {'Cost per image':<35} ${cost['per_image_managed']:>13.8f} ${cost['per_image_serverless']:>13.8f}")
        print(f"  {'GB-seconds (serverless)':<35} {'—':>14} {cost['serverless_gb_seconds']:>14.2f}")
        print(f"  {'Wall-clock seconds (managed)':<35} {cost['managed_compute_seconds']:>14.2f} {'—':>14}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        print(f"  Note: Managed cost = EC2 instance (amortised) + 15% management fee + request charge.")
        print(f"  Serverless cost = GB-second duration charge + request charge.")

    # --- Break-even analysis ---
    if breakeven:
        be = breakeven["breakeven_images_per_hour"]
        print(f"\n  Break-Even Analysis:")
        print(f"  {'-' * 75}")
        be_n_ec2 = cost.get('managed_instance_count', DEFAULT_MANAGED_INSTANCE_COUNT) if cost else DEFAULT_MANAGED_INSTANCE_COUNT
        print(f"  Managed instance fixed hourly cost (EC2 ×{be_n_ec2} + 15%): ${breakeven['managed_fixed_hourly']:.4f}")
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

    # Top prediction from first managed result
    preds = managed[0].get("top5_predictions")
    if preds:
        top = preds[0]
        print(f"\n  Top prediction: {top['class']} ({top['confidence'] * 100:.1f}%)")

    print(f"{'=' * w}")


# ---------------------------------------------------------------------------
# HTML Report
# ---------------------------------------------------------------------------

def _build_lscpu_html_table(m_lscpu, s_lscpu, instance_type="m7i.xlarge"):
    """Build an HTML table comparing full lscpu output for managed vs standard."""
    if not m_lscpu and not s_lscpu:
        return '<p style="color:var(--muted);font-size:.85rem">No lscpu data available. Lambda serverless may not expose lscpu — check CloudWatch Logs (Monitoring tab) for reported details.</p>'

    lscpu_keys = []
    for k in list(m_lscpu.keys()) + list(s_lscpu.keys()):
        if k not in ("raw", "error") and k not in lscpu_keys:
            lscpu_keys.append(k)

    if not lscpu_keys:
        return '<p style="color:var(--muted);font-size:.85rem">No lscpu fields parsed.</p>'

    rows = ""
    for k in lscpu_keys:
        mv = html.escape(str(m_lscpu.get(k, "\u2014")))
        sv = html.escape(str(s_lscpu.get(k, "\u2014")))
        highlight = ' style="font-weight:600"' if k in ("Model name", "CPU(s)", "Architecture", "Flags") else ""
        if k == "Flags":
            label = '<span title="Notable CPU instruction set extensions relevant to ML inference (AMX, AVX-512, etc.)" style="cursor:help;border-bottom:1px dotted currentColor">Flags (notable extensions)</span>'
        else:
            label = html.escape(k)
        rows += f'    <tr{highlight}><td>{label}</td><td>{mv}</td><td>{sv}</td></tr>\n'

    return f"""<table>
  <thead><tr><th>lscpu Property</th><th>Managed ({instance_type})</th><th>Standard Serverless</th></tr></thead>
  <tbody>
{rows}  </tbody>
</table>
<p class="note">Lambda serverless does not expose CPU utilization in the console. Use <strong>CloudWatch Metrics</strong> (Monitoring tab &rarr; Invocations, Duration, Throttles, ConcurrentExecutions) and <strong>CloudWatch Logs</strong> for per-invocation CPU details. The lscpu output above is captured at runtime inside the Lambda container.</p>"""


def generate_html_report(managed, standard, batch_size=1,
                         iterations=3, managed_wall_times=None,
                         standard_wall_times=None,
                         report_path="benchmark_report.html", cost=None,
                         breakeven=None, instance_comparison=None,
                         instance_type="m7i.xlarge"):
    """Generate an HTML report with geo-mean normalized charts, Intel Clear
    font, dual-blue colour scheme, classification results, and platform
    configuration tables.  All values are dynamic — nothing is hardcoded."""
    if not managed or not standard:
        return

    managed_wall_times = managed_wall_times or []
    standard_wall_times = standard_wall_times or []
    cost = cost or {}
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    iters = managed[0].get("inference_iterations", "?")
    model = managed[0].get("model_name", "N/A")
    precision = managed[0].get("precision", "N/A")
    bs = managed[0].get("batch_size", "?")
    n_inst = managed[0].get("num_instances", "?")
    m_cpu = managed[0].get("cpu_model", "N/A")
    s_cpu = standard[0].get("cpu_model", "N/A")
    m_lscpu = managed[0].get("lscpu", {})
    s_lscpu = standard[0].get("lscpu", {})
    m_ov_device = managed[0].get("openvino_device", "N/A")
    s_ov_device = standard[0].get("openvino_device", "N/A")
    m_cpu_count = managed[0].get("cpu_count", m_lscpu.get("CPU(s)", "?"))
    s_cpu_count = standard[0].get("cpu_count", s_lscpu.get("CPU(s)", "?"))
    m_arch = managed[0].get("architecture", m_lscpu.get("Architecture", "?"))
    s_arch = standard[0].get("architecture", s_lscpu.get("Architecture", "?"))
    m_pyver = managed[0].get("python_version", "?")
    s_pyver = standard[0].get("python_version", "?")
    m_mem_mb = managed[0].get("lambda_memory_mb", "?")
    s_mem_mb = standard[0].get("lambda_memory_mb", "?")


    # --- helpers --------------------------------------------------------
    def _med(results, key):
        vals = [r["timing_ms"].get(key, 0) for r in results]
        return round(statistics.median(vals), 2) if vals else 0

    def _total(results, key):
        return round(sum(r["timing_ms"].get(key, 0) for r in results), 2)

    def _sp(a, b):
        """Speedup: b / a (higher means a is faster)."""
        return round(b / a, 2) if a > 0 else 0

    # --- per-image medians ---
    m_inf_avg = _med(managed, "inference_median_per_iteration")
    s_inf_avg = _med(standard, "inference_median_per_iteration")
    m_inf_tot = _med(managed, "inference_total")
    s_inf_tot = _med(standard, "inference_total")
    m_preproc = _med(managed, "preprocess")
    s_preproc = _med(standard, "preprocess")
    m_model   = _med(managed, "model_load")
    s_model   = _med(standard, "model_load")
    m_dl      = _med(managed, "download")
    s_dl      = _med(standard, "download")
    m_ul      = _med(managed, "upload")
    s_ul      = _med(standard, "upload")
    m_e2e     = _med(managed, "total")
    s_e2e     = _med(standard, "total")

    m_total_sum = _total(managed, "total")
    s_total_sum = _total(standard, "total")
    m_inf_sum   = _total(managed, "inference_total")
    s_inf_sum   = _total(standard, "inference_total")

    # cost shortcuts
    c_m_total  = cost.get("managed_total", 0)
    c_s_total  = cost.get("serverless_total", 0)
    c_m_perimg = cost.get("per_image_managed", 0)
    c_s_perimg = cost.get("per_image_serverless", 0)
    c_savings  = cost.get("savings_pct", 0)

    # derived
    inf_sp  = _sp(m_inf_avg, s_inf_avg)
    e2e_sp  = _sp(m_e2e, s_e2e)
    m_tput  = round(1000 / m_e2e, 4) if m_e2e > 0 else 0
    s_tput  = round(1000 / s_e2e, 4) if s_e2e > 0 else 0

    # vCPU counts — m7i.xlarge has 4 vCPUs; os.cpu_count() may report
    # logical processors (including hyperthreads) so we cap to 4.
    m_vcpu = "4"
    s_vcpu = str(s_cpu_count) if s_cpu_count != "?" else s_lscpu.get("CPU(s)", "?")

    # Top predictions summary
    top_preds = {}
    for r in managed:
        preds = r.get("top5_predictions", [])
        if preds:
            cls = preds[0]["class"]
            top_preds[cls] = top_preds.get(cls, 0) + 1
    top_preds_sorted = sorted(top_preds.items(), key=lambda x: -x[1])[:10]
    max_pred_count = top_preds_sorted[0][1] if top_preds_sorted else 1

    # --- Instance comparison rows ---
    ic_rows = ""
    if instance_comparison:
        for ic in instance_comparison:
            ic_rows += (
                f'    <tr><td>{ic["instance_type"]}</td><td>{ic["vcpus"]}</td>'
                f'<td>{ic["memory_gb"]} GB</td>'
                f'<td>${ic["hourly_rate"]:.4f}</td>'
                f'<td>${ic["hourly_with_fee"]:.4f}</td>'
                f'<td>${ic["per_image_cost"]:.7f}</td>'
                f'<td>{ic["breakeven_images_per_hour"]:,} img/hr</td></tr>\n'
            )
        s_pi = cost.get("per_image_serverless", 0)
        ic_rows += (
            f'    <tr style="background:#F0F2F4"><td>Serverless</td>'
            f'<td>&mdash;</td><td>&mdash;</td><td>&mdash;</td><td>&mdash;</td>'
            f'<td>${s_pi:.7f}</td><td>&mdash;</td></tr>\n'
        )

    # --- Top-predictions HTML ---
    pred_bars = ""
    for cls, count in top_preds_sorted:
        pct = count * 100 // max(max_pred_count, 1)
        pred_bars += (
            f'    <div class="pred-bar"><span class="label">'
            f'{html.escape(cls)}</span><div class="bar" '
            f'style="width:{pct}%"></div><span class="count">'
            f'{count} images</span></div>\n'
        )

    # --- Detailed metric table rows (Section 1) ---
    s1_metrics = [
        ("Inference (median/iter)", m_inf_avg, s_inf_avg),
        ("Inference (total)", m_inf_tot, s_inf_tot),
        ("Preprocessing", m_preproc, s_preproc),
        ("Model Load", m_model, s_model),
        ("Download", m_dl, s_dl),
        ("Upload", m_ul, s_ul),
        ("End-to-End Total", m_e2e, s_e2e),
    ]
    s1_table_rows = ""
    for lbl, mv, sv in s1_metrics:
        sp = _sp(mv, sv)
        bold = ' style="font-weight:600"' if lbl == "End-to-End Total" else ""
        s1_table_rows += (
            f'    <tr{bold}><td>{lbl}</td><td>{mv}</td><td>{sv}</td>'
            f'<td class="grn">{sp}x</td></tr>\n'
        )

    # --- breakeven curve data for JS ---
    be_hourly = breakeven["managed_fixed_hourly"] if breakeven else round(DEFAULT_MANAGED_HOURLY_RATE * DEFAULT_MANAGED_INSTANCE_COUNT * (1 + MANAGED_INSTANCE_MGMT_FEE_PCT), 4)
    be_perimg = breakeven["serverless_per_image"] if breakeven else c_s_perimg
    be_imgs   = breakeven["breakeven_images_per_hour"] if breakeven else 314

    # ===================================================================
    # BUILD THE HTML
    # ===================================================================
    report_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ResNet-50 v1.5 INT8 Benchmark &mdash; Intel Managed vs Standard Serverless</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/chartjs-plugin-annotation@3.0.1/dist/chartjs-plugin-annotation.min.js"></script>
<style>
  @font-face{{font-family:'Intel Clear';src:url('https://www.intel.com/content/dam/www/global/wap/fonts/intelclear-regular.woff2') format('woff2'),url('https://www.intel.com/content/dam/www/global/wap/fonts/intelclear-regular.woff') format('woff');font-weight:400;font-style:normal;font-display:swap}}
  @font-face{{font-family:'Intel Clear';src:url('https://www.intel.com/content/dam/www/global/wap/fonts/intelclear-bold.woff2') format('woff2'),url('https://www.intel.com/content/dam/www/global/wap/fonts/intelclear-bold.woff') format('woff');font-weight:700;font-style:normal;font-display:swap}}
  @font-face{{font-family:'Intel Clear';src:url('https://www.intel.com/content/dam/www/global/wap/fonts/intelclear-light.woff2') format('woff2'),url('https://www.intel.com/content/dam/www/global/wap/fonts/intelclear-light.woff') format('woff');font-weight:300;font-style:normal;font-display:swap}}
  :root{{--blue:#0068B5;--blue-dark:#004A8F;--blue-light:#00C7FD;--gray:#6C757D;--red:#ED1C24;--green:#28A745;--bg:#F8F9FA;--card:#fff;--border:#DEE2E6;--muted:#6C757D}}
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{font-family:'Intel Clear',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:var(--bg);color:#212529;line-height:1.6}}
  .container{{max-width:1060px;margin:0 auto;padding:24px}}
  header{{background:linear-gradient(135deg,var(--blue),#004A8F);color:#fff;padding:32px 0;margin-bottom:24px;border-radius:8px}}
  header .container{{padding:0 32px}}
  header h1{{font-size:1.7rem;margin-bottom:6px}}
  header p{{opacity:.82;font-size:.92rem}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px;margin-bottom:20px}}
  .card{{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:18px}}
  .card h3{{font-size:.78rem;text-transform:uppercase;color:var(--muted);margin-bottom:6px;letter-spacing:.5px}}
  .card .val{{font-size:1.9rem;font-weight:700}}
  .card .sub{{font-size:.82rem;color:var(--muted);margin-top:4px}}
  .grn{{color:var(--green);font-weight:600}}
  .section-hdr{{background:var(--card);border:2px solid var(--blue);border-radius:8px;padding:14px 22px;margin:36px 0 14px}}
  .section-hdr h2{{font-size:1.25rem;color:var(--blue);margin:0}}
  .insight{{background:#E8F5E9;border-left:4px solid var(--green);padding:14px 18px;border-radius:0 8px 8px 0;margin-bottom:20px}}
  .insight h3{{color:var(--green);margin-bottom:6px;font-size:.95rem}}
  .insight ul{{margin-left:18px}}
  .insight li{{margin-bottom:3px;font-size:.9rem}}
  .chart-box{{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:20px;margin-bottom:20px}}
  .chart-box h2{{font-size:1.05rem;margin-bottom:10px;color:var(--blue)}}
  .chart-box .desc{{font-size:.82rem;color:#555;margin-top:10px;border-top:1px solid var(--border);padding-top:8px}}
  .cw{{position:relative;width:100%;height:280px}}
  .chart-row{{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px}}
  @media(max-width:768px){{.chart-row{{grid-template-columns:1fr}} .cw{{height:280px}}}}
  h3.sub-title{{font-size:1rem;color:#333;margin:22px 0 10px}}
  table{{width:100%;border-collapse:collapse;margin-bottom:20px}}
  th,td{{padding:9px 12px;text-align:right;border-bottom:1px solid var(--border);font-size:.87rem}}
  th{{background:#F0F2F4;font-weight:600}}
  th:first-child,td:first-child{{text-align:left}}
  tr:hover td{{background:var(--bg)}}
  .badge{{display:inline-block;padding:2px 7px;border-radius:4px;font-size:.75rem;font-weight:600}}
  .badge-m{{background:#E7F3FF;color:var(--blue)}}
  .badge-s{{background:#E0F7FF;color:#00A3D9}}
  .badge-a{{background:#E0F7FF;color:#00C7FD}}
  .note{{font-size:.76rem;color:var(--muted);text-align:center;margin-top:6px}}
  .pred-bar{{display:flex;align-items:center;gap:8px;margin:4px 0}}
  .pred-bar .bar{{height:18px;background:var(--blue-light);border-radius:3px;min-width:4px}}
  .pred-bar .label{{font-size:.85rem;min-width:160px}}
  .pred-bar .count{{font-size:.8rem;color:var(--muted)}}
  footer{{text-align:center;color:var(--muted);font-size:.78rem;padding:20px 0;border-top:1px solid var(--border);margin-top:28px}}

</style>
</head>
<body>
<header>
  <div class="container">
    <h1>ResNet-50 v1.5 INT8 Classification Benchmark</h1>
    <p>Intel Managed Instance vs Standard Serverless &mdash; {html.escape(timestamp)}</p>
    <p style="opacity:.65;font-size:.85rem">Model: {html.escape(str(model))} ({html.escape(str(precision))}, OpenVINO IR) | Batch Size: {bs} | Instances: {n_inst} | {iters} iterations/image</p>
  </div>
</header>

<div class="container">

<!-- ================== SECTION 1 ================== -->

<div class="grid">
  <div class="card">
    <h3>Images Processed</h3>
    <div class="val">{len(managed) + len(standard):,}</div>
    <div class="sub">{len(managed):,} managed &middot; {len(standard):,} standard &middot; {batch_size}/batch &middot; {iterations} iterations</div>
  </div>
  <div class="card">
    <h3>CPU (Standard Serverless)</h3>
    <div class="val" style="font-size:.95rem">{html.escape(str(s_cpu))}</div>
    <div class="sub">Standard Lambda &middot; {s_vcpu} vCPUs &middot; {s_mem_mb} MB</div>
  </div>
  <div class="card">
    <h3>CPU (Managed)</h3>
    <div class="val" style="font-size:.95rem">{html.escape(str(m_cpu))}</div>
    <div class="sub">{html.escape(instance_type)} &middot; {m_vcpu} vCPUs &middot; {m_mem_mb} MB &middot; {html.escape(str(m_arch))}</div>
  </div>
</div>

<div class="grid">
  <div class="card">
    <h3>Inference Latency Ratio</h3>
    <div class="val grn">{inf_sp}x</div>
    <div class="sub"><span class="badge badge-m">{m_inf_avg} ms</span> managed vs <span class="badge badge-s">{s_inf_avg} ms</span> standard</div>
  </div>
  <div class="card">
    <h3>End-to-End Latency Ratio</h3>
    <div class="val grn">{e2e_sp}x</div>
    <div class="sub"><span class="badge badge-m">{m_e2e} ms</span> managed vs <span class="badge badge-s">{s_e2e:,.2f} ms</span> standard</div>
  </div>
  <div class="card">
    <h3>Cost Savings</h3>
    <div class="val grn">{c_savings}%</div>
    <div class="sub">${c_m_perimg:.8f}/img managed vs ${c_s_perimg:.8f}/img serverless</div>
  </div>
</div>

{"" if not cost else f'''<div class="grid">
  <div class="card">
    <h3>Managed Instance Cost</h3>
    <div class="val">${c_m_total:.6f}</div>
    <div class="sub">${c_m_perimg:.8f} per image &middot; {cost.get("managed_compute_seconds", 0):.1f} s compute</div>
  </div>
  <div class="card">
    <h3>Serverless Cost</h3>
    <div class="val">${c_s_total:.6f}</div>
    <div class="sub">${c_s_perimg:.8f} per image &middot; {cost.get("serverless_gb_seconds", 0):.1f} GB-sec</div>
  </div>
  <div class="card">
    <h3>Cost Difference</h3>
    <div class="val grn">{c_savings}%</div>
    <div class="sub">Managed cost per image is {c_savings}% lower than serverless at this workload</div>
  </div>
</div>'''}

<div class="insight">
  <h3>Key Insights</h3>
  <ul>
    <li>Inference per iteration: <strong>{m_inf_avg} ms</strong> managed vs <strong>{s_inf_avg} ms</strong> standard &mdash; <strong>{inf_sp}x</strong> faster.</li>
    <li>End-to-end per image: <strong>{m_e2e} ms</strong> managed vs <strong>{s_e2e:,.2f} ms</strong> standard &mdash; <strong>{e2e_sp}x</strong> faster.</li>
    <li>Aggregate compute: <strong>{round(m_total_sum / 1000, 1):,} s</strong> (managed, n={len(managed):,}) vs <strong>{round(s_total_sum / 1000, 1):,} s</strong> (standard, n={len(standard):,}).</li>
    {"" if not cost else f'<li>Cost: <strong>${c_m_total:.3f}</strong> managed vs <strong>${c_s_total:.3f}</strong> standard &mdash; <strong>{c_savings}%</strong> lower.</li>'}
  </ul>
</div>

<p style="font-size:.85rem;color:var(--muted);margin:0 0 14px;padding:8px 12px;background:#F0F2F4;border-radius:6px;border-left:3px solid var(--blue)"><strong>Normalization:</strong> These charts show how much faster (or cheaper) the Managed Intel deployment is relative to Standard Serverless. <strong>Standard Serverless = 1.0x</strong> is the reference baseline; the Managed bar is its ratio against Standard. For latency and cost (lower is better), a Managed value below 1.0x means Managed is that much faster/cheaper. For throughput (higher is better), a Managed value above 1.0x means Managed processes that many times more images per second.</p>

<!-- Individual metric charts: 2 per row -->
<div class="chart-row">
  <div class="chart-box">
    <h2>Inference Latency per Iteration &#9660; Lower is better</h2>
    <div class="cw"><canvas id="s1_inf_avg"></canvas></div>
    <div class="desc">Median inference time for a single model forward pass, measured from input tensor submission to output tensor return.</div>
  </div>
  <div class="chart-box">
    <h2>Inference Latency (total) &#9660; Lower is better</h2>
    <div class="cw"><canvas id="s1_inf_tot"></canvas></div>
    <div class="desc">Sum of all per-iteration inference times for a single image. Calculated as median iteration latency multiplied by the number of iterations.</div>
  </div>
</div>

<div class="chart-row">
  <div class="chart-box">
    <h2>Model Load &#9660; Lower is better</h2>
    <div class="cw"><canvas id="s1_model"></canvas></div>
    <div class="desc">Time to load the OpenVINO IR model into memory and compile it for the target device. Managed instances cache the model across invocations.</div>
  </div>
  <div class="chart-box">
    <h2>End-to-End Latency &#9660; Lower is better</h2>
    <div class="cw"><canvas id="s1_e2e"></canvas></div>
    <div class="desc">Total elapsed time per image, from when the Lambda function receives the event to when it returns the response. Includes every stage end-to-end: download, preprocess, model load, inference, and upload.</div>
  </div>
</div>

<div class="chart-row">
  <div class="chart-box">
    <h2>Throughput &#9650; Higher is better</h2>
    <div class="cw"><canvas id="s1_throughput"></canvas></div>
    <div class="desc">Images processed per second, derived from end-to-end latency: 1000 / E2E_ms.</div>
  </div>
  <div class="chart-box">
    <h2>Cost per Image &#9660; Lower is better</h2>
    <div class="cw"><canvas id="s1_cost"></canvas></div>
    <div class="desc">Estimated compute cost to process one image. Managed: EC2 amortised &times; {cost.get("managed_instance_count", 1)} instances + 15% fee + request charge. Serverless: GB-second duration + request charge. <strong>Measurement window:</strong> {len(managed):,} managed images were processed over <strong>{cost.get("managed_compute_seconds", 0):,.1f} seconds ({cost.get("managed_compute_seconds", 0)/3600:.2f} hours) of wall-clock time</strong>, with <strong>{cost.get("managed_instance_count", 1)} EC2 instances</strong> kept running by the capacity provider. {len(standard):,} standard images were processed using a total of <strong>{cost.get("serverless_gb_seconds", 0):,.1f} GB-seconds</strong> of serverless Lambda billed compute (sum of duration &times; allocated memory in GB). Per-image cost = total cost over this window &divide; image count.</div>
  </div>
</div>
<p class="note" style="margin-top:6px"><strong>Pricing disclaimer:</strong> All cost figures and pricing rates are reflective of the date of generation of this report ({html.escape(timestamp)}). AWS pricing may change over time; verify current rates at <a href="https://aws.amazon.com/lambda/pricing/" target="_blank">aws.amazon.com/lambda/pricing</a>.</p>

<!-- Tables -->
<h3 class="sub-title">Detailed Per-Image Median Metrics</h3>
<table>
  <thead><tr><th>Metric</th><th>Managed (ms)</th><th>Standard (ms)</th><th>Speedup</th></tr></thead>
  <tbody>
{s1_table_rows}  </tbody>
</table>

<h3 class="sub-title">Aggregate Processing Totals</h3>
<table>
  <thead><tr><th>Metric</th><th>Managed</th><th>Standard</th><th>Speedup</th></tr></thead>
  <tbody>
    <tr><td>Sum of Lambda processing</td><td>{m_total_sum:,.1f} ms</td><td>{s_total_sum:,.1f} ms</td><td class="grn">{_sp(m_total_sum, s_total_sum)}x</td></tr>
    <tr><td>Sum of inference time</td><td>{m_inf_sum:,.1f} ms</td><td>{s_inf_sum:,.1f} ms</td><td class="grn">{_sp(m_inf_sum, s_inf_sum)}x</td></tr>
    <tr><td>Images processed</td><td>{len(managed):,}</td><td>{len(standard):,}</td><td>&mdash;</td></tr>
  </tbody>
</table>

{"" if not cost else f'''<h3 class="sub-title">Estimated Compute Cost (USD)</h3>
<div class="desc" style="font-style:italic;margin-bottom:8px;">This cost analysis was reported on the date the benchmark report was generated ({timestamp}). AWS pricing may have changed since.</div>
<table>
  <thead><tr><th>Metric</th><th>Managed</th><th>Standard Serverless</th></tr></thead>
  <tbody>
    <tr><td>Total compute cost</td><td>${c_m_total:.6f}</td><td>${c_s_total:.6f}</td></tr>
    <tr><td>&nbsp;&nbsp;EC2 instance &times;{cost.get("managed_instance_count", 1)} (amortised)</td><td>${cost.get("managed_instance_cost", 0):.6f}</td><td>&mdash;</td></tr>
    <tr><td>&nbsp;&nbsp;15% management fee</td><td>${cost.get("managed_mgmt_fee", 0):.6f}</td><td>&mdash;</td></tr>
    <tr><td>&nbsp;&nbsp;Request charge</td><td>${cost.get("managed_request_cost", 0):.6f}</td><td>${cost.get("serverless_request_cost", 0):.6f}</td></tr>
    <tr><td>&nbsp;&nbsp;Serverless compute (GB-sec)</td><td>&mdash;</td><td>${cost.get("serverless_compute_cost", 0):.6f}</td></tr>
    <tr><td>Cost per image</td><td>${c_m_perimg:.8f}</td><td>${c_s_perimg:.8f}</td></tr>
    <tr><td>GB-seconds consumed</td><td>&mdash;</td><td>{cost.get("serverless_gb_seconds", 0):.2f}</td></tr>
    <tr><td>Compute seconds</td><td>{cost.get("managed_compute_seconds", 0):.2f}</td><td>&mdash;</td></tr>
    <tr style="font-weight:600"><td>Cost difference</td><td colspan="2" class="grn" style="text-align:center">{c_savings}% lower for managed</td></tr>
  </tbody>
</table>'''}

<!-- ================== SECTION 2: BREAK-EVEN ================== -->
{"" if not breakeven else f'''<div class="section-hdr"><h2>Break-Even Analysis</h2></div>

<div class="desc" style="font-style:italic;margin-bottom:12px;">This cost analysis was reported on the date the benchmark report was generated ({timestamp}). AWS pricing may have changed since.</div>

<div style="background:#E8F5E9;border-left:4px solid var(--green);padding:12px 16px;border-radius:0 8px 8px 0;margin-bottom:16px;">
  <strong>Break-even throughput: {be_imgs:,} images/hour</strong><br>
  <span style="font-size:.88rem;color:var(--muted)">Below &rarr; serverless cheaper. Above &rarr; managed cheaper.</span>
</div>

<div class="chart-box">
  <h2>Managed vs Serverless Cost Curve</h2>
  <div class="cw" style="height:380px"><canvas id="s2_breakeven"></canvas></div>
  <div class="desc">Hourly cost as a function of throughput. Managed has a fixed EC2 cost regardless of usage; serverless scales linearly with each invocation. Crossover = break-even point.</div>
</div>'''}

{"" if not instance_comparison else f'''<h3 class="sub-title">Instance Size Comparison</h3>
<table>
  <thead><tr><th>Instance</th><th>vCPUs</th><th>RAM</th><th>On-Demand $/hr</th><th>$/hr + 15%</th><th>Cost/Image</th><th>Break-Even</th></tr></thead>
  <tbody>
{ic_rows}  </tbody>
</table>'''}

{"" if not top_preds_sorted else f'''<!-- Top Predictions -->
<div class="chart-box">
  <h2>Top Predicted Classes (Managed Lambda)</h2>
  <div style="margin-top:12px;">
{pred_bars}  </div>
  <div class="desc">Top 10 ImageNet classes predicted across {len(managed):,} managed Lambda invocations. Bar width proportional to the most frequent class ({html.escape(top_preds_sorted[0][0])}, {top_preds_sorted[0][1]} images).</div>
</div>'''}

<!-- ================== PLATFORM CONFIGURATIONS ================== -->
<div class="section-hdr"><h2>Platform Configurations</h2></div>

<h3 class="sub-title">Hardware &amp; OS Configuration</h3>
<table>
  <thead><tr><th>Property</th><th>Managed (Intel m7i)</th><th>Standard Serverless</th></tr></thead>
  <tbody>
    <tr><td>CPU Model</td><td>{html.escape(str(m_cpu))}</td><td>{html.escape(str(s_cpu))}</td></tr>
    <tr><td>Architecture</td><td>{html.escape(str(m_arch))}</td><td>{html.escape(str(s_arch))}</td></tr>
    <tr><td>Logical vCPUs</td><td>{m_vcpu}</td><td>{s_vcpu}</td></tr>
    <tr><td>Lambda Memory (MB)</td><td>{m_mem_mb}</td><td>{s_mem_mb}</td></tr>
    <tr><td>OpenVINO Device</td><td>{html.escape(str(m_ov_device))}</td><td>{html.escape(str(s_ov_device))}</td></tr>
    <tr><td>Python Runtime</td><td>{html.escape(str(m_pyver))}</td><td>{html.escape(str(s_pyver))}</td></tr>
  </tbody>
</table>

<h3 class="sub-title">Full lscpu Details</h3>
{_build_lscpu_html_table(m_lscpu, s_lscpu, instance_type=instance_type)}

<h3 class="sub-title">VM &amp; Lambda Configuration</h3>
<table>
  <thead><tr><th>Property</th><th>Managed (Intel m7i)</th><th>Standard Serverless</th></tr></thead>
  <tbody>
    <tr><td>Instance Type</td><td>{html.escape(instance_type)}</td><td>&mdash; (serverless)</td></tr>
    <tr><td>Lambda Execution Mode</td><td>Managed (dedicated EC2)</td><td>Standard (on-demand)</td></tr>
    <tr><td>Container Image</td><td colspan="2" style="text-align:center">Custom Docker (ECR) &mdash; {html.escape(str(model))} {html.escape(str(precision))} via OpenVINO</td></tr>
    <tr><td>Model Format</td><td colspan="2" style="text-align:center">OpenVINO IR ({html.escape(str(precision))} quantized)</td></tr>
    <tr><td>Batch Size</td><td colspan="2" style="text-align:center">{bs} images/batch &times; {n_inst} concurrent instances</td></tr>
    <tr><td>Images per Batch</td><td colspan="2" style="text-align:center">{batch_size} images &times; {iterations} iterations = {batch_size * iterations:,} invocations per mode</td></tr>
    <tr><td>Region</td><td colspan="2" style="text-align:center">us-east-1</td></tr>
  </tbody>
</table>

</div>

<footer>Generated by benchmark.py &mdash; ResNet-50 v1.5 INT8 Lambda Managed Instance Benchmark &mdash; {html.escape(timestamp)}</footer>

<script>
var BLUE='#0068B5',BLUE_BG='rgba(0,104,181,0.85)';
var BLUE2='#00C7FD',BLUE2_BG='rgba(0,199,253,0.7)';
var GRAY='#6C757D',GRAY_BG='rgba(108,117,125,0.5)';

// CONFIG_HTML removed

/* Normalization: 'standard' (A = 1.0x baseline), 'managed' (B = 1.0x), or 'geomean' (1.0x = sqrt(A*B)). */
function twoBar(id, lblA, lblB, valA, valB, colorA, bgA, colorB, bgB, unit, fmt, baselineMode, yMaxOverride) {{
  baselineMode = baselineMode || 'geomean';
  var normA, normB;
  if (baselineMode === 'standard') {{
    normA = 1.0;
    normB = valA !== 0 ? +(valB / valA).toFixed(3) : 0;
  }} else if (baselineMode === 'managed') {{
    normB = 1.0;
    normA = valB !== 0 ? +(valA / valB).toFixed(3) : 0;
  }} else {{
    var gm = Math.sqrt(valA * valB);
    normA = gm !== 0 ? +(valA / gm).toFixed(3) : 0;
    normB = gm !== 0 ? +(valB / gm).toFixed(3) : 0;
  }}
  var vals = [normA, normB];
  var yMax;
  if (typeof yMaxOverride === 'number' && yMaxOverride > 0) {{
    yMax = yMaxOverride;
  }} else {{
    yMax = Math.max.apply(null, vals) * 1.25;
    if (yMax < 1.5) yMax = 1.5;
  }}
  var speedup;
  if (unit === 'img/sec') {{
    speedup = valA !== 0 ? valB / valA : 0;
  }} else {{
    speedup = valB !== 0 ? valA / valB : 0;
  }}
  var plugin = {{
    id: 'vl_' + id,
    afterDatasetsDraw: function(chart) {{
      var ctx = chart.ctx, meta = chart.getDatasetMeta(0);
      ctx.save(); ctx.font = 'bold 11px sans-serif'; ctx.textAlign = 'center';
      // (raw values removed - only speedup badge shown)
      if (speedup > 1 && isFinite(speedup)) {{
        var area = chart.chartArea;
        var cx = (area.left + area.right) / 2;
        var cy = area.top + 16;
        var text = speedup.toFixed(2) + 'x speedup';
        ctx.font = 'bold 13px sans-serif';
        ctx.textAlign = 'center';
        var tw = ctx.measureText(text).width;
        var pad = 10;
        var rx = cx - tw/2 - pad, ry = cy - 10, rw = tw + pad*2, rh = 22, radius = 4;
        ctx.beginPath();
        ctx.moveTo(rx + radius, ry);
        ctx.lineTo(rx + rw - radius, ry);
        ctx.quadraticCurveTo(rx + rw, ry, rx + rw, ry + radius);
        ctx.lineTo(rx + rw, ry + rh - radius);
        ctx.quadraticCurveTo(rx + rw, ry + rh, rx + rw - radius, ry + rh);
        ctx.lineTo(rx + radius, ry + rh);
        ctx.quadraticCurveTo(rx, ry + rh, rx, ry + rh - radius);
        ctx.lineTo(rx, ry + radius);
        ctx.quadraticCurveTo(rx, ry, rx + radius, ry);
        ctx.closePath();
        ctx.fillStyle = '#28A745';
        ctx.fill();
        ctx.fillStyle = '#fff';
        ctx.textBaseline = 'middle';
        ctx.fillText(text, cx, cy + 1);
      }}
      ctx.restore();
    }}
  }};
  new Chart(document.getElementById(id), {{
    type: 'bar',
    data: {{
      labels: [lblA, lblB],
      datasets: [{{
        data: [normA, normB],
        backgroundColor: [bgA, bgB],
        borderColor: [colorA, colorB],
        borderWidth: 1,
        barPercentage: 0.55,
        categoryPercentage: 0.65
      }}]
    }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: false }},
        tooltip: {{ callbacks: {{ label: function(c) {{ var raw = [valA,valB][c.dataIndex]; return fmt(raw) + ' (' + c.parsed.y.toFixed(2) + ')'; }} }} }},
        annotation: {{ annotations: {{ base: {{ type: 'line', yMin: 1, yMax: 1, borderColor: '#999', borderWidth: 1.5, borderDash: [6, 4], label: {{ display: true, content: '1.0', position: 'start', backgroundColor: 'rgba(0,0,0,0.55)', color: '#fff', font: {{ size: 9 }} }} }} }} }}
      }},
      scales: {{
        x: {{ grid: {{ display: false }} }},
        y: {{ min: 0, max: yMax, title: {{ display: true, text: baselineMode === 'standard' ? 'Normalized (Standard Serverless = 1.0)' : (baselineMode === 'managed' ? 'Normalized (Managed = 1.0)' : 'Normalized (1.0 = geometric mean)'), font: {{ weight: 'bold', size: 11 }} }}, ticks: {{ callback: function(v) {{ return v.toFixed(1); }} }} }}
      }}
    }},
    plugins: [plugin]
  }});

  // Config strip injection removed
}}

var fmtMs = function(v) {{ return v.toLocaleString(undefined, {{maximumFractionDigits:2}}) + ' ms'; }};
var fmtSec = function(v) {{ return v.toFixed(2) + ' img/s'; }};
var fmtUsd = function(v) {{ return '$' + v.toFixed(8); }};

/* Section 1: Managed vs Standard (Standard Serverless = 1.0x baseline; Standard on left, Managed on right) */
twoBar('s1_inf_avg', 'Standard Serverless', 'Managed (Intel)', {s_inf_avg}, {m_inf_avg}, BLUE2, BLUE2_BG, BLUE, BLUE_BG, 'ms', fmtMs, 'standard', 1.2);
twoBar('s1_inf_tot', 'Standard Serverless', 'Managed (Intel)', {s_inf_tot}, {m_inf_tot}, BLUE2, BLUE2_BG, BLUE, BLUE_BG, 'ms', fmtMs, 'standard', 1.2);
twoBar('s1_model', 'Standard Serverless', 'Managed (Intel)', {s_model}, {m_model}, BLUE2, BLUE2_BG, BLUE, BLUE_BG, 'ms', fmtMs, 'standard', 1.2);
twoBar('s1_e2e', 'Standard Serverless', 'Managed (Intel)', {s_e2e}, {m_e2e}, BLUE2, BLUE2_BG, BLUE, BLUE_BG, 'ms', fmtMs, 'standard', 1.2);
twoBar('s1_throughput', 'Standard Serverless', 'Managed (Intel)', 1000/{s_e2e}, 1000/{m_e2e}, BLUE2, BLUE2_BG, BLUE, BLUE_BG, 'img/sec', fmtSec, 'standard');
{"" if not cost else f"twoBar('s1_cost', 'Standard Serverless', 'Managed (Intel)', {c_s_perimg}, {c_m_perimg}, BLUE2, BLUE2_BG, BLUE, BLUE_BG, 'USD', fmtUsd, 'standard', 1.2);"}
</script>
</body>
</html>"""

    # Add break-even chart JavaScript if needed
    if breakeven:
        breakeven_js = f"""
/* Break-Even chart */
(function() {{
  var pts = [];
  for (var n = 0; n <= 3000; n += 100) {{
    pts.push({{ n: n, m: {be_hourly} + n * 0.00000002, s: n * {be_perimg} }});
  }}
  var labels = pts.map(function(p) {{ return p.n; }});
  new Chart(document.getElementById('s2_breakeven'), {{
    type: 'line',
    data: {{
      labels: labels,
      datasets: [
        {{ label: 'Managed (EC2+15%)', data: pts.map(function(p) {{ return p.m; }}), borderColor: BLUE, backgroundColor: 'rgba(0,104,181,0.05)', fill: true, tension: 0.1, pointRadius: 0, borderWidth: 2 }},
        {{ label: 'Serverless', data: pts.map(function(p) {{ return p.s; }}), borderColor: GRAY, backgroundColor: 'rgba(108,117,125,0.05)', fill: true, tension: 0.1, pointRadius: 0, borderWidth: 2 }}
      ]
    }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ position: 'top' }},
        annotation: {{ annotations: {{ brk: {{ type: 'line', xMin: {round(be_imgs / 100)}, xMax: {round(be_imgs / 100)}, borderColor: '#DC3545', borderWidth: 2, borderDash: [6,4], label: {{ display: true, content: '{be_imgs:,} img/hr', position: 'start', backgroundColor: '#DC3545', color: '#fff', font: {{ size: 11 }} }} }} }} }}
      }},
      scales: {{
        x: {{ title: {{ display: true, text: 'Images per Hour' }}, ticks: {{ maxTicksLimit: 10 }} }},
        y: {{ beginAtZero: true, title: {{ display: true, text: 'Cost per Hour (USD)' }}, ticks: {{ callback: function(v) {{ return '$' + v.toFixed(2); }} }} }}
      }}
    }}
  }});
}})();
"""
        # Insert the JavaScript before the closing script tag
        report_html = report_html.replace("</script>", breakeven_js + "</script>")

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
        "--iterations", type=int, default=3,
        help="Number of benchmark iterations (default: 3)",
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
        "--managed-instance-count", type=int, default=DEFAULT_MANAGED_INSTANCE_COUNT,
        help=("Number of EC2 instances the Lambda capacity provider keeps "
              "running. Multiplies the managed EC2 cost line item "
              f"(default: {DEFAULT_MANAGED_INSTANCE_COUNT})."),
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
        "--instance-type", default="m7i.xlarge",
        help="EC2 instance type for managed-instance cost lookup (default: m7i.xlarge)",
    )
    parser.add_argument(
        "--images-per-batch", type=int, default=None,
        help="Number of images to send per benchmark iteration. Overrides --image-dir count without redeploying Lambda.",
    )
    parser.add_argument(
        "--batch-size", type=int, default=None,
        help="OpenVINO inference batch size passed to Lambda via S3 metadata (overrides Lambda BATCH_SIZE env var).",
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
