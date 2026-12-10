"""Phase 3 step 0: benchmark the models on your own photos before the backfill.

Usage (inside the worker container, or a venv on the Pi):
    python scripts/benchmark.py /path/to/50-photos --library 40000
    taskset -c 6,7 python scripts/benchmark.py /path/to/50-photos --threads 2   # A76 cores only

Prints seconds per photo for each model and thread count, peak memory, and how
long the first backfill of the whole library would take.
"""

from __future__ import annotations

import argparse
import os
import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("folder", type=Path)
    ap.add_argument("--threads", default="2,3,4")
    ap.add_argument("--library", type=int, default=0, help="number of photos in the library")
    args = ap.parse_args()

    from PIL import Image

    from memories.indexer.thumbs import load_oriented

    files = sorted(p for p in args.folder.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"})[:50]
    if not files:
        sys.exit("no photos found")
    images = []
    t = time.perf_counter()
    for f in files:
        img = load_oriented(f)
        img.thumbnail((1024, 1024), Image.LANCZOS)
        images.append(img)
    thumb_s = (time.perf_counter() - t) / len(files)
    print(f"{len(files)} photos, decode + 1024 px thumbnail: {thumb_s:.3f} s/photo")

    rows = []
    for threads in [int(x) for x in args.threads.split(",")]:
        os.environ["AI_THREADS"] = str(threads)
        from memories import config

        config.reset_settings()
        s = config.get_settings()
        from memories.ai.clip import Clip
        from memories.ai.faces import FaceModel

        clip = Clip(s, load_text=False)
        faces = FaceModel(s)
        res = {"threads": threads}
        if clip.image_ready:
            clip.encode_image(images[0])  # warm-up
            t = time.perf_counter()
            for img in images:
                clip.encode_image(img)
            res["clip"] = (time.perf_counter() - t) / len(images)
        if faces.ready:
            faces.analyze(images[0])
            t = time.perf_counter()
            n = 0
            for img in images:
                n += len(faces.analyze(img))
            res["faces"] = (time.perf_counter() - t) / len(images)
            res["faces_found"] = n
        rows.append(res)

    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"\npeak memory: {peak_mb:.0f} MB\n")
    print(f"{'threads':>8} {'clip s/photo':>13} {'faces s/photo':>14} {'total':>8}")
    for r in rows:
        total = thumb_s + r.get("clip", 0) + r.get("faces", 0)
        r["total"] = total
        print(f"{r['threads']:>8} {r.get('clip', float('nan')):>13.3f} {r.get('faces', float('nan')):>14.3f} {total:>8.3f}")
    if args.library:
        best = min(rows, key=lambda r: r["total"])
        hours = best["total"] * args.library / 3600
        print(f"\nfirst backfill of {args.library} photos with {best['threads']} threads: about {hours:.1f} hours "
              f"(plus download time from Seafile)")


if __name__ == "__main__":
    main()
