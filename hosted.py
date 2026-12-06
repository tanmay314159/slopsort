"""Shared HTTP helper for hosted APIs (Groq) with rate-limit handling.

On 429 the call waits for the server's retry-after (capped) and tries again a few times.
If it is still limited, it raises RateLimited so the worker can requeue the reel for later
instead of marking it failed.
"""
import os
import re
import sys
import time

import requests

import config  # noqa: F401  (loads .env)

MAX_WAIT = float(os.getenv("RATE_LIMIT_MAX_WAIT", "90"))  # seconds to wait inside one call
RETRIES = int(os.getenv("RATE_LIMIT_RETRIES", "2"))


class RateLimited(Exception):
    def __init__(self, message, retry_after=60.0):
        super().__init__(message)
        self.retry_after = retry_after


def retry_after(resp):
    header = resp.headers.get("retry-after")
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    # Groq also says "Please try again in 1m2.5s" / "in 12.3s" in the message.
    m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", resp.text)
    if m:
        return int(m.group(1) or 0) * 60 + float(m.group(2))
    return 30.0


def post(url, name="API", **kwargs):
    """requests.post that retries rate limits; raises RateLimited or RuntimeError on failure."""
    for attempt in range(RETRIES + 1):
        resp = requests.post(url, **kwargs)
        if resp.status_code != 429:
            if not resp.ok:
                raise RuntimeError(f"{name} {resp.status_code}: {resp.text[:300]}")
            return resp
        wait = retry_after(resp)
        if attempt == RETRIES or wait > MAX_WAIT:
            raise RateLimited(f"{name} rate limited: {resp.text[:200]}", retry_after=wait)
        print(f"{name} rate limited, waiting {wait:.0f}s", file=sys.stderr, flush=True)
        time.sleep(wait + 1)
        # Re-send file uploads from the start.
        for f in (kwargs.get("files") or {}).values():
            if isinstance(f, tuple) and hasattr(f[1], "seek"):
                f[1].seek(0)
