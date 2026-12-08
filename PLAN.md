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
| 3 | 4 frames as one 2×2 collage to a vision model | Groq `qwen/qwen3.8-27b` | free tier |
| 4 | nothing worked | bot asks the user | free |

Every reel records which tier resolved it, so thresholds can be tuned after 20–30 reels.

## Components

| File | Job | Output |
|---|---|---|
| `fetch_reel.py` | instaloader download | `metadata.json`, media (done) |
| `transcribe.py` | ffmpeg audio, then Whisper: local GPU if CUDA and enough free VRAM, else Groq `whisper-large-v3` | `transcript.json` (with `backend`) |
| `frames.py` | ffmpeg scene-change + evenly spaced frames, drop near-duplicates | `frames/*.jpg` |
| `ocr.py` | RapidOCR (onnxruntime, no PyTorch) on sampled frames; Latin script only for now | `ocr.json` |
| `pipeline.py` | runs transcribe → tier 1 → frames + OCR → tier 2 → tier 3 → unsorted | `classification.json` with `history` |
| `classify.py` | one LLM call: `{type, confidence, fields, missing}` via JSON schema | `classification.json` |
| `rules.py` | required fields per type, "thin text" check; decides accept / escalate | — |
| `db.py` + `worker.py` | SQLite reels / jobs / items; worker runs one reel at a time | `slopsort.db` |
| `hosted.py` | Groq requests: waits out 429s, raises `RateLimited` so the worker requeues | — |
| `slopsort.py` | CLI: `add <url>…` / `add -f file`, `list`, `show <shortcode>`, `retry`, `work [--once]` | — |
| `bot.py` | Telegram long-polling bot + worker thread: queue shared links, reply with a summary card, change-type buttons, `/queue`, `/recent`; only `TELEGRAM_ALLOWED_USERS` | — |
| `handlers.py` | places → geocoded `places` rows; event → `events` + `exports/events/*.ics` and `exports/calendar.ics`; recipe → `recipes`; watch → `watchlist`; info → `notes`; meme → `exports/stickers/*.webp` | tables + exports |

### Decision rules (code, not model confidence)

- Accept: the required fields for the type are present (recipe: title + ingredients, event: name + date, place: name + city, watchlist: title).
- Escalate: required fields missing, type `other`, or thin text (empty transcript and caption under ~15 words).
- Meme: skip straight to frame selection, since the sticker needs the image.

## Phases

| # | Deliverable | Status |
|---|---|---|
| 0 | `fetch_reel.py` | done |
| 1 | `transcribe.py` with GPU / Groq fallback | done (GPU and CPU fallback tested; Groq path untested, needs key) |
| 2 | `classify.py` (judge + rules), tier 1 on the 2 test reels | working via Groq; Ollama not installed yet |
| 3 | `frames.py` + `ocr.py` + `pipeline.py`, tiers 2–3 | done (tested on 2 reels + stubbed escalation paths) |
| 4 | SQLite queue + worker running the cascade | done (`db.py`, `worker.py`, `slopsort.py` CLI) |
| 5 | Telegram bot (`bot.py`, `slopsort.py bot`) | done (tested with a real reel) |
| 6 | Handlers (`handlers.py`): places/itinerary geocoding, event .ics, recipe, watchlist, meme sticker | done |
| 7 | Local web UI (`web.py` + `web/`): map, events, recipes + shopping list, watchlist, inbox | done; PWA share target over Tailscale later |

## Config (env vars)

| Var | Default | Meaning |
|---|---|---|
| `WHISPER_BACKEND` | `auto` | `auto`, `local` or `groq` |
| `WHISPER_MODEL` | `medium` on GPU, `small` on CPU | local model size (`large-v3` optional) |
| `CLASSIFY_BACKEND` | `auto` | `auto` (Ollama then Groq), `ollama` or `groq` |
| `WHISPER_MIN_VRAM_MB` | `4000` | free VRAM needed to run locally on GPU |
| `GROQ_API_KEY` | — | enables Groq (Whisper fallback, text judge `openai/gpt-oss-120b`) |

Keys live in `.env` (git-ignored), loaded by `config.py`.

## Findings

- GPU works (cuBLAS/cuDNN from pip `nvidia-*` packages, preloaded in `transcribe.py`). `medium` on GPU: 130 s Hinglish reel in ~11 s.
- Target content is ~99% Hindi/English, where `medium` on GPU is good. Other languages get no special routing:
  the Hinglish prompt is switched off for them and the cascade (OCR, frames, Unsorted) handles the rest.
