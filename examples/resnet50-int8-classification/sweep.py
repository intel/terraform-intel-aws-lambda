#!/usr/bin/env python3
"""
Batch-size sweep for the ResNet-50 v1.5 INT8 benchmark.

Runs benchmark.py once per batch size, passing --images-per-batch so each
test sends a different number of images per Lambda invocation.  The Lambda
itself does NOT need to be redeployed between runs — the sweep controls the
batch size purely via the benchmark script parameter.

Sweep sizes: 1, 2, 4, 8, 16, 32, 64, 128 images/batch
Iterations per sweep point: 3

Usage:
    python sweep.py \
        --input-bucket  <bucket-name> \
        --output-bucket <bucket-name> \
        [--image-dir ./images] \
        [--report-prefix benchmark_report_batch-sweep1] \
        [--warmup] \
        [--timeout 600] \
        [--no-live-pricing]
"""

import argparse
import subprocess
import sys
import time

BATCH_SIZES = [1, 2, 4, 8, 16, 32, 64, 128]
ITERATIONS = 3
IMAGES_PER_BATCH = 508  # fixed per iteration for comparable throughput



def run_sweep(args):
    base_cmd = [
        sys.executable, "benchmark.py",
        "--input-bucket",  args.input_bucket,
        "--output-bucket", args.output_bucket,
        "--image-dir",     args.image_dir,
        "--iterations",    str(ITERATIONS),
        "--timeout",       str(args.timeout),
    ]
    if args.warmup:
        base_cmd.append("--warmup")
    if args.no_live_pricing:
        base_cmd.append("--no-live-pricing")

    total = len(BATCH_SIZES)
    for idx, batch_size in enumerate(BATCH_SIZES, start=1):
        report = f"{args.report_prefix}_batch{batch_size}.html"
        cmd = base_cmd + [
            "--images-per-batch", str(IMAGES_PER_BATCH),
            "--batch-size",       str(batch_size),
            "--report",           report,
        ]

        print()
        print("=" * 72)
        print(f"  Sweep {idx}/{total}: batch_size={batch_size}  "
              f"report={report}")
        print("=" * 72)

        t0 = time.time()
        result = subprocess.run(cmd)
        elapsed = time.time() - t0

        if result.returncode != 0:
            print(f"\n  [sweep] WARNING: benchmark.py exited with code "
                  f"{result.returncode} for batch_size={batch_size}")
        else:
            print(f"\n  [sweep] batch_size={batch_size} completed in "
                  f"{elapsed:.1f}s  →  {report}")

    print()
    print("=" * 72)
    print("  Sweep complete.")
    print(f"  Reports: {args.report_prefix}_batch{{N}}.html  "
          f"for N in {BATCH_SIZES}")
    print("=" * 72)


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Batch-size sweep: runs benchmark.py for each batch size "
            "without redeploying Lambda."
        ),
    )
    parser.add_argument("--input-bucket",  required=True,
                        help="S3 input bucket name")
    parser.add_argument("--output-bucket", required=True,
                        help="S3 output bucket name")
    parser.add_argument("--image-dir", default="./images",
                        help="Directory of test images (default: ./images)")
    parser.add_argument(
        "--report-prefix", default="benchmark_report_batch-sweep1",
        help="Prefix for HTML report filenames "
             "(default: benchmark_report_batch-sweep1)",
    )
    parser.add_argument(
        "--warmup", action="store_true",
        help="Run warmup invocations before each sweep point",
    )
    parser.add_argument(
        "--timeout", type=int, default=600,
        help="Seconds to wait per result before timeout (default: 600)",
    )
    parser.add_argument(
        "--no-live-pricing", action="store_true",
        help="Disable live AWS Pricing API lookups",
    )

    args = parser.parse_args()
    run_sweep(args)


if __name__ == "__main__":
    main()
