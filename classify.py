"""Text judge: classify a reel and extract fields in one LLM call, then decide accept / escalate.

Reads metadata.json, transcript.json and (if present) ocr.json from a reel folder,
writes classification.json.

Backends (CLASSIFY_BACKEND=auto, the default): local Ollama first, Groq if Ollama fails
and GROQ_API_KEY is set. The accept/escalate decision is made in code from the required
fields, not from the model's own confidence.
"""
import base64
import io
import json
import os
import sys
from pathlib import Path

import requests
from PIL import Image

import config  # noqa: F401  (loads .env)
import hosted

BACKEND = os.getenv("CLASSIFY_BACKEND", "auto")  # auto | ollama | groq
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
GROQ_MODEL = os.getenv("GROQ_CHAT_MODEL", "openai/gpt-oss-120b")
GROQ_VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
VISION_FRAMES = int(os.getenv("VISION_FRAMES", "4"))  # tiled into one 2x2 collage to stay in free-tier limits
MIN_INGREDIENTS = 3
MAX_TRANSCRIPT_CHARS = 6000

TYPES = ["itinerary", "places", "event", "watch", "recipe", "info", "meme", "other"]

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
                            "price": {"type": ["string", "null"]},
                            "note": {"type": ["string", "null"]},
                        },
                        "required": ["name"],
                    },
                },
                "tips": {"type": "array", "items": {"type": "string"}},
                "event_date": {"type": ["string", "null"]},
                "event_time": {"type": ["string", "null"]},
                "venue": {"type": ["string", "null"]},
                "ticket_sale_date": {"type": ["string", "null"]},
                "titles": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "year": {"type": ["integer", "null"]},
                            "kind": {"type": ["string", "null"]},
                            "genres": {"type": "array", "items": {"type": "string"}},
                            "description": {"type": ["string", "null"]},
                        },
                        "required": ["title"],
                    },
                },
                "recommended_by": {"type": ["string", "null"]},
                "topic": {"type": ["string", "null"]},
                "points": {"type": "array", "items": {"type": "string"}},
                "resources": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "url": {"type": ["string", "null"]},
                            "note": {"type": ["string", "null"]},
                        },
                        "required": ["name"],
                    },
                },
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
  (each place: name as it would appear on a map, city, region, country, category, price if mentioned, note)
- event: a concert, movie release, show or festival with a date. fields: title, event_date (YYYY-MM-DD),
  event_time (HH:MM, 24h) if said, venue (include the city), ticket_sale_date (YYYY-MM-DD) if said
- watch: one or more movie, show or anime recommendations. fields: titles (every title recommended, in
  the order given; a "top 5" reel has five), recommended_by. Each title: title (its official title; the
  English one if it is well known), year (first release year; null if you are not sure), kind (one of:
  movie, series, anime, anime movie, documentary, docuseries, stand-up), genres (one to three, lower case,
  e.g. "thriller", "sports", "romantic comedy"), description (one or two spoiler-free sentences on what it
  is about; you may use what you know about a well-known title)
- recipe: a dish being cooked. fields: title, ingredients (with quantities if said), steps, time_minutes
- info: information worth keeping that is none of the above: tips, facts, how-tos, tools and apps,
  websites, money, health, study or career advice, news, lists. fields: title (short and descriptive),
  topic (a broad area in one or two words, so similar notes group together: e.g. "AI tools",
  "money", "fitness", "study", "career", "tech"), points (the information
  itself), resources (each tool, app, website, book or account named: name, url if shown, note on what it is for)
- meme: humour or a reaction clip with no other practical use
- other: nothing worth keeping (a vlog, an ad, a random clip), or not enough information to tell

Rules:
- The transcript is automatic speech recognition and may be noisy or partly wrong. It may be in Hindi,
  Hinglish (Roman script), Tamil or other languages. Use the caption and hashtags to make sense of it.
- Write all extracted fields and the summary in English. Keep proper names as they are (fix obvious
  misspellings of well-known places, e.g. "Gurudonmark" -> "Gurudongmar").
- Only extract what the reel actually says or shows. Do not invent ingredients, dates or places.
  Leave a field null or empty if it is not there.
- Tips must keep the concrete details: routes and transport options (e.g. "train to Gorakhpur, then bus"),
  prices and budgets, timings, permits, what to order. One tip per distinct piece of advice.
- Points (info) must stand on their own when read months later: one idea each, with the concrete
  details kept (names, numbers, commands, settings, steps, prices). Don't write "the video explains X":
  write X.
