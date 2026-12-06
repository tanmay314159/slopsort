"""Sample distinct frames from a reel for OCR and the vision tier.

Extracts one frame per second with ffmpeg, drops near-duplicates with a perceptual hash
(difference hash), and keeps up to FRAMES_MAX distinct frames spread across the video.
Image posts (.jpg) are used as they are. Writes frames/*.jpg and frames.json.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

FPS = float(os.getenv("FRAMES_FPS", "1"))
MAX_FRAMES = int(os.getenv("FRAMES_MAX", "12"))
MIN_DISTANCE = int(os.getenv("FRAMES_MIN_DISTANCE", "10"))  # of 64 hash bits
WIDTH = 720


def dhash(path, size=8):
    img = Image.open(path).convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
    px = img.tobytes()
    bits = 0
    for row in range(size):
        for col in range(size):
            left, right = px[row * (size + 1) + col], px[row * (size + 1) + col + 1]
            bits = (bits << 1) | (left > right)
    return bits


def distance(a, b):
    return bin(a ^ b).count("1")


def extract_frames(video, out_dir):
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
         "-vf", f"fps={FPS},scale={WIDTH}:-2", "-q:v", "3", str(Path(out_dir) / "%04d.jpg")],
        check=True,
    )
    return sorted(Path(out_dir).glob("*.jpg"))


def distinct(paths):
    """Keep frames that differ from every frame kept so far."""
    kept = []
    for path in paths:
        h = dhash(path)
        if all(distance(h, kh) >= MIN_DISTANCE for _, kh in kept):
            kept.append((path, h))
    return [p for p, _ in kept]


def spread(items, n):
    """Pick n items evenly spaced across the list, keeping first and last."""
    if len(items) <= n:
        return items
    step = (len(items) - 1) / (n - 1)
    return [items[round(i * step)] for i in range(n)]


def sample_folder(folder):
    folder = Path(folder)
    out_dir = folder / "frames"
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir()

    videos = sorted(folder.glob("*.mp4"))
    frames = []
    if videos:
        with tempfile.TemporaryDirectory() as tmp:
            all_frames = extract_frames(videos[0], tmp)
            chosen = spread(distinct(all_frames), MAX_FRAMES)
            for path in chosen:
                second = (int(path.stem) - 1) / FPS
                dest = out_dir / f"t{second:06.1f}.jpg"
                shutil.copy(path, dest)
                frames.append({"file": f"frames/{dest.name}", "time": second})
        total = len(all_frames)
    else:  # image post
        for i, img in enumerate(sorted(folder.glob("*.jpg"))):
            dest = out_dir / f"img{i:02d}.jpg"
            shutil.copy(img, dest)
            frames.append({"file": f"frames/{dest.name}", "time": None})
        total = len(frames)

    data = {"sampled": total, "kept": len(frames), "frames": frames}
    (folder / "frames.json").write_text(json.dumps(data, indent=2))
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: python frames.py <reel_folder>")
    print(json.dumps(sample_folder(sys.argv[1]), indent=2))
