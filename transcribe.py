"""Audio to text for a downloaded reel folder.

1. Detect the spoken language with a small local Whisper model (the Hinglish prompt
   is only used for hi/en/ur, since it derails other languages).
2. Transcribe (WHISPER_BACKEND=auto, the default): local GPU -> Groq -> local CPU.
A backend that fails, or whose key is not set, falls through to the next one.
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

import config  # noqa: F401  (loads .env)

BACKEND = os.getenv("WHISPER_BACKEND", "auto")  # auto | local | groq
MODEL_GPU = os.getenv("WHISPER_MODEL") or "medium"
MODEL_CPU = os.getenv("WHISPER_MODEL") or "small"
MIN_VRAM_MB = int(os.getenv("WHISPER_MIN_VRAM_MB", "4000"))
LANGUAGE = os.getenv("WHISPER_LANGUAGE") or None
PROMPT = os.getenv("WHISPER_PROMPT", "Yeh reel Hindi aur English mix mein hai, Roman script mein likha hai.")
PROMPT_LANGUAGES = {"hi", "en", "ur"}
GROQ_MODEL = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3")
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_CHAT_MODEL = os.getenv("GROQ_CHAT_MODEL", "openai/gpt-oss-120b")
DETECT_MODEL = os.getenv("WHISPER_DETECT_MODEL", "small")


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


@lru_cache(maxsize=3)
def load_whisper(size, device):
    from faster_whisper import WhisperModel
    if device == "cuda":
        preload_cuda_libs()
        compute = os.getenv("WHISPER_COMPUTE", "float16")
    else:
        compute = os.getenv("WHISPER_COMPUTE", "int8")
    log(f"Loading Whisper {size} on {device} ({compute})")
    return WhisperModel(size, device=device, compute_type=compute)


def get_model(device):
    return load_whisper(MODEL_GPU if device == "cuda" else MODEL_CPU, device)


def detect_language(audio):
    """Return (language code, probability) using a small local model, or (None, 0) on failure."""
    if LANGUAGE:
        return LANGUAGE, 1.0
    for device in (["cuda"] if gpu_available() else []) + ["cpu"]:
        try:
            lang, prob, _ = load_whisper(DETECT_MODEL, device).detect_language(audio, vad_filter=True)
            log(f"Detected language: {lang} ({prob:.2f})")
            return lang, prob
        except Exception as e:
            log(f"language detection on {device} failed: {e}")
    return None, 0.0


def prompt_for(language):
    # The Hinglish prompt helps hi/en reels but derails other languages (e.g. Tamil).
    return PROMPT if PROMPT and language in PROMPT_LANGUAGES else None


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


def transcribe_local(audio_path, device, language):
    segments, info = get_model(device).transcribe(
        load_wav(audio_path),
        vad_filter=True,
        language=language,
        initial_prompt=prompt_for(language),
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


def transcribe_groq(audio_path, language):
    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    log(f"Sending audio to Groq ({GROQ_MODEL})")
    data = {"model": GROQ_MODEL, "response_format": "verbose_json", "temperature": "0"}
    if language:
        data["language"] = language
    if prompt_for(language):
        data["prompt"] = prompt_for(language)
    with open(audio_path, "rb") as f:
        resp = requests.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {key}"},
            data=data,
            files={"file": ("audio.wav", f, "audio/wav")},
            timeout=300,
        )
    if not resp.ok:
        raise RuntimeError(f"Groq {resp.status_code}: {resp.text[:300]}")
    body = resp.json()
    segments = [
        {"start": round(s["start"], 2), "end": round(s["end"], 2), "text": s["text"].strip()}
        for s in body.get("segments", [])
    ]
    return {
        "backend": "groq",
        "model": GROQ_MODEL,
        "language": language or body.get("language"),
        "language_probability": None,
        "text": body.get("text", "").strip(),
        "segments": segments,
    }


def backend_order():
    if BACKEND == "groq":
        return ["groq"]
    gpu = ["cuda"] if gpu_available() else []
    if BACKEND == "local":
        return gpu + ["cpu"]
    return gpu + (["groq"] if os.getenv("GROQ_API_KEY") else []) + ["cpu"]


def transcribe_audio(audio_path):
    language, prob = detect_language(load_wav(audio_path))
    order = backend_order()
    log(f"Backend order: {' -> '.join(order)}")
    errors = []
    for backend in order:
        try:
            if backend == "groq":
                result = transcribe_groq(audio_path, language)
            else:
                result = transcribe_local(audio_path, backend, language)
            result["detected_language"] = {"code": language, "probability": round(prob, 3)}
            if language and language not in PROMPT_LANGUAGES:
                try:
                    result["text_en"] = translate_with_llm(result["text"], language)
                except Exception as e:
                    log(f"LLM translation failed: {e}")
            return result
        except Exception as e:
            log(f"{backend} failed: {e}")
            errors.append(f"{backend}: {e}")
    raise RuntimeError("All transcription backends failed: " + "; ".join(errors))


def translate_with_llm(text, language):
    """Fallback for languages outside hi/en/ur: an LLM cleans the noisy transcript and translates it to English."""
    key = os.getenv("GROQ_API_KEY")
    if not key or not text.strip():
        return None
    log(f"Translating {language} transcript to English with {GROQ_CHAT_MODEL}")
    resp = requests.post(
        GROQ_CHAT_URL,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": GROQ_CHAT_MODEL,
            "messages": [
                {"role": "system", "content": (
                    "You get an automatic speech transcript of a short Instagram reel. It is noisy: words may be "
                    "misheard and stray characters from other scripts may appear. Translate it into plain English, "
                    "fixing obvious recognition errors from context. Keep names, quantities and dates. If a part is "
                    "unintelligible, skip it rather than guessing. Output only the English text."
                )},
                {"role": "user", "content": f"Language: {language}\n\nTranscript:\n{text}"},
            ],
            "temperature": 0,
        },
        timeout=120,
    )
    if not resp.ok:
        raise RuntimeError(f"Groq {resp.status_code}: {resp.text[:300]}")
    return resp.json()["choices"][0]["message"]["content"].strip()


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
