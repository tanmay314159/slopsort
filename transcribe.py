"""Audio to text for a downloaded reel folder.

Backend choice (WHISPER_BACKEND=auto, the default):
  1. local Whisper on the GPU, if CUDA works and enough VRAM is free
  2. Groq hosted whisper-large-v3, if GROQ_API_KEY is set
  3. local Whisper on the CPU (slow, last resort)
A backend that fails falls through to the next one.
"""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np
import requests

BACKEND = os.getenv("WHISPER_BACKEND", "auto")  # auto | local | groq
MODEL_GPU = os.getenv("WHISPER_MODEL") or "large-v3"
MODEL_CPU = os.getenv("WHISPER_MODEL") or "small"
MIN_VRAM_MB = int(os.getenv("WHISPER_MIN_VRAM_MB", "4000"))
LANGUAGE = os.getenv("WHISPER_LANGUAGE") or None
PROMPT = os.getenv("WHISPER_PROMPT", "Yeh reel Hindi aur English mix mein hai, Roman script mein likha hai.")
PROMPT_LANGUAGES = {"hi", "en", "ur"}
GROQ_MODEL =os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3")
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def preload_cuda_libs():
    """Load cuBLAS/cuDNN from the pip nvidia-* packages so ctranslate2 can find them."""
    try:
        import nvidia
    except ImportError:
        return
    for base in nvidia.__path__:
        for name in ("cublas", "cudnn"):
            lib_dir = Path(base) / name / "lib"
            for so in sorted(lib_dir.glob("lib*.so*")):
                try:
                    ctypes.CDLL(str(so), mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def free_vram_mb():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        return max(int(line) for line in out.stdout.split())
    except Exception:
        return 0


def gpu_available():
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() == 0:
            return False
    except Exception:
        return False
    return free_vram_mb() >= MIN_VRAM_MB


@lru_cache(maxsize=2)
def get_model(device):
    from faster_whisper import WhisperModel
    if device == "cuda":
        preload_cuda_libs()
        size, compute = MODEL_GPU, os.getenv("WHISPER_COMPUTE", "float16")
    else:
        size, compute = MODEL_CPU, os.getenv("WHISPER_COMPUTE", "int8")
    log(f"Loading Whisper {size} on {device} ({compute})")
    return WhisperModel(size, device=device, compute_type=compute)


def find_video(folder):
    videos = sorted(Path(folder).glob("*.mp4"))
    return videos[0] if videos else None


def extract_audio(video_path, audio_path):
    result = subprocess.run(
        ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", str(audio_path)],
        capture_output=True,
    )
    return result.returncode == 0


def load_wav(audio_path):
    with wave.open(str(audio_path), "rb") as f:
        frames = f.readframes(f.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe_local(audio_path, device):
    model = get_model(device)
    audio = load_wav(audio_path)
    language = LANGUAGE
    if language is None:
        language, prob, _ = model.detect_language(audio, vad_filter=True)
        log(f"Detected language: {language} ({prob:.2f})")
    # The Hinglish prompt helps hi/en reels but derails other languages (e.g. Tamil).
    prompt = PROMPT if language in PROMPT_LANGUAGES else None
    segments, info = model.transcribe(
        audio,
        vad_filter=True,
        language=language,
        initial_prompt=prompt or None,
    )
    out = []
    for s in segments:
        log(f"  [{s.start:6.1f}s] {s.text.strip()}")
        out.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()})
    return {
        "backend": f"local-{device}",
        "model": MODEL_GPU if device == "cuda" else MODEL_CPU,
        "language": info.language,
        "language_probability": round(info.language_probability, 3),
        "text": " ".join(s["text"] for s in out),
        "segments": out,
    }


def transcribe_groq(audio_path):
    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    log(f"Sending audio to Groq ({GROQ_MODEL})")
    data = {"model": GROQ_MODEL, "response_format": "verbose_json", "temperature": "0"}
    if LANGUAGE:
        data["language"] = LANGUAGE
    if PROMPT:
        data["prompt"] = PROMPT
    with open(audio_path, "rb") as f:
        resp = requests.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {key}"},
            data=data,
            files={"file": ("audio.wav", f, "audio/wav")},
            timeout=300,
        )
    resp.raise_for_status()
    body = resp.json()
    segments = [
        {"start": round(s["start"], 2), "end": round(s["end"], 2), "text": s["text"].strip()}
        for s in body.get("segments", [])
    ]
    return {
        "backend": "groq",
        "model": GROQ_MODEL,
        "language": body.get("language"),
        "language_probability": None,
        "text": body.get("text", "").strip(),
        "segments": segments,
    }


def backend_order():
    if BACKEND == "groq":
        return ["groq"]
    if BACKEND == "local":
        return ["cuda", "cpu"] if gpu_available() else ["cpu"]
    order = ["cuda"] if gpu_available() else []
    if os.getenv("GROQ_API_KEY"):
        order.append("groq")
    order.append("cpu")
    return order


def transcribe_audio(audio_path):
    errors = []
    for backend in backend_order():
        try:
            if backend == "groq":
                return transcribe_groq(audio_path)
            return transcribe_local(audio_path, backend)
        except Exception as e:
            log(f"{backend} failed: {e}")
            errors.append(f"{backend}: {e}")
    raise RuntimeError("All transcription backends failed: " + "; ".join(errors))


def transcribe_folder(folder):
    folder = Path(folder)
    video = find_video(folder)
    if video is None:
        raise FileNotFoundError(f"No .mp4 found in {folder}")

    with tempfile.TemporaryDirectory() as tmp:
        audio_path = Path(tmp) / "audio.wav"
        if extract_audio(video, audio_path):
            data = transcribe_audio(audio_path)
        else:  # no audio stream
            data = {"backend": None, "model": None, "language": None,
                    "language_probability": 0, "text": "", "segments": []}

    (folder / "transcript.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: python transcribe.py <reel_folder>")
    print(json.dumps(transcribe_folder(sys.argv[1]), indent=2, ensure_ascii=False))
