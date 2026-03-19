#!/usr/bin/env python3
"""
Benchmark: RAISR Video Super Resolution — Triple Comparison.

Uploads test videos to the managed/, amd/, and standard/ prefixes in the S3
input bucket, waits for each Lambda to produce results, then generates:
  1. Intel Managed Instance vs Standard Serverless (cost & performance)
  2. Intel Managed Instance vs AMD Managed Instance (competitive head-to-head)

Uses the Intel Video Super Resolution Library (RAISR) FFmpeg plugin for
2x upscaling with Intel AVX-512 / AVX-512FP16 acceleration.

Usage:
    python benchmark.py \\
        --input-bucket  <bucket-name> \\
        --output-bucket <bucket-name> \\
        [--iterations 3] [--warmup] [--timeout 900]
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
DEFAULT_SERVERLESS_GB_SECOND_RATE = 0.0000166667   # us-east-1 x86
DEFAULT_SERVERLESS_REQUEST_RATE   = 0.20 / 1_000_000
DEFAULT_MANAGED_HOURLY_RATE = 0.178      # EC2 c7i.xlarge on-demand us-east-1
DEFAULT_AMD_MANAGED_HOURLY_RATE = 0.1530 # EC2 c7a.xlarge on-demand us-east-1
MANAGED_INSTANCE_MGMT_FEE_PCT = 0.15


def fetch_live_pricing(region="us-east-1", instance_type="c7i.xlarge",
                       amd_instance_type="c7a.xlarge"):
    """Query the AWS Pricing API for current Lambda and EC2 rates."""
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

    # Lambda GB-second rate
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

    # Lambda request rate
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

    # EC2 on-demand hourly rates (Intel + AMD)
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

    rates.setdefault("serverless_gb_sec_rate", DEFAULT_SERVERLESS_GB_SECOND_RATE)
    rates.setdefault("serverless_req_rate", DEFAULT_SERVERLESS_REQUEST_RATE)
    rates.setdefault("managed_hourly_rate", DEFAULT_MANAGED_HOURLY_RATE)
    rates.setdefault("amd_hourly_rate", DEFAULT_AMD_MANAGED_HOURLY_RATE)
    return rates


def estimate_costs(managed_results, standard_results,
                   serverless_gb_sec_rate=DEFAULT_SERVERLESS_GB_SECOND_RATE,
                   serverless_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                   managed_hourly_rate=DEFAULT_MANAGED_HOURLY_RATE,
                   managed_request_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                   mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT):
    """Return cost estimates for both execution modes."""
    def _lambda_cost(results):
        total_gb_sec = 0.0
        for r in results:
            dur_sec = r["timing_ms"].get("total", 0) / 1000.0
            mem_gb = r.get("lambda_memory_mb", 10240) / 1024.0
            total_gb_sec += dur_sec * mem_gb
        return total_gb_sec

    # Serverless
    s_gb_sec = _lambda_cost(standard_results)
    s_compute = s_gb_sec * serverless_gb_sec_rate
    s_requests = len(standard_results) * serverless_req_rate
    s_total = s_compute + s_requests

    # Managed
    m_total_sec = sum(r["timing_ms"].get("total", 0) / 1000.0 for r in managed_results)
    m_instance_cost = m_total_sec * (managed_hourly_rate / 3600.0)
    m_mgmt_fee = m_instance_cost * mgmt_fee_pct
    m_requests = len(managed_results) * managed_request_rate
    m_total = m_instance_cost + m_mgmt_fee + m_requests

    per_video_s = s_total / max(len(standard_results), 1)
    per_video_m = m_total / max(len(managed_results), 1)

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
        "per_video_serverless": per_video_s,
        "per_video_managed": per_video_m,
        "savings_pct": round((1 - m_total / s_total) * 100, 1) if s_total > 0 else 0,
    }


def estimate_competitive_costs(intel_results, amd_results,
                               intel_hourly=DEFAULT_MANAGED_HOURLY_RATE,
                               amd_hourly=DEFAULT_AMD_MANAGED_HOURLY_RATE,
                               req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                               mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT):
    """Return cost comparison for Intel managed vs AMD managed."""
    def _managed_cost(results, hourly_rate):
        total_sec = sum(r["timing_ms"].get("total", 0) / 1000.0 for r in results)
        inst_cost = total_sec * (hourly_rate / 3600.0)
        mgmt_fee = inst_cost * mgmt_fee_pct
        requests = len(results) * req_rate
        total = inst_cost + mgmt_fee + requests
        return {
            "total": total, "instance_cost": inst_cost, "mgmt_fee": mgmt_fee,
            "request_cost": requests, "compute_seconds": total_sec,
            "per_video": total / max(len(results), 1),
        }

    ic = _managed_cost(intel_results, intel_hourly)
    ac = _managed_cost(amd_results, amd_hourly)

    return {
        "intel_total": ic["total"], "intel_instance_cost": ic["instance_cost"],
        "intel_mgmt_fee": ic["mgmt_fee"], "intel_request_cost": ic["request_cost"],
        "intel_compute_seconds": ic["compute_seconds"], "intel_per_video": ic["per_video"],
        "intel_hourly": intel_hourly,
        "amd_total": ac["total"], "amd_instance_cost": ac["instance_cost"],
        "amd_mgmt_fee": ac["mgmt_fee"], "amd_request_cost": ac["request_cost"],
        "amd_compute_seconds": ac["compute_seconds"], "amd_per_video": ac["per_video"],
        "amd_hourly": amd_hourly,
        "intel_savings_pct": round((1 - ic["total"] / ac["total"]) * 100, 1) if ac["total"] > 0 else 0,
    }


def compute_breakeven(managed_results, standard_results,
                      managed_hourly_rate=DEFAULT_MANAGED_HOURLY_RATE,
                      serverless_gb_sec_rate=DEFAULT_SERVERLESS_GB_SECOND_RATE,
                      serverless_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                      managed_req_rate=DEFAULT_SERVERLESS_REQUEST_RATE,
                      mgmt_fee_pct=MANAGED_INSTANCE_MGMT_FEE_PCT):
    """Compute break-even throughput where managed becomes cheaper."""
    avg_s_sec = (sum(r["timing_ms"].get("total", 0) for r in standard_results)
                 / max(len(standard_results), 1)) / 1000.0
    mem_gb = (standard_results[0].get("lambda_memory_mb", 10240) / 1024.0
              if standard_results else 10.0)

    managed_fixed_hourly = managed_hourly_rate * (1 + mgmt_fee_pct)
    serverless_per_video = avg_s_sec * mem_gb * serverless_gb_sec_rate + serverless_req_rate
    denominator = serverless_per_video - managed_req_rate
    breakeven = int(managed_fixed_hourly / denominator) if denominator > 0 else 0

    max_n = max(breakeven * 3, 500)
    step = max(max_n // 50, 10)
    points = []
    for n in range(0, max_n + step, step):
        m_cost = managed_fixed_hourly + n * managed_req_rate
        s_cost = n * serverless_per_video
        points.append({"n": n, "managed": round(m_cost, 6), "serverless": round(s_cost, 6)})

    return {
        "breakeven_videos_per_hour": breakeven,
        "managed_fixed_hourly": round(managed_fixed_hourly, 6),
        "serverless_per_video": serverless_per_video,
        "curve_points": points,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def upload_video(bucket, prefix, video_path, run_id):
    """Upload test video to S3 under the given prefix."""
    ext = os.path.splitext(video_path)[1]
    basename = os.path.splitext(os.path.basename(video_path))[0]
    key = f"{prefix}{basename}_{run_id}{ext}"
    s3.upload_file(video_path, bucket, key)
    return key


def wait_for_result(bucket, result_key, timeout=900):
    """Poll for result JSON in the output bucket."""
    deadline = time.time() + timeout
    consecutive_errors = 0
    while time.time() < deadline:
        try:
            response = s3.get_object(Bucket=bucket, Key=result_key)
            return json.loads(response["Body"].read().decode("utf-8"))
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "NoSuchKey":
                consecutive_errors = 0
                time.sleep(5)
            else:
                consecutive_errors += 1
                if consecutive_errors > 10:
                    raise
                time.sleep(10)
        except Exception:
            consecutive_errors += 1
            if consecutive_errors > 10:
                raise
            time.sleep(10)
    raise TimeoutError(f"Timeout waiting for s3://{bucket}/{result_key}")


def collect_video_paths(args):
    """Return a list of video file paths."""
    if args.video_path:
        return [args.video_path]
    patterns = ("*.mp4", "*.mkv", "*.avi", "*.mov", "*.ts", "*.webm")
    paths = []
    for pat in patterns:
        paths.extend(glob.glob(os.path.join(args.video_dir, pat)))
    paths.sort()
    if not paths:
        print(f"Error: No videos found in {args.video_dir}")
        sys.exit(1)
    return paths


def upload_batch(bucket, prefix, video_paths, run_id, max_workers=8):
    """Upload multiple videos concurrently."""
    uploaded = []
    failed = []

    def _upload(vid_path):
        basename = os.path.splitext(os.path.basename(vid_path))[0]
        ext = os.path.splitext(vid_path)[1]
        key = f"{prefix}{basename}_{run_id}{ext}"
        s3.upload_file(vid_path, bucket, key)
        return (basename, key)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_upload, p): p for p in video_paths}
        for fut in as_completed(futures):
            try:
                uploaded.append(fut.result())
            except Exception as exc:
                failed.append((futures[fut], str(exc)))
    if failed:
        print(f"  Warning: {len(failed)} uploads failed")
    return uploaded


def wait_for_results_batch(bucket, result_keys, timeout=900, max_workers=8):
    """Poll for multiple result JSONs concurrently."""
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


# ---------------------------------------------------------------------------
# Benchmark
# ---------------------------------------------------------------------------

def run_benchmark(args):
    """Execute benchmark iterations and print comparison."""
    video_paths = collect_video_paths(args)
    batch_size = len(video_paths)
    is_batch = batch_size > 1

    if is_batch:
        print(f"Batch mode: {batch_size} videos per iteration")
    print()

    active_modes = set(args.modes)
    ALL_MODES = [
        ("managed/",  "Managed ", "managed"),
        ("amd/",      "AMD     ", "amd"),
        ("standard/", "Standard", "standard"),
    ]
    active_mode_list = [(p, l, m) for p, l, m in ALL_MODES if m in active_modes]

    # Warmup
    if args.warmup:
        print("Running warmup invocations (results excluded from benchmark)...")
        warmup_id = str(uuid.uuid4())[:8]
        warmup_video = video_paths[0]
        for prefix, label, mode in active_mode_list:
            upload_video(args.input_bucket, prefix, warmup_video, f"warmup_{warmup_id}")
            basename = os.path.splitext(os.path.basename(warmup_video))[0]
            result_key = f"results/{mode}/{basename}_warmup_{warmup_id}_result.json"
            try:
                wait_for_result(args.output_bucket, result_key, timeout=300)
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
        print(f"Iteration {i + 1}/{args.iterations} (run_id={run_id}, videos={batch_size})...")

        if is_batch:
            t0 = time.time()
            batch_uploads = {}
            for prefix, _label, mode in active_mode_list:
                batch_uploads[mode] = upload_batch(args.input_bucket, prefix, video_paths, run_id)
            upload_time = time.time() - t0
            print(f"  Uploaded {batch_size * len(active_mode_list)} videos in {upload_time:.1f}s")

            mode_keys = {}
            for _prefix, _label, mode in active_mode_list:
                mode_keys[mode] = [
                    f"results/{mode}/{basename}_{run_id}_result.json"
                    for basename, _ in batch_uploads[mode]
                ]

            stores = {"managed": (managed_results, managed_wall_times),
                      "amd": (amd_results, amd_wall_times),
                      "standard": (standard_results, standard_wall_times)}

            for _prefix, label, mode in active_mode_list:
                keys = mode_keys[mode]
                store, wall_store = stores[mode]
                t_start = time.time()
                results, timed_out = wait_for_results_batch(
                    args.output_bucket, keys, timeout=args.timeout
                )
                wall_s = time.time() - t_start
                # Separate successful results from error results
                ok_results = [r for r in results if r.get("status") != "error"]
                err_results = [r for r in results if r.get("status") == "error"]
                wall_store.append(wall_s)
                store.extend(ok_results)
                if ok_results:
                    proc_times = [r["timing_ms"].get("processing", 0) for r in ok_results]
                    totals = [r["timing_ms"].get("total", 0) for r in ok_results]
                    speeds = [r.get("performance", {}).get("speed_ratio", 0) for r in ok_results]
                    print(
                        f"  {label}: {len(ok_results)}/{batch_size} ok  "
                        f"processing_avg={sum(proc_times)/len(proc_times):.0f}ms  "
                        f"total_avg={sum(totals)/len(totals):.0f}ms  "
                        f"speed_avg={sum(speeds)/len(speeds):.2f}x  "
                        f"wall={wall_s:.1f}s"
                    )
                if err_results:
                    err_msg = err_results[0].get("error", "unknown")[:80]
                    print(f"  {label}: {len(err_results)}/{batch_size} ERROR — {err_msg}")
                if timed_out:
                    print(f"  {label}: {len(timed_out)} TIMEOUTS")
        else:
            stores = {"managed": (managed_results, managed_wall_times),
                      "amd": (amd_results, amd_wall_times),
                      "standard": (standard_results, standard_wall_times)}
            for prefix, label, mode in active_mode_list:
                store, wall_store = stores[mode]
                upload_video(args.input_bucket, prefix, video_paths[0], run_id)
                basename = os.path.splitext(os.path.basename(video_paths[0]))[0]
                result_key = f"results/{mode}/{basename}_{run_id}_result.json"
                try:
                    t_start = time.time()
                    result = wait_for_result(args.output_bucket, result_key, timeout=args.timeout)
                    wall_s = time.time() - t_start
                    if result.get("status") == "error":
                        print(f"  {label}: ERROR — {result.get('error', 'unknown')[:100]}")
                        continue
                    wall_store.append(wall_s)
                    store.append(result)
                    proc = result["timing_ms"].get("processing", 0)
                    total = result["timing_ms"].get("total", 0)
                    speed = result.get("performance", {}).get("speed_ratio", 0)
                    print(f"  {label}: processing={proc:.0f}ms  total={total:.0f}ms  speed={speed:.2f}x  wall={wall_s:.1f}s")
                except TimeoutError:
                    print(f"  {label}: TIMEOUT")

    # Cost estimation
    gb_sec_rate = DEFAULT_SERVERLESS_GB_SECOND_RATE
    req_rate = DEFAULT_SERVERLESS_REQUEST_RATE
    hourly_rate = DEFAULT_MANAGED_HOURLY_RATE
    amd_hourly_rate = DEFAULT_AMD_MANAGED_HOURLY_RATE
    pricing_source = "hardcoded defaults"

    if not args.no_live_pricing:
        region = s3.meta.region_name or "us-east-1"
        print(f"\nFetching live pricing from AWS Pricing API (region: {region}) ...")
        live = fetch_live_pricing(region=region)
        if live:
            gb_sec_rate = live["serverless_gb_sec_rate"]
            req_rate = live["serverless_req_rate"]
            hourly_rate = live["managed_hourly_rate"]
            amd_hourly_rate = live["amd_hourly_rate"]
            pricing_source = "AWS Pricing API (live)"
            print(f"  Lambda GB-second        : ${gb_sec_rate}")
            print(f"  Lambda request          : ${req_rate}")
            print(f"  EC2 c7i.xlarge hourly   : ${hourly_rate}")
            print(f"  EC2 c7a.xlarge hourly   : ${amd_hourly_rate}")
        else:
            print("  Falling back to hardcoded defaults.")

    cost = estimate_costs(
        managed_results, standard_results,
        serverless_gb_sec_rate=gb_sec_rate,
        serverless_req_rate=req_rate,
        managed_hourly_rate=hourly_rate,
    )
    cost["pricing_source"] = pricing_source

    breakeven = compute_breakeven(
        managed_results, standard_results,
        managed_hourly_rate=hourly_rate,
        serverless_gb_sec_rate=gb_sec_rate,
        serverless_req_rate=req_rate,
    )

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
        competitive_cost=competitive_cost,
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_results(managed, standard, amd_results=None, batch_size=1,
                  managed_wall_times=None, standard_wall_times=None,
                  amd_wall_times=None, cost=None, breakeven=None,
                  competitive_cost=None):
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

    def avg_perf(results, key):
        vals = [r.get("performance", {}).get(key, 0) for r in results]
        return sum(vals) / len(vals) if vals else 0

    def total_sum(results, key):
        return sum(r["timing_ms"].get(key, 0) for r in results)

    timing_metrics = [
        ("Processing (RAISR+encode)", "processing"),
        ("Download",                  "download"),
        ("Upload (video)",            "upload_video"),
        ("Probe (input)",             "probe_input"),
        ("Probe (output)",            "probe_output"),
        ("Total",                     "total"),
    ]

    w = 78
    print(f"\n{'=' * w}")
    print("  COMPARISON 1: Intel Managed Instance vs Standard Serverless")
    print(f"  Results: managed={len(managed)}, standard={len(standard)}")
    if batch_size > 1:
        print(f"  Batch size: {batch_size} videos per iteration")

    raisr_cfg = managed[0].get("raisr_config", {})
    m_cpu = managed[0].get("cpu_model", "N/A")
    s_cpu = standard[0].get("cpu_model", "N/A")
    print(f"  RAISR: threads={raisr_cfg.get('thread_count', '?')}, "
          f"passes={raisr_cfg.get('passes', '?')}, "
          f"filters={raisr_cfg.get('filter_folder', '?')}")
    print(f"  Codec: {raisr_cfg.get('video_codec', '?')} CRF {raisr_cfg.get('crf_quality', '?')}")
    print(f"  CPU (managed):  {m_cpu}")
    print(f"  CPU (standard): {s_cpu}")
    print(f"{'=' * w}")

    # Per-video averages
    print(f"\n  Per-Video Averages:")
    print(f"  {'Metric':<30} {'Managed (ms)':>14} {'Standard (ms)':>14} {'Speedup':>10}")
    print(f"  {'-' * 30} {'-' * 14} {'-' * 14} {'-' * 10}")

    for label, key in timing_metrics:
        m = avg(managed, key)
        s = avg(standard, key)
        speedup = s / m if m > 0 else float("inf")
        print(f"  {label:<30} {m:>14.0f} {s:>14.0f} {speedup:>9.2f}x")

    # Performance metrics
    m_speed = avg_perf(managed, "speed_ratio")
    s_speed = avg_perf(standard, "speed_ratio")
    m_fps = avg_perf(managed, "fps_throughput")
    s_fps = avg_perf(standard, "fps_throughput")
    print(f"  {'-' * 30} {'-' * 14} {'-' * 14} {'-' * 10}")
    print(f"  {'Speed ratio (video/wall)':>30} {m_speed:>14.2f}x {s_speed:>14.2f}x")
    print(f"  {'FPS throughput':>30} {m_fps:>14.1f} {s_fps:>14.1f}")

    # Aggregate totals
    print(f"\n  Aggregate Totals:")
    print(f"  {'Metric':<35} {'Managed':>14} {'Standard':>14} {'Speedup':>10}")
    print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")

    m_total_ms = total_sum(managed, "total")
    s_total_ms = total_sum(standard, "total")
    speedup = s_total_ms / m_total_ms if m_total_ms > 0 else float("inf")
    print(f"  {'Sum of Lambda processing (ms)':<35} {m_total_ms:>14.0f} {s_total_ms:>14.0f} {speedup:>9.2f}x")

    m_proc_ms = total_sum(managed, "processing")
    s_proc_ms = total_sum(standard, "processing")
    speedup = s_proc_ms / m_proc_ms if m_proc_ms > 0 else float("inf")
    print(f"  {'Sum of RAISR processing (ms)':<35} {m_proc_ms:>14.0f} {s_proc_ms:>14.0f} {speedup:>9.2f}x")
    print(f"  {'Videos processed':<35} {len(managed):>14} {len(standard):>14}")

    if managed_wall_times and standard_wall_times:
        m_wall = sum(managed_wall_times)
        s_wall = sum(standard_wall_times)
        speedup = s_wall / m_wall if m_wall > 0 else float("inf")
        print(f"  {'Wall-clock total (s)':<35} {m_wall:>14.1f} {s_wall:>14.1f} {speedup:>9.2f}x")
    print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")

    # Cost
    if cost:
        source_label = cost.get("pricing_source", "hardcoded defaults")
        print(f"\n  Estimated Compute Cost (USD)  [rates: {source_label}]")
        print(f"  {'Metric':<35} {'Managed':>14} {'Standard':>14} {'Savings':>10}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")
        print(f"  {'Total cost':<35} ${cost['managed_total']:>13.6f} ${cost['serverless_total']:>13.6f} {cost['savings_pct']:>8.1f}%")
        print(f"  {'Cost per video':<35} ${cost['per_video_managed']:>13.8f} ${cost['per_video_serverless']:>13.8f}")
        print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 10}")

    if breakeven:
        be = breakeven["breakeven_videos_per_hour"]
        print(f"\n  Break-Even Analysis:")
        print(f"  {'-' * 75}")
        print(f"  Break-even throughput: {be:,} videos/hour")
        print(f"  Below {be:,} videos/hr → serverless is cheaper")
        print(f"  Above {be:,} videos/hr → managed is cheaper")
        print(f"  {'-' * 75}")

    # Competitive: Intel vs AMD
    if amd_results:
        a_cpu = amd_results[0].get("cpu_model", "N/A")
        print(f"\n{'=' * w}")
        print("  COMPARISON 2: Intel Managed vs AMD Managed (Competitive)")
        print(f"  Results: intel={len(managed)}, amd={len(amd_results)}")
        print(f"  CPU (Intel): {m_cpu}")
        print(f"  CPU (AMD):   {a_cpu}")
        print(f"{'=' * w}")

        print(f"\n  Per-Video Averages:")
        print(f"  {'Metric':<30} {'Intel (ms)':>14} {'AMD (ms)':>14} {'Intel Adv':>10}")
        print(f"  {'-' * 30} {'-' * 14} {'-' * 14} {'-' * 10}")
        for label, key in timing_metrics:
            m = avg(managed, key)
            a = avg(amd_results, key)
            speedup_val = a / m if m > 0 else float("inf")
            print(f"  {label:<30} {m:>14.0f} {a:>14.0f} {speedup_val:>9.2f}x")
        print(f"  {'-' * 30} {'-' * 14} {'-' * 14} {'-' * 10}")

        if competitive_cost:
            cc = competitive_cost
            print(f"\n  Cost ({cc.get('pricing_source', '?')}):")
            print(f"  {'Metric':<35} {'Intel':>14} {'AMD':>14} {'Intel Saves':>12}")
            print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 12}")
            print(f"  {'Total cost':<35} ${cc['intel_total']:>13.6f} ${cc['amd_total']:>13.6f} {cc['intel_savings_pct']:>10.1f}%")
            print(f"  {'Cost per video':<35} ${cc['intel_per_video']:>13.8f} ${cc['amd_per_video']:>13.8f}")
            print(f"  {'-' * 35} {'-' * 14} {'-' * 14} {'-' * 12}")

    print(f"\n{'=' * w}")


# ---------------------------------------------------------------------------
# HTML Report
# ---------------------------------------------------------------------------

def generate_html_report(managed, standard, amd_results=None, batch_size=1,
                         iterations=3, managed_wall_times=None,
                         standard_wall_times=None, amd_wall_times=None,
                         report_path="benchmark_report.html", cost=None,
                         breakeven=None, competitive_cost=None):
    """Generate an HTML report with Chart.js visualisations."""
    if not managed or not standard:
        return

    managed_wall_times = managed_wall_times or []
    standard_wall_times = standard_wall_times or []
    amd_wall_times = amd_wall_times or []
    amd_results = amd_results or []
    cost = cost or {}
    competitive_cost = competitive_cost or {}
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    raisr_cfg = managed[0].get("raisr_config", {})
    m_cpu = managed[0].get("cpu_model", "N/A")
    s_cpu = standard[0].get("cpu_model", "N/A")
    a_cpu = amd_results[0].get("cpu_model", "N/A") if amd_results else "N/A"

    def _avg(results, key):
        vals = [r["timing_ms"].get(key, 0) for r in results]
        return round(sum(vals) / len(vals), 2) if vals else 0

    def _avg_perf(results, key):
        vals = [r.get("performance", {}).get(key, 0) for r in results]
        return round(sum(vals) / len(vals), 2) if vals else 0

    def _safe_speedup(a, b):
        return round(b / a, 2) if a > 0 else 0

    bar_metrics = [
        ("Processing", "processing"),
        ("Download", "download"),
        ("Upload Video", "upload_video"),
        ("Probe Input", "probe_input"),
        ("Probe Output", "probe_output"),
        ("Total", "total"),
    ]

    bar_labels = json.dumps([m[0] for m in bar_metrics])
    bar_managed = json.dumps([_avg(managed, m[1]) for m in bar_metrics])
    bar_standard = json.dumps([_avg(standard, m[1]) for m in bar_metrics])
    bar_amd = json.dumps([_avg(amd_results, m[1]) for m in bar_metrics]) if amd_results else "[]"

    speedups = [_safe_speedup(_avg(managed, k), _avg(standard, k)) for _, k in bar_metrics]
    speedup_labels = [m[0] for m in bar_metrics]

    wall_iter_labels = json.dumps([f"Iter {i+1}" for i in range(len(managed_wall_times))])
    wall_managed = json.dumps([round(t, 2) for t in managed_wall_times])
    wall_standard = json.dumps([round(t, 2) for t in standard_wall_times])
    wall_amd = json.dumps([round(t, 2) for t in amd_wall_times])

    m_wall_total = round(sum(managed_wall_times), 1) if managed_wall_times else 0
    s_wall_total = round(sum(standard_wall_times), 1) if standard_wall_times else 0

    # Break-even chart data
    be_chart_data = ""
    if breakeven and breakeven.get("curve_points"):
        pts = breakeven["curve_points"]
        be_labels = json.dumps([p["n"] for p in pts])
        be_managed = json.dumps([p["managed"] for p in pts])
        be_serverless = json.dumps([p["serverless"] for p in pts])
        be_chart_data = f"""
    // Break-even chart
    new Chart(document.getElementById("chartBreakeven"), {{
      type: "line",
      data: {{
        labels: {be_labels},
        datasets: [
          {{ label: "Managed (EC2+15%+requests)", data: {be_managed}, borderColor: MANAGED_COLOR, fill: false, tension: 0.1 }},
          {{ label: "Serverless (GB-sec+requests)", data: {be_serverless}, borderColor: STANDARD_COLOR, fill: false, tension: 0.1 }},
        ]
      }},
      options: {{
        responsive: true,
        plugins: {{ legend: {{ position: "top" }}, title: {{ display: true, text: "Break-Even: Cost vs Throughput" }} }},
        scales: {{
          x: {{ title: {{ display: true, text: "Videos per Hour" }} }},
          y: {{ title: {{ display: true, text: "Cost (USD)" }}, beginAtZero: true }}
        }}
      }}
    }});"""

    report_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>RAISR Video Super Resolution Benchmark — Intel vs AMD vs Standard Lambda</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<style>
  :root {{
    --intel-blue: #0068B5; --amd-red: #ED1C24; --standard-gray: #6C757D;
    --bg: #F8F9FA; --card-bg: #FFFFFF; --text: #212529; --text-muted: #6C757D;
    --green: #28A745; --border: #DEE2E6;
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
  .card h3 {{ font-size: 0.85rem; text-transform: uppercase; color: var(--text-muted); margin-bottom: 8px; }}
  .card .value {{ font-size: 2rem; font-weight: 700; }}
  .card .sub {{ font-size: 0.85rem; color: var(--text-muted); margin-top: 4px; }}
  .speedup {{ color: var(--green); font-weight: 600; }}
  .chart-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 24px; margin-bottom: 24px; }}
  .chart-card h2 {{ font-size: 1.15rem; margin-bottom: 4px; }}
  .chart-wrap {{ position: relative; width: 100%; max-height: 400px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
  th, td {{ padding: 10px 14px; text-align: right; border-bottom: 1px solid var(--border); font-size: 0.9rem; }}
  th {{ background: var(--bg); font-weight: 600; text-align: right; }}
  th:first-child, td:first-child {{ text-align: left; }}
  .insight {{ background: #E8F5E9; border-left: 4px solid var(--green); padding: 16px 20px; border-radius: 0 8px 8px 0; margin-bottom: 24px; }}
  .insight h3 {{ color: var(--green); margin-bottom: 8px; }}
  .insight ul {{ margin-left: 20px; }}
  footer {{ text-align: center; color: var(--text-muted); font-size: 0.8rem; padding: 24px 0; border-top: 1px solid var(--border); margin-top: 32px; }}
</style>
</head>
<body>
<header>
  <div class="container">
    <h1>RAISR Video Super Resolution Benchmark</h1>
    <p>Intel Managed vs Standard Serverless + Intel vs AMD Competitive &mdash; {html.escape(timestamp)}</p>
    <p style="opacity:0.75;font-size:0.9rem">RAISR threads={raisr_cfg.get('thread_count','?')} | passes={raisr_cfg.get('passes','?')} | filters={html.escape(str(raisr_cfg.get('filter_folder','?')))} | codec={raisr_cfg.get('video_codec','?')} CRF {raisr_cfg.get('crf_quality','?')}</p>
  </div>
</header>

<div class="container">

<div class="grid">
  <div class="card">
    <h3>Videos Processed</h3>
    <div class="value">{len(managed) + len(standard) + len(amd_results)}</div>
    <div class="sub">{len(managed)} managed &middot; {len(amd_results)} AMD &middot; {len(standard)} standard</div>
  </div>
  <div class="card">
    <h3>Processing Speedup</h3>
    <div class="value speedup">{_safe_speedup(_avg(managed, 'processing'), _avg(standard, 'processing'))}x</div>
    <div class="sub">RAISR processing: managed vs standard</div>
  </div>
  <div class="card">
    <h3>End-to-End Speedup</h3>
    <div class="value speedup">{_safe_speedup(_avg(managed, 'total'), _avg(standard, 'total'))}x</div>
    <div class="sub">Total per video: managed vs standard</div>
  </div>
  <div class="card">
    <h3>Avg Speed Ratio (Managed)</h3>
    <div class="value">{_avg_perf(managed, 'speed_ratio')}x</div>
    <div class="sub">Video duration / processing time ({_avg_perf(managed, 'fps_throughput')} fps)</div>
  </div>
  <div class="card">
    <h3>CPU (Managed)</h3>
    <div class="value" style="font-size:1rem;word-break:break-word">{html.escape(str(m_cpu))}</div>
  </div>
  <div class="card">
    <h3>CPU (Standard)</h3>
    <div class="value" style="font-size:1rem;word-break:break-word">{html.escape(str(s_cpu))}</div>
  </div>
</div>

<div class="insight">
  <h3>Key Insights</h3>
  <ul>
    <li>Intel Xeon 7i managed instances achieved <strong>{_safe_speedup(_avg(managed, 'processing'), _avg(standard, 'processing'))}x faster RAISR processing</strong> thanks to Intel AVX-512 / AVX-512FP16 acceleration.</li>
    <li>End-to-end per-video pipeline was <strong>{_safe_speedup(_avg(managed, 'total'), _avg(standard, 'total'))}x faster</strong> on managed instances.</li>
    <li>Managed instance averaged <strong>{_avg_perf(managed, 'speed_ratio')}x realtime</strong> speed ({_avg_perf(managed, 'fps_throughput')} fps throughput).</li>
    {f'<li>Estimated cost: <strong>${cost["managed_total"]:.6f}</strong> (managed) vs <strong>${cost["serverless_total"]:.6f}</strong> (serverless) &mdash; <strong>{cost["savings_pct"]}% savings</strong>.</li>' if cost.get("managed_total") else ''}
  </ul>
</div>

<!-- Charts -->
<div class="chart-card">
  <h2>Per-Video Average Timing Comparison</h2>
  <div class="chart-wrap"><canvas id="chartAvg"></canvas></div>
</div>

<div class="chart-card">
  <h2>Speedup Factor (Standard / Managed)</h2>
  <div class="chart-wrap"><canvas id="chartSpeedup"></canvas></div>
</div>

<div class="chart-card">
  <h2>Wall-Clock Time Per Iteration</h2>
  <div class="chart-wrap"><canvas id="chartWall"></canvas></div>
</div>

{"" if not breakeven else '<div class="chart-card"><h2>Break-Even Analysis</h2><div class="chart-wrap"><canvas id="chartBreakeven"></canvas></div></div>'}

</div>

<footer>
  <p>Generated by RAISR VSR Benchmark &mdash; Intel Video Super Resolution Library</p>
  <p>Reference: <a href="https://github.com/OpenVisualCloud/Video-Super-Resolution-Library">github.com/OpenVisualCloud/Video-Super-Resolution-Library</a></p>
</footer>

<script>
const MANAGED_COLOR = '#0068B5';
const STANDARD_COLOR = '#6C757D';
const AMD_COLOR = '#ED1C24';

// Chart 1: Per-video average timing
new Chart(document.getElementById("chartAvg"), {{
  type: "bar",
  data: {{
    labels: {bar_labels},
    datasets: [
      {{ label: "Intel Managed (c7i)", data: {bar_managed}, backgroundColor: MANAGED_COLOR }},
      {{ label: "Standard Serverless", data: {bar_standard}, backgroundColor: STANDARD_COLOR }},
      {"" if not amd_results else f'{{ label: "AMD Managed (c7a)", data: {bar_amd}, backgroundColor: AMD_COLOR }},'}
    ]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ position: "top" }} }},
    scales: {{ y: {{ beginAtZero: true, title: {{ display: true, text: "Milliseconds (lower is better)" }} }} }}
  }}
}});

// Chart 2: Speedup
new Chart(document.getElementById("chartSpeedup"), {{
  type: "bar",
  data: {{
    labels: {json.dumps(speedup_labels)},
    datasets: [
      {{ label: "Speedup (Standard / Managed)", data: {json.dumps(speedups)}, backgroundColor: '#28A745' }},
    ]
  }},
  options: {{
    responsive: true,
    indexAxis: "y",
    plugins: {{ legend: {{ display: false }} }},
    scales: {{ x: {{ beginAtZero: true, title: {{ display: true, text: "Speedup factor (higher is better)" }} }} }}
  }}
}});

// Chart 3: Wall-clock per iteration
new Chart(document.getElementById("chartWall"), {{
  type: "line",
  data: {{
    labels: {wall_iter_labels},
    datasets: [
      {{ label: "Intel Managed", data: {wall_managed}, borderColor: MANAGED_COLOR, fill: false, tension: 0.3 }},
      {{ label: "Standard Serverless", data: {wall_standard}, borderColor: STANDARD_COLOR, fill: false, tension: 0.3 }},
      {"" if not amd_results else f'{{ label: "AMD Managed", data: {wall_amd}, borderColor: AMD_COLOR, fill: false, tension: 0.3 }},'}
    ]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ position: "top" }} }},
    scales: {{ y: {{ beginAtZero: true, title: {{ display: true, text: "Seconds (lower is better)" }} }} }}
  }}
}});
{be_chart_data}
</script>
</body>
</html>"""

    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report_html)
    print(f"\nHTML report saved to: {os.path.abspath(report_path)}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="RAISR Video Super Resolution Benchmark")
    parser.add_argument("--input-bucket", required=True, help="S3 input bucket name")
    parser.add_argument("--output-bucket", required=True, help="S3 output bucket name")
    parser.add_argument("--video-path", help="Path to a single test video")
    parser.add_argument("--video-dir", default=os.path.join(os.path.dirname(__file__), "videos"),
                        help="Directory containing test videos (default: ./videos)")
    parser.add_argument("--iterations", type=int, default=3, help="Benchmark iterations")
    parser.add_argument("--timeout", type=int, default=900, help="Timeout per result (seconds)")
    parser.add_argument("--warmup", action="store_true", help="Run warmup invocations first")
    parser.add_argument("--no-live-pricing", action="store_true", help="Skip AWS Pricing API")
    parser.add_argument("--report", default="benchmark_report.html", help="HTML report path")
    parser.add_argument("--modes", nargs="+", default=["managed", "amd", "standard"],
                        choices=["managed", "amd", "standard"],
                        help="Which execution modes to benchmark (default: all three)")
    args = parser.parse_args()

    run_benchmark(args)


if __name__ == "__main__":
    main()
