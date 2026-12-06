"""Text judge: classify a reel and extract fields in one LLM call, then decide accept / escalate.

Reads metadata.json, transcript.json and (if present) ocr.json from a reel folder,
writes classification.json.

Backends (CLASSIFY_BACKEND=auto, the default): local Ollama first, Groq if Ollama fails
and GROQ_API_KEY is set. The accept/escalate decision is made in code from the required
fields, not from the model's own confidence.
"""
import json
import os
import sys
from pathlib import Path

import requests

import config  # noqa: F401  (loads .env)

BACKEND = os.getenv("CLASSIFY_BACKEND", "auto")  # auto | ollama | groq
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
GROQ_MODEL = os.getenv("GROQ_CHAT_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MAX_TRANSCRIPT_CHARS = 6000

TYPES = ["itinerary", "places", "event", "watch", "recipe", "meme", "other"]

SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": TYPES},
        "confidence": {"type": "number"},
        "summary": {"type": "string"},
        "fields": {
            "type": "object",
            "properties": {
                "title": {"type": ["string", "null"]},
                "ingredients": {"type": "array", "items": {"type": "string"}},
                "steps": {"type": "array", "items": {"type": "string"}},
                "time_minutes": {"type": ["integer", "null"]},
                "places": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "city": {"type": ["string", "null"]},
                            "region": {"type": ["string", "null"]},
                            "country": {"type": ["string", "null"]},
                            "category": {"type": ["string", "null"]},
                            "day": {"type": ["integer", "null"]},
                            "note": {"type": ["string", "null"]},
                        },
                        "required": ["name"],
                    },
                },
                "tips": {"type": "array", "items": {"type": "string"}},
                "event_date": {"type": ["string", "null"]},
                "venue": {"type": ["string", "null"]},
                "ticket_sale_date": {"type": ["string", "null"]},
                "year": {"type": ["integer", "null"]},
                "kind": {"type": ["string", "null"]},
                "recommended_by": {"type": ["string", "null"]},
            },
        },
    },
    "required": ["type", "confidence", "summary", "fields"],
}

SYSTEM_PROMPT = """You sort saved Instagram reels. Given a reel's caption, hashtags, location tag,
speech transcript and on-screen text, decide what kind of reel it is and extract the useful details.

Types:
- itinerary: a trip plan with days or an ordered route. fields: title, places (with day), tips
- places: one or more places worth visiting (cafes, lakes, shops, viewpoints). fields: places, tips
- event: a concert, movie release, show or festival with a date. fields: title, event_date (YYYY-MM-DD), venue, places, ticket_sale_date
- watch: a movie or show recommendation. fields: title, year, kind (movie/series/documentary), recommended_by
- recipe: a dish being cooked. fields: title, ingredients (with quantities if said), steps, time_minutes
- meme: humour or a reaction clip with no other practical use
- other: none of the above, or not enough information to tell

Rules:
- The transcript is automatic speech recognition and may be noisy or partly wrong. It may be in Hindi,
  Hinglish (Roman script), Tamil or other languages. Use the caption and hashtags to make sense of it.
- Write all extracted fields and the summary in English. Keep proper names as they are (fix obvious
  misspellings of well-known places, e.g. "Gurudonmark" -> "Gurudongmar").
- Only extract what the reel actually says or shows. Do not invent ingredients, dates or places.
  Leave a field null or empty if it is not there.
- confidence is 0 to 1: how sure you are about the type.
- summary is one short sentence describing the reel.
Answer with JSON only."""

# Required fields per type: if any is missing, the result escalates to the next tier.
REQUIRED = {
    "recipe": ["title", "ingredients"],
    "event": ["title", "event_date"],
    "places": ["places"],
    "itinerary": ["places"],
    "watch": ["title"],
    "meme": [],
}


