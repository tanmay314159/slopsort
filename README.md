# slopsort

Send an Instagram reel to a Telegram bot and get back something you can use:

| The reel is a… | You get |
|---|---|
| travel spot, food walk or itinerary | pins on a map, geocoded with OpenStreetMap |
| concert, release or festival | a calendar file with reminders, plus a feed your phone can subscribe to |
| recipe | a recipe card and a shopping list |
| film or show recommendation | a watchlist entry |
| tips, tools, facts or a how-to | a note with the points written out and the tools it names |
| meme | a WhatsApp sticker |

You can also ask about what you've saved: "suggest a sports anime", "a recipe with chicken and tomatoes",
"koi accha cafe batao Gangtok mein".

It's a personal tool that runs on your own machine and uses only free services. Most reels it handles are in Hindi, English or Hinglish.

![Map of saved places, labelled by region](docs/screenshots/map.png)

## How it works

Each reel stops at the cheapest step that gives a good enough answer:

```
download (instaloader)
  → speech to text: faster-whisper on the local GPU, or Groq whisper-large-v3
  → text judge: caption + transcript → {type, fields}
      enough fields? → save
      no → sample frames + OCR → judge again
          no → 4 frames as one collage to a vision model → judge again
              no → "unsorted", the bot asks you
```

The judge's answer is accepted only when the fields that type requires are all present: a recipe needs a title and at least 3 ingredients, an event a name and a date, a place a name and a city. Every reel records which step sorted it.

For languages other than Hindi and English, an LLM cleans up the transcript and translates it to English before the judge reads it.

## Setup

You need Python 3 (built on 3.14) and ffmpeg. An NVIDIA GPU is optional: without one, transcription runs on Groq, or on the CPU.

```bash
git clone https://github.com/tanmay314159/slopsort.git
cd slopsort
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file in the project folder (it is git-ignored):

```ini
GROQ_API_KEY=gsk_...                 # free at console.groq.com
TELEGRAM_BOT_TOKEN=123456:ABC...     # from @BotFather
TELEGRAM_ALLOWED_USERS=123456789     # your Telegram user id, comma separated for more
```

If you don't know your Telegram user id, start the bot and message it: it replies with your id.

Instagram sometimes blocks downloads without a login. If that happens, log in once with `instaloader -l <username>` and add `IG_USERNAME=<username>` to `.env`.

## Usage

```bash
python slopsort.py bot        # Telegram bot + worker: share reels to the bot
python slopsort.py web        # web UI at http://localhost:8321
```

Share a reel link with the bot. It replies with its place in the queue, then a summary card once the reel is sorted. If the type is wrong, tap the buttons under the card to change it.

Send the bot anything that isn't a link and it's treated as a question about your saves. It answers from your recipes, places, watchlist, notes and events, and links the reels it used. Follow-up questions work; `/new` starts over.

The web UI has seven tabs:

- **Ask:** the same question box as the bot, with example questions to start from.

- **Map:** every saved place. Filled pins are exact spots; hollow dashed pins were found only to city level.
- **Events:** upcoming events, with a calendar subscription link.
- **Recipes:** ingredients and steps, and a shopping list.
- **Watchlist:** recommendations with what kind they are (movie, series, anime…), genres and a short description, plus a watched toggle.
- **Notes:** information from reels, written out point by point, with search and topic filters.
- **Inbox:** every reel with the steps it took to get sorted. Failed and unsorted reels come first; change the type or try again from here.

| Zoomed into one city | Recipe and shopping list |
|---|---|
| ![Places in Gangtok on the map](docs/screenshots/map-gangtok.png) | ![An open recipe with its shopping list](docs/screenshots/recipes.png) |
| **Inbox** | **On a phone** |
| ![Inbox with the steps each reel took](docs/screenshots/inbox.png) | <img src="docs/screenshots/mobile.png" alt="The map on a phone" width="280"> |

To use it from your phone, run `python slopsort.py web --host 0.0.0.0` and open the laptop's address over [Tailscale](https://tailscale.com). There is no login, so don't expose it on a public network.

### Command line

```
python slopsort.py add <url> [<url> ...]   queue reels (duplicates are skipped)
python slopsort.py add -f links.txt        queue every Instagram link in a file
python slopsort.py list [status]           jobs, newest first
python slopsort.py show <shortcode>        what a reel was sorted into
python slopsort.py retry [job_id]          requeue failed jobs
python slopsort.py work [--once]           run the worker without the bot
python slopsort.py handle [shortcode]      rerun geocoding, calendar and sticker steps
python slopsort.py resort [shortcode ...]  sort again (default: reels filed as other or unsorted)
python slopsort.py ask "question"          ask about your saved reels
```

## Where things go

| Path | Contents |
|---|---|
| `slopsort.db` | SQLite: reels, the job queue, sorted items, places, events, recipes, watchlist, notes |
| `downloads/<shortcode>/` | the video, `metadata.json`, `transcript.json`, `frames/`, `ocr.json`, `classification.json` |
| `exports/calendar.ics` | every event, also served at `/calendar.ics` |
| `exports/events/` | one `.ics` per event, which the bot also sends you |
| `exports/stickers/` | 512×512 WebP stickers |

## Configuration

All settings are optional environment variables, or lines in `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `WHISPER_BACKEND` | `auto` | `auto` (GPU, then Groq, then CPU), `local` or `groq` |
| `WHISPER_MODEL` | `medium` on GPU, `small` on CPU | local Whisper model |
| `WHISPER_MIN_VRAM_MB` | `4000` | free GPU memory needed to transcribe locally |
| `CLASSIFY_BACKEND` | `auto` | `auto` (Ollama, then Groq), `ollama` or `groq` |
| `OLLAMA_MODEL` | `qwen2.5:7b` | local judge model, if Ollama is running |
| `GROQ_CHAT_MODEL` | `openai/gpt-oss-120b` | hosted judge model |
| `GROQ_VISION_MODEL` | `qwen/qwen3.8-27b` | vision model for the frame collage |
| `WORKER_DELAY` | `20` | seconds between reels, to stay inside Instagram and Groq limits |
| `JOB_MAX_ATTEMPTS` | `3` | attempts before a job is marked failed |
| `SLOPSORT_DB` | `slopsort.db` | database path |

When Groq's free-tier rate limit is hit, the job waits and goes back in the queue without using up an attempt. Other errors are retried after 1, 5 and 30 minutes.

## Limitations

- Small cafés are often missing from OpenStreetMap, so they're pinned near the city centre.
- Speech-to-text is unreliable for South Indian languages. Those reels lean on captions, on-screen text and frames.
- The map needs an internet connection for its tiles.
- The first question downloads the search model (about 220 MB, once).

See [PLAN.md](PLAN.md) for design notes and findings.
