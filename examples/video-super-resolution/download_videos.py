#!/usr/bin/env python3
"""
Generate synthetic test videos for RAISR video super resolution benchmarking.

Creates small SD-resolution test videos (480p) using FFmpeg's built-in test
sources.  This avoids external URL dependencies and licensing concerns while
producing representative inputs for the RAISR upscaling pipeline.

Requirements:
    - FFmpeg installed locally (available as 'ffmpeg' on PATH)

Usage:
    python download_videos.py [--count 10] [--duration 10] [--output-dir videos]
"""

import argparse
import os
import subprocess
import sys


def generate_test_video(output_path, duration=10, width=640, height=480, fps=30,
                        pattern="testsrc2"):
    """Generate a single synthetic test video using FFmpeg lavfi sources.

    Available patterns:
        testsrc   — classic SMPTE-style colour bars with counter
        testsrc2  — modern test pattern with gradients and fine detail
        mandelbrot — fractal zoom (good for testing fine detail preservation)
        life       — Game of Life cellular automaton
        color      — solid colour fill (minimal, fast)
    """
    # Some lavfi sources (mandelbrot, life, smptebars, color) don't accept
    # a 'duration' option — use -t on the command line instead.
    NO_DURATION_OPT = {"mandelbrot", "life", "smptebars", "color"}
    if pattern in NO_DURATION_OPT:
        lavfi_input = f"{pattern}=size={width}x{height}:rate={fps}"
    else:
        lavfi_input = f"{pattern}=duration={duration}:size={width}x{height}:rate={fps}"

    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", lavfi_input,
        "-t", str(duration),
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        output_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg failed: {result.stderr[-500:]}")
    return output_path


# Various test patterns for diversity — each exercises different aspects of
# the upscaling pipeline (edges, gradients, motion, fine detail).
TEST_PATTERNS = [
    ("testsrc2",   "Modern test pattern with gradients and fine detail"),
    ("testsrc",    "Classic SMPTE colour bars with frame counter"),
    ("mandelbrot", "Fractal zoom — tests fine detail preservation"),
    ("life",       "Game of Life — tests temporal consistency"),
    ("testsrc2",   "Test pattern variant (longer)"),
    ("smptebars",  "SMPTE colour bars — tests colour accuracy"),
    ("testsrc2",   "Test pattern variant 2"),
    ("mandelbrot", "Fractal zoom variant"),
    ("testsrc",    "Classic test pattern variant"),
    ("testsrc2",   "Test pattern variant 3"),
]


def main():
    parser = argparse.ArgumentParser(
        description="Generate synthetic test videos for VSR benchmarking."
    )
    parser.add_argument(
        "--count", type=int, default=10,
        help="Number of test videos to generate (default: 10)"
    )
    parser.add_argument(
        "--duration", type=int, default=10,
        help="Duration of each video in seconds (default: 10)"
    )
    parser.add_argument(
        "--output-dir", type=str, default=None,
        help="Output directory (default: videos/ next to this script)"
    )
    args = parser.parse_args()

    output_dir = args.output_dir or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "videos"
    )
    os.makedirs(output_dir, exist_ok=True)

    # Check ffmpeg is available
    try:
        subprocess.run(
            ["ffmpeg", "-version"], capture_output=True, check=True, timeout=10
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        print("Error: FFmpeg is not installed or not on PATH.")
        print("Install it with: sudo apt install ffmpeg  (or brew install ffmpeg)")
        return 1

    print(f"Generating {args.count} test videos ({args.duration}s each, 640x480 @ 30fps)")
    print(f"Output directory: {output_dir}")
    print()

    generated = 0
    for i in range(args.count):
        pattern, description = TEST_PATTERNS[i % len(TEST_PATTERNS)]
        filename = f"test_video_{i + 1:03d}_{pattern}.mp4"
        filepath = os.path.join(output_dir, filename)

        if os.path.exists(filepath):
            print(f"  [{i + 1}/{args.count}] Exists: {filename}")
            generated += 1
            continue

        try:
            generate_test_video(
                filepath,
                duration=args.duration,
                width=640,
                height=480,
                fps=30,
                pattern=pattern,
            )
            size_kb = os.path.getsize(filepath) / 1024
            print(f"  [{i + 1}/{args.count}] Generated: {filename} ({size_kb:.0f} KB) — {description}")
            generated += 1
        except Exception as exc:
            print(f"  [{i + 1}/{args.count}] FAILED: {filename} — {exc}")

    print(f"\nDone! Generated {generated}/{args.count} test videos in {output_dir}/")
    return 0 if generated == args.count else 1


if __name__ == "__main__":
    sys.exit(main())
