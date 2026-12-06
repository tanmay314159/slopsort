"""Run the full cascade for one downloaded reel folder.

transcribe -> tier 1 (caption + transcript)
           -> tier 2 (+ frames and on-screen text)
           -> tier 3 (+ frames to a vision model)
           -> unsorted (ask the user)
Each step's output stays in the folder; classification.json holds the final result plus
every tier's attempt under "history".
"""
import json
import sys
from pathlib import Path

from classify import classify_folder
from frames import sample_folder
from ocr import ocr_folder
from transcribe import transcribe_folder


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def summary(result):
    return {k: result.get(k) for k in ("tier", "backend", "type", "confidence", "decision", "reasons")}


def process(folder, retranscribe=False):
    folder = Path(folder)
    has_video = any(folder.glob("*.mp4"))

    if has_video and (retranscribe or not (folder / "transcript.json").exists()):
        log("Transcribing")
        transcribe_folder(folder)

    history = []
    result = None
    for tier in (1, 2, 3):
        if tier == 2:
            log("Sampling frames and running OCR")
            sample_folder(folder)
            ocr_folder(folder)
        log(f"Tier {tier}")
        result = classify_folder(folder, tier)
        history.append(summary(result))
        log(f"  -> {result['type']} ({result['confidence']}), {result['decision']} {result['reasons']}")
        if result["decision"] == "accept":
            break
        # Memes skip straight to the frame tier.
        if tier == 1 and result["type"] == "meme":
            sample_folder(folder)
            ocr_folder(folder)
            result = classify_folder(folder, 3)
            history.append(summary(result))
            break

    final = dict(result)
    final["status"] = "sorted" if result["decision"] == "accept" else "unsorted"
    final["history"] = history
    (folder / "classification.json").write_text(json.dumps(final, indent=2, ensure_ascii=False))
    return final


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit("Usage: python pipeline.py <reel_folder> [--retranscribe]")
    out = process(args[0], retranscribe="--retranscribe" in sys.argv)
    print(json.dumps(out, indent=2, ensure_ascii=False))