- Whisper on Tamil (test reel `DUf2y1rkRni`) is unreliable even with Groq `large-v3`; not worth optimising for now.
- Fallback for other languages: after Whisper, Groq `gpt-oss-120b` cleans and translates the transcript to English
  (`text_en` in `transcript.json`), and the judge prefers it. It cannot rescue a transcript that is mostly noise.
- OpenRouter audio input needs at least $0.50 account balance, even on `:free` models.
- Accept rule only checks that required fields exist; the judge can still extract wrong items (onion -> "eggplant").
  Tighten later: minimum ingredient count, reject vague entries.

- Groq vision (`qwen3.8-27b`) free tier: at most 3 images per request and 7,000 input tokens/minute, and the
  limiter over-counts images. One 2×2 collage per request stays well inside it (~800 tokens).
- On the Chukauni reel, tier 3 read potatoes, green chilli and onion from the frames: better than the noisy transcript.
- OCR picks up background text too (map labels); harmless for the judge so far.

### Queue behaviour

- Duplicate links (same shortcode, any URL variant) are not queued twice.
- `WORKER_DELAY` (default 20 s) between reels, for Instagram and Groq during bulk runs.
- Rate limited: Groq waits inside the call first (up to 90 s, 2 retries), then the job is postponed without
  using an attempt.
- Other errors: retry after 1, 5, then 30 min; `failed` after 3 attempts; `slopsort.py retry` requeues.
- Jobs left `processing` by a crashed worker are requeued on the next start.

### Geocoding notes

- Nominatim (OpenStreetMap), max 1 request/s, every query cached in `geocache`.
- Tries name + area, then fewer area words, then the name without a landmark word ("Gurudongmar Lake" is
  "Gurudongmar" in OSM). A match must mention the most specific area known (city, else region), or a
  same-name cafe in another city wins. Otherwise falls back to the city/region centre (`geo_quality`).
- Small cafes are often missing from OSM, so many food spots land at the city centre.

### Web UI

- `python slopsort.py web` serves http://localhost:8321 (`--host 0.0.0.0` to reach it from the phone over Tailscale).
- Map: Leaflet on Esri's light grey basemap (CARTO tiles now need a key). Filled pins are exact spots, dashed
  hollow pins were only found to city level and are fanned out around the city centre. Zoomed out, one label
  per region (overlaps hidden); zoomed in, every place is labelled. `?area=Gangtok` preselects an area.
- Events: dated list, `webcal://` subscription to `/calendar.ics`.
- Recipes: expandable rows, shopping list kept in the browser (localStorage).
- Inbox: failed and unsorted reels first; change type or retry from there.
- Watchlist: one row per title, so a "top 5" reel adds five; each has kind (movie, series, anime…),
  genres and a short description. Re-running a reel keeps the watched ticks of titles still in it.
- Notes: `info` reels (tips, tools, facts) as title, topic, points and named resources; search and topic filters.

### Manual type change

Changing a type (bot buttons or web inbox) runs one text-only judge call with the type fixed
(`classify.extract_as`), stores the new fields, removes the reel from its old type's table and runs the
new handler. If that call fails (rate limit), the type still changes and the old fields stay.

### Ask (RAG over your saves)

- `ask.py`: every place, recipe (with steps), watchlist title, note and event becomes a short text document.
- Embedded locally with fastembed `paraphrase-multilingual-MiniLM-L12-v2` (CPU, 384 dims), cached in the
  `embeddings` table by text hash, so only new or changed items are embedded again.
- Search: cosine similarity, plus a small boost for the list the question is about (recipe, anime, cafe...)
  and for exact word matches (names, ingredients). Top 10 go to Groq `gpt-oss-120b`.
- The model answers only from those items, says when nothing fits (offering partial matches of the same
  kind), replies in the question's language and script, and returns which items it used.
- Short follow-ups are searched together with the previous question. Bot keeps the last 6 turns per chat
  in memory (`/new` clears); the web page sends its own history.

## Test set

Start with `DKnAf9TS_Sq` (Gurudongmar Lake, Hinglish voiceover → travel/place) and `DUf2y1rkRni`
(Nepali Chukauni → recipe). Grow to ~10 reels with expected results, including text-only music reels and memes.
