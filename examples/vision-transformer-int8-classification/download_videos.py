#!/usr/bin/env python3
"""Download free stock/sample videos for local benchmark inputs.

Sources:
- Pexels public download endpoints (free stock footage)
- Samplelib public test clips as fallback

No API key is required.
"""

import argparse
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VIDEOS_DIR = os.path.join(BASE_DIR, "videos")
ATTRIBUTION_FILE = os.path.join(VIDEOS_DIR, "SOURCES.txt")

PEXELS_SEARCH_PAGES = [
    "https://www.pexels.com/search/videos/nature/",
    "https://www.pexels.com/search/videos/city/",
    "https://www.pexels.com/search/videos/technology/",
    "https://www.pexels.com/search/videos/wildlife/",
    "https://www.pexels.com/search/videos/ocean/",
]

SAMPLELIB_FALLBACK = [
    "https://samplelib.com/lib/preview/mp4/sample-5s.mp4",
    "https://samplelib.com/lib/preview/mp4/sample-10s.mp4",
    "https://samplelib.com/lib/preview/mp4/sample-15s.mp4",
    "https://samplelib.com/lib/preview/mp4/sample-20s.mp4",
    "https://samplelib.com/lib/preview/mp4/sample-30s.mp4",
]

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"


def _http_get(url: str, timeout: int = 45) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def discover_pexels_video_ids(max_ids: int = 120):
    """Scrape public Pexels search pages and collect candidate video IDs."""
    found = set()
    id_pattern = re.compile(r"/video/[^/]*-(\d+)/")

    for page in PEXELS_SEARCH_PAGES:
        try:
            html = _http_get(page, timeout=30).decode("utf-8", errors="ignore")
        except Exception:
            continue

        for m in id_pattern.findall(html):
            found.add(m)
            if len(found) >= max_ids:
                break
        if len(found) >= max_ids:
            break

    return list(found)


def download_url_to_file(url: str, out_path: str, retries: int = 3):
    """Download a URL to a local file and perform minimal MP4 validation."""
    for attempt in range(retries):
        try:
            data = _http_get(url, timeout=90)
            if len(data) < 64 * 1024:
                raise ValueError("download too small to be a useful video")

            # Quick MP4 sanity check.
            header = data[:128]
            if b"ftyp" not in header:
                raise ValueError("response does not look like MP4")

            with open(out_path, "wb") as f:
                f.write(data)
            return True, ""
        except Exception as exc:
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
            else:
                return False, str(exc)
    return False, "unknown error"


def pexels_download_url(video_id: str) -> str:
    return f"https://www.pexels.com/download/video/{video_id}/"


def main():
    parser = argparse.ArgumentParser(description="Download free stock/sample videos for benchmark inputs")
    parser.add_argument("--count", type=int, default=24, help="Target number of videos to download (default: 24)")
    args = parser.parse_args()

    os.makedirs(VIDEOS_DIR, exist_ok=True)

    existing = [
        p for p in os.listdir(VIDEOS_DIR)
        if p.lower().endswith((".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"))
    ]

    if len(existing) >= args.count:
        print(f"Already have {len(existing)} videos in {VIDEOS_DIR}; target is {args.count}.")
        return 0

    needed = args.count - len(existing)
    print(f"Discovering sources... need {needed} more videos")

    candidates = []
    ids = discover_pexels_video_ids(max_ids=max(args.count * 8, 120))
    random.shuffle(ids)

    for vid in ids:
        candidates.append((pexels_download_url(vid), f"pexels_{vid}.mp4", "Pexels"))

    for i, url in enumerate(SAMPLELIB_FALLBACK, start=1):
        candidates.append((url, f"samplelib_{i:02d}.mp4", "Samplelib"))

    downloaded = 0
    failures = []
    used_sources = []

    for url, filename, source in candidates:
        if downloaded >= needed:
            break

        out_path = os.path.join(VIDEOS_DIR, filename)
        if os.path.exists(out_path):
            continue

        ok, msg = download_url_to_file(url, out_path)
        if ok:
            downloaded += 1
            used_sources.append((filename, source))
            print(f"  [{downloaded}/{needed}] downloaded {filename} ({source})")
        else:
            failures.append((filename, source, msg))

    # Write/update attribution list.
    with open(ATTRIBUTION_FILE, "w", encoding="utf-8") as f:
        f.write("Video Sources for Benchmark Inputs\n")
        f.write("=================================\n\n")
        f.write("Primary source: Pexels public stock-video downloads\n")
        f.write("Fallback source: Samplelib public sample clips\n\n")
        f.write("Downloaded files:\n")
        for name, src in sorted(used_sources):
            f.write(f"- {name}: {src}\n")

    total_now = len([
        p for p in os.listdir(VIDEOS_DIR)
        if p.lower().endswith((".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"))
    ])

    print(f"\nDone. Downloaded {downloaded} new videos. Total in folder: {total_now}")

    if total_now < args.count:
        print("Warning: Could not reach requested count from current public sources.")
        print(f"Failed attempts: {len(failures)}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
