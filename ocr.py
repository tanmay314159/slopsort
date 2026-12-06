"""On-screen text from a reel's sampled frames (run frames.py first).

Runs RapidOCR (onnxruntime, no PyTorch) on frames/*.jpg, drops low-confidence lines,
merges repeats across frames, and separates watermarks (text present in most frames).
Writes ocr.json: {"text", "lines", "watermarks", "frames"}.
Recognition covers Latin script (English, Roman Hinglish); Devanagari is not read yet.
"""
import json
import os
import re
import sys
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

MIN_SCORE = float(os.getenv("OCR_MIN_SCORE", "0.7"))
WATERMARK_SHARE = 0.5  # in at least this share of frames -> watermark


@lru_cache(maxsize=1)
def engine():
    from rapidocr import RapidOCR
    return RapidOCR(params={"Global.log_level": "error"})  # quieter: info logs model files, warning logs empty frames


def norm(text):
    return re.sub(r"[^\w]+", " ", text.lower()).strip()


def same(a, b):
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.85


def ocr_frame(path):
    result = engine()(str(path))
    lines = []
    for text, score in zip(result.txts or (), result.scores or ()):
        text = text.strip()
        if score >= MIN_SCORE and len(norm(text)) >= 2:
            lines.append({"text": text, "score": round(float(score), 3)})
    return lines


def ocr_folder(folder):
    folder = Path(folder)
    frames_meta = json.loads((folder / "frames.json").read_text())["frames"]

    per_frame = []
    for frame in frames_meta:
        lines = ocr_frame(folder / frame["file"])
        per_frame.append({"file": frame["file"], "time": frame["time"], "lines": [l["text"] for l in lines]})

    # Merge lines that repeat across frames, remembering when each first appeared.
    merged = []  # {"text", "norm", "first_seen", "frames"}
    for frame in per_frame:
        for text in frame["lines"]:
            key = norm(text)
            match = next((m for m in merged if same(m["norm"], key)), None)
            if match:
                if frame["file"] not in match["frames"]:
                    match["frames"].append(frame["file"])
            else:
                merged.append({"text": text, "norm": key, "first_seen": frame["time"], "frames": [frame["file"]]})

    n = max(len(per_frame), 1)
    watermarks, lines = [], []
    for m in merged:
        share = len(m["frames"]) / n
        entry = {"text": m["text"], "first_seen": m["first_seen"], "in_frames": len(m["frames"])}
        (watermarks if n >= 4 and share >= WATERMARK_SHARE else lines).append(entry)

    data = {
        "text": "\n".join(l["text"] for l in lines),
        "lines": lines,
        "watermarks": [w["text"] for w in watermarks],
        "frames": per_frame,
    }
    (folder / "ocr.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: python ocr.py <reel_folder>")
    print(json.dumps(ocr_folder(sys.argv[1]), indent=2, ensure_ascii=False))