def load_json(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else None


def build_bundle(folder):
    folder = Path(folder)
    meta = load_json(folder / "metadata.json") or {}
    transcript = load_json(folder / "transcript.json") or {}
    ocr = load_json(folder / "ocr.json") or {}

    text = (transcript.get("text") or "").strip()
    if len(text) > MAX_TRANSCRIPT_CHARS:
        text = text[:MAX_TRANSCRIPT_CHARS] + " ..."
    location = meta.get("location")

    parts = [
        f"Owner: @{meta.get('owner', '')}",
        f"Caption: {meta.get('caption') or '(none)'}",
        f"Hashtags: {', '.join(meta.get('hashtags') or []) or '(none)'}",
        f"Location tag: {location['name'] if location else '(none)'}",
        f"Transcript language: {transcript.get('language') or 'unknown'}",
        f"Transcript: {text or '(no speech)'}",
    ]
    if transcript.get("text_en"):
        parts.append(f"Transcript, English translation (prefer this; the original above is noisy): {transcript['text_en']}")
    if ocr.get("text"):
        parts.append(f"On-screen text: {ocr['text']}")
    return "\n".join(parts), {"caption": meta.get("caption") or "", "transcript": text, "ocr": ocr.get("text") or ""}


def is_thin(raw):
    """Too little text to judge: no real speech, a short caption and no on-screen text."""
    words = lambda s: len(s.split())
    return words(raw["transcript"]) < 8 and words(raw["caption"]) < 15 and words(raw["ocr"]) < 8


def call_ollama(bundle):
    resp = requests.post(
        f"{OLLAMA_URL}/api/chat",
        json={
            "model": OLLAMA_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": bundle},
            ],
            "format": SCHEMA,
            "stream": False,
            "options": {"temperature": 0},
        },
        timeout=600,
    )
    resp.raise_for_status()
    return json.loads(resp.json()["message"]["content"]), f"ollama:{OLLAMA_MODEL}"


def call_groq(bundle):
    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    schema_hint = "JSON schema for your answer:\n" + json.dumps(SCHEMA)
    resp = requests.post(
        GROQ_URL,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": GROQ_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT + "\n\n" + schema_hint},
                {"role": "user", "content": bundle},
            ],
            "response_format": {"type": "json_schema", "json_schema": {"name": "reel", "schema": SCHEMA}},
            "temperature": 0,
        },
        timeout=120,
    )
    if not resp.ok:
        raise RuntimeError(f"Groq {resp.status_code}: {resp.text[:300]}")
    return json.loads(resp.json()["choices"][0]["message"]["content"]), f"groq:{GROQ_MODEL}"


def judge(bundle):
    order = {"ollama": [call_ollama], "groq": [call_groq]}.get(BACKEND, [call_ollama, call_groq])
    errors = []
    for fn in order:
        try:
            return fn(bundle)
        except Exception as e:
            print(f"{fn.__name__} failed: {e}", file=sys.stderr)
            errors.append(f"{fn.__name__}: {e}")
    raise RuntimeError("All judge backends failed: " + "; ".join(errors))


def present(value):
    return value not in (None, "", [], {})


def decide(result, raw):
    """Return (decision, reasons). decision is 'accept' or 'escalate'."""
    kind = result.get("type")
    fields = result.get("fields") or {}
    if kind not in TYPES:
        return "escalate", [f"unknown type {kind!r}"]
    if kind == "meme":
        return "escalate", ["meme: needs frames for the sticker"]
    if kind == "other":
        return "escalate", ["type is other"] + (["thin text"] if is_thin(raw) else [])
    missing = [f for f in REQUIRED[kind] if not present(fields.get(f))]
    if missing:
        return "escalate", [f"missing {', '.join(missing)}"]
    return "accept", []


def classify_folder(folder, tier=1):
    folder = Path(folder)
    bundle, raw = build_bundle(folder)
    result, backend = judge(bundle)
    decision, reasons = decide(result, raw)
    data = {
        "tier": tier,
        "backend": backend,
        "decision": decision,
        "reasons": reasons,
        "thin_text": is_thin(raw),
        **result,
    }
    (folder / "classification.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: python classify.py <reel_folder>")
    print(json.dumps(classify_folder(sys.argv[1]), indent=2, ensure_ascii=False))
