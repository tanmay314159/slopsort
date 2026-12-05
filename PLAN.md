# slopsort build plan

Saved Instagram reels become usable things: recipe cards, map pins, calendar entries, watchlist items, stickers.
Personal tool, free only, runs on this laptop (RTX 4060 8 GB, 20 cores, 7.6 GB RAM, WSL).

## Principle: a cost cascade

Each reel stops at the cheapest step that gives a good enough answer. Local first, hosted only as fallback,
text before images, a few frames before full video.

```
download → audio→text (local GPU / Groq) → judge(text)
   ├─ required fields present → handler → DB
   └─ thin/incomplete → frames + OCR → judge
          ├─ ok → handler → DB
          └─ vision model on 4–6 frames → judge
                 ├─ ok → handler → DB
                 └─ Unsorted + ask in bot
```

| Tier | Input | Runs on | Cost |
|---|---|---|---|
| 1 | caption + transcript + location | local Ollama | free |
| 2 | + OCR text from sampled frames | local | free |
| 3 | 4–6 frames to a vision model | local `gemma3:4b` or hosted | quota |
| 4 | nothing worked | bot asks the user | free |

Every reel records which tier resolved it, so thresholds can be tuned after 20–30 reels.

## Components

| File | Job | Output |
|---|---|---|
| `fetch_reel.py` | instaloader download | `metadata.json`, media (done) |
| `transcribe.py` | ffmpeg audio, then Whisper: local GPU if CUDA and enough free VRAM, else Groq `whisper-large-v3` | `transcript.json` (with `backend`) |
| `frames.py` | ffmpeg scene-change + evenly spaced frames, drop near-duplicates | `frames/*.jpg` |
| `ocr.py` | OCR on sampled frames (hi + en) | `ocr.json` |
| `classify.py` | one LLM call: `{type, confidence, fields, missing}` via JSON schema | `classification.json` |
| `rules.py` | required fields per type, "thin text" check; decides accept / escalate | — |
| `db.py` + `worker.py` | SQLite items + jobs (pending/processing/done/failed), worker loop | `slopsort.db` |
| `bot.py` | Telegram long-polling bot: receive links, reply with summary card, reclassify buttons | — |
| `handlers/` | recipe, event, place, itinerary, watchlist, meme | rows + enrichments |

### Decision rules (code, not model confidence)

- Accept: the required fields for the type are present (recipe: title + ingredients, event: name + date, place: name + city, watchlist: title).
- Escalate: required fields missing, type `other`, or thin text (empty transcript and caption under ~15 words).
- Meme: skip straight to frame selection, since the sticker needs the image.

## Phases

| # | Deliverable | Status |
|---|---|---|
| 0 | `fetch_reel.py` | done |
| 1 | `transcribe.py` with GPU / Groq fallback | done (GPU and CPU fallback tested; Groq path untested, needs key) |
| 2 | `classify.py` + `rules.py`, tier 1 on the 2 test reels | next |
| 3 | `frames.py` + `ocr.py`, tiers 2–3 | |
| 4 | SQLite queue + worker running the cascade | |
| 5 | Telegram bot | |
| 6 | Handlers: recipe + event, then places/itinerary, meme last | |
| 7 | Local web UI (map, calendar, recipes), later a PWA share target over Tailscale | |

## Config (env vars)

| Var | Default | Meaning |
|---|---|---|
| `WHISPER_BACKEND` | `auto` | `auto`, `local` or `groq` |
| `WHISPER_MODEL` | `large-v3` on GPU, `small` on CPU | local model size |
| `WHISPER_MIN_VRAM_MB` | `4000` | free VRAM needed to run locally on GPU |
| `GROQ_API_KEY` | — | enables the Groq fallback |

## Findings

- GPU works (cuBLAS/cuDNN from pip `nvidia-*` packages, preloaded in `transcribe.py`). `medium` on GPU: 130 s Hinglish reel in ~11 s.
- Not every reel is Hindi/English: `DUf2y1rkRni` is Tamil. The Hinglish prompt derailed it, so the prompt is now only used
  when the detected language is hi/en/ur. Tamil on `medium` is usable but rough; `large-v3` should help.
- The judge must handle transcripts in any script (Tamil, Devanagari, Roman Hinglish), and must not trust a transcript blindly.

## Test set

Start with `DKnAf9TS_Sq` (Gurudongmar Lake, Hinglish voiceover → travel/place) and `DUf2y1rkRni`
(Nepali Chukauni → recipe). Grow to ~10 reels with expected results, including text-only music reels and memes.
