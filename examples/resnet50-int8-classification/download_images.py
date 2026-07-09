#!/usr/bin/env python3
"""
Download 500 free stock images from Lorem Picsum for DNN image classification benchmarking.
Images are sourced from picsum.photos (free, no API key required, Unsplash-sourced photos).
"""

import os
import sys
import time
import urllib.request
import urllib.error
import concurrent.futures

IMAGES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images")
NUM_IMAGES = 500
IMAGE_WIDTH = 640
IMAGE_HEIGHT = 480


def download_image(image_id):
    """Download a single image from Lorem Picsum by ID."""
    url = f"https://picsum.photos/id/{image_id}/{IMAGE_WIDTH}/{IMAGE_HEIGHT}.jpg"
    filepath = os.path.join(IMAGES_DIR, f"image_{image_id:04d}.jpg")

    if os.path.exists(filepath):
        return filepath, True

    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as response:
                data = response.read()
                if len(data) < 1000:
                    # Too small, likely an error page
                    raise ValueError("Response too small")
                with open(filepath, "wb") as f:
                    f.write(data)
            return filepath, True
        except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError) as e:
            if attempt < 2:
                time.sleep(1 * (attempt + 1))
            else:
                return (image_id, str(e)), False


def main():
    os.makedirs(IMAGES_DIR, exist_ok=True)

    # Respect HTTP_PROXY / HTTPS_PROXY / NO_PROXY environment variables so
    # this works behind corporate proxies without any extra configuration.
    proxy_handler = urllib.request.ProxyHandler()
    urllib.request.install_opener(urllib.request.build_opener(proxy_handler))

    # Some Picsum IDs may be missing, so use a much larger ID range than needed.
    candidate_ids = list(range(0, 2000))

    print(f"Downloading {NUM_IMAGES} images to {IMAGES_DIR}...")
    print(f"Image dimensions: {IMAGE_WIDTH}x{IMAGE_HEIGHT}")

    downloaded = 0
    failed = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        future_to_id = {}
        for img_id in candidate_ids:
            if downloaded >= NUM_IMAGES:
                break
            future = executor.submit(download_image, img_id)
            future_to_id[future] = img_id

        for future in concurrent.futures.as_completed(future_to_id):
            result, success = future.result()
            if success:
                downloaded += 1
                print(f"  [{downloaded}/{NUM_IMAGES}] Downloaded: {os.path.basename(result)}")
                if downloaded >= NUM_IMAGES:
                    # Cancel remaining futures
                    for f in future_to_id:
                        f.cancel()
                    break
            else:
                failed.append(result)

    print(f"\nDone! Successfully downloaded {downloaded} images.")
    if failed:
        print(f"Failed to download {len(failed)} images (IDs skipped).")

    if downloaded < NUM_IMAGES:
        print(f"Warning: Only got {downloaded}/{NUM_IMAGES} images. Some IDs may be unavailable.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