- Ignore self-promotion ("follow us", "save this", "link in bio", giveaways): it is not a tip or a field.
- confidence is 0 to 1: how sure you are about the type.
- summary is one short sentence describing the reel.
Answer with JSON only."""

# Required fields per type: if any is missing, the result escalates to the next tier.
REQUIRED = {
    "recipe": ["title", "ingredients"],
    "event": ["title", "event_date"],
    "places": ["places"],
    "itinerary": ["places"],
    "watch": ["titles"],
    "info": ["title", "points"],
    "meme": [],
}


def load_json(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else None


def build_bundle(folder, include_ocr=True, max_chars=MAX_TRANSCRIPT_CHARS):
    folder = Path(folder)
    meta = load_json(folder / "metadata.json") or {}
    transcript = load_json(folder / "transcript.json") or {}
    ocr = (load_json(folder / "ocr.json") or {}) if include_ocr else {}

    text = (transcript.get("text") or "").strip()
    if len(text) > max_chars:
        text = text[:max_chars] + " ..."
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
    try:
        requests.get(f"{OLLAMA_URL}/api/version", timeout=2)
    except requests.ConnectionError:
        raise RuntimeError(f"Ollama not running at {OLLAMA_URL}") from None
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


def groq_json(model, messages, schema=SCHEMA, max_tokens=1500, temperature=0):
    """Chat call that must return JSON: schema mode first, plain JSON mode if the model rejects it."""
    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    formats = [
        {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}},
        {"type": "json_object"},
    ]
    for fmt in formats:
        try:
            resp = hosted.post(
                GROQ_URL,
                name="Groq",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "messages": messages, "response_format": fmt, "temperature": temperature,
                      "max_completion_tokens": max_tokens},
                timeout=180,
            )
        except RuntimeError as e:
            # 400 can mean the model does not support schema mode: try plain JSON mode.
            if str(e).startswith("Groq 400") and fmt is not formats[-1]:
                continue
            raise
        return json.loads(resp.json()["choices"][0]["message"]["content"])


def system_prompt():
    return SYSTEM_PROMPT + "\n\nJSON schema for your answer:\n" + json.dumps(SCHEMA)


def call_groq(bundle):
    messages = [{"role": "system", "content": system_prompt()}, {"role": "user", "content": bundle}]
    return groq_json(GROQ_MODEL, messages), f"groq:{GROQ_MODEL}"


def call_groq_vision(bundle, images):
    content = [{"type": "text", "text": (
        bundle + "\n\nThe attached image is a grid of frames from the video, in reading order (left to right, "
        "top to bottom). Use what you can see (ingredients, dishes, places, signs, posters, people's reactions) "
        "together with the text above."
    )}]
    b64 = base64.b64encode(collage(images)).decode()
    content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    messages = [{"role": "system", "content": system_prompt()}, {"role": "user", "content": content}]
    return groq_json(GROQ_VISION_MODEL, messages), f"groq:{GROQ_VISION_MODEL}"


def collage(paths, cell=512):
    """Tile frames into one JPEG grid (2 columns): one image costs far less than several on Groq."""
    tiles = []
    for path in paths:
        img = Image.open(path).convert("RGB")
        img.thumbnail((cell, cell))
        tiles.append(img)
    cols = 1 if len(tiles) == 1 else 2
    rows = -(-len(tiles) // cols)
    w, h = max(t.width for t in tiles), max(t.height for t in tiles)
    sheet = Image.new("RGB", (cols * w, rows * h), "black")
    for i, tile in enumerate(tiles):
        sheet.paste(tile, ((i % cols) * w, (i // cols) * h))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def pick_frames(folder, n=VISION_FRAMES):
    frames = (load_json(Path(folder) / "frames.json") or {}).get("frames", [])
    if len(frames) > n:
        step = (len(frames) - 1) / (n - 1)
        frames = [frames[round(i * step)] for i in range(n)]
    return [Path(folder) / f["file"] for f in frames]


def judge(bundle, images=None):
    if images:
        return call_groq_vision(bundle, images)
    order = {"ollama": [call_ollama], "groq": [call_groq]}.get(BACKEND, [call_ollama, call_groq])
    errors, limited = [], None
    for fn in order:
        try:
            return fn(bundle)
        except Exception as e:
            print(f"{fn.__name__} failed: {e}", file=sys.stderr)
            errors.append(f"{fn.__name__}: {e}")
            if isinstance(e, hosted.RateLimited):
                limited = e
    if limited:
        raise limited  # let the worker requeue instead of failing
    raise RuntimeError("All judge backends failed: " + "; ".join(errors))


def present(value):
    return value not in (None, "", [], {})


def decide(result, raw, has_frames=False):
    """Return (decision, reasons). decision is 'accept' or 'escalate'."""
    kind = result.get("type")
    fields = result.get("fields") or {}
    if kind not in TYPES:
        return "escalate", [f"unknown type {kind!r}"]
    if kind == "meme":
        return ("accept", []) if has_frames else ("escalate", ["meme: needs frames for the sticker"])
    if kind == "other":
        return "escalate", ["type is other"] + (["thin text"] if is_thin(raw) else [])
    missing = [f for f in REQUIRED[kind] if not present(fields.get(f))]
    if missing:
        return "escalate", [f"missing {', '.join(missing)}"]
    if kind == "recipe" and len(fields.get("ingredients") or []) < MIN_INGREDIENTS:
        return "escalate", [f"fewer than {MIN_INGREDIENTS} ingredients"]
    return "accept", []


def extract_as(folder, kind):
    """The user chose the type: extract that type's fields from the text (and on-screen text, if read)."""
    if kind not in TYPES:
        raise ValueError(f"unknown type {kind!r}")
    bundle, _ = build_bundle(folder, include_ocr=True)
    bundle += f"\n\nThe user has filed this reel as type '{kind}'. Use that type and extract its fields."
    result, backend = judge(bundle)
    result["type"] = kind
    return result, backend


def classify_folder(folder, tier=1):
    """tier 1: caption + transcript. tier 2: + on-screen text. tier 3: + frames to a vision model."""
    folder = Path(folder)
    bundle, raw = build_bundle(folder, include_ocr=tier >= 2, max_chars=2000 if tier >= 3 else MAX_TRANSCRIPT_CHARS)
    images = pick_frames(folder) if tier >= 3 else None
    if tier >= 3 and not images:
        raise RuntimeError("tier 3 needs frames: run frames.py first")
    result, backend = judge(bundle, images)
    decision, reasons = decide(result, raw, has_frames=tier >= 3)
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
        sys.exit("Usage: python classify.py <reel_folder> [tier]")
    tier = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    print(json.dumps(classify_folder(sys.argv[1], tier), indent=2, ensure_ascii=False))
