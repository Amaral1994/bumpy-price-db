"""Disk-cached HTTP with jittered backoff.

Upstream reference files are large (the Xetra instrument file is ~5 MB) and some hosts
rate-limit aggressively — Wikipedia returned 429 during development. Everything here is
cached to .cache/ so a re-run of the seed build costs no upstream requests.
"""

from __future__ import annotations

import hashlib
import random
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

CACHE_DIR = Path(".cache")
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# Wikimedia's automated-access policy asks for a descriptive agent, not a browser string.
# Sending the browser UA above is what earned us HTTP 429s during development.
WIKIMEDIA_UA = "bumpy-price-db/0.1 (instrument universe seed; contact via repo) requests"
RETRY_STATUS = {429, 500, 502, 503, 504}

# Minimum seconds between requests to the same host.
HOST_INTERVAL = {"en.wikipedia.org": 2.0, "api.nasdaq.com": 0.5}
_last_hit: dict[str, float] = {}


def _throttle(url: str) -> None:
    host = urlparse(url).netloc
    gap = HOST_INTERVAL.get(host)
    if not gap:
        return
    wait = gap - (time.time() - _last_hit.get(host, 0.0))
    if wait > 0:
        time.sleep(wait)
    _last_hit[host] = time.time()


def default_ua(url: str) -> str:
    return WIKIMEDIA_UA if "wikipedia.org" in urlparse(url).netloc else UA


def _cache_path(key: str) -> Path:
    return CACHE_DIR / f"{hashlib.sha256(key.encode()).hexdigest()[:20]}.bin"


def fetch(
    url: str,
    *,
    method: str = "GET",
    data: dict | None = None,
    json_body: list | dict | None = None,
    headers: dict | None = None,
    cache: bool = True,
    max_age: float = 86_400,
    attempts: int = 5,
    timeout: int = 90,
) -> bytes:
    """Fetch a URL, caching the body on disk. Retries RETRY_STATUS with jittered backoff."""
    key = f"{method} {url} {sorted((data or {}).items())} {json_body!r}"
    path = _cache_path(key)
    if cache and path.exists() and (time.time() - path.stat().st_mtime) < max_age:
        return path.read_bytes()

    hdrs = {
        "User-Agent": default_ua(url),
        "Accept": "application/json, text/html, */*",
        **(headers or {}),
    }
    last = None
    for attempt in range(attempts):
        try:
            _throttle(url)
            r = requests.request(
                method, url, data=data, json=json_body, headers=hdrs, timeout=timeout
            )
            if r.status_code in RETRY_STATUS:
                last = f"HTTP {r.status_code}"
                if retry_after := r.headers.get("retry-after"):
                    try:
                        time.sleep(min(float(retry_after) + 1, 60))
                    except ValueError:
                        pass
                raise requests.HTTPError(last)
            r.raise_for_status()
            if cache:
                CACHE_DIR.mkdir(exist_ok=True)
                path.write_bytes(r.content)
            return r.content
        except (requests.RequestException, OSError) as exc:
            last = last or repr(exc)
            if attempt == attempts - 1:
                break
            # jittered exponential backoff: 4, 8, 16, 32 s (+/- 40%)
            delay = 4.0 * (2**attempt)
            time.sleep(delay * random.uniform(0.6, 1.4))
    raise RuntimeError(f"fetch failed after {attempts} attempts: {url} ({last})")
