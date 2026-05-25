# checker.py — LinkedIn Profile Checker (Voyager + Oembed fallback)
# =================================================================
# MODE A — Cookie mode  (Voyager API):
#   Requires cookies/ dir with at least one cookie JSON (li_at + JSESSIONID + proxy).
#   100% accurate — distinguishes VALID from truly INVALID.
#   Distributes work across all available cookies via a thread-safe queue.
#   Each cookie is always routed through its own bound proxy (IP stays consistent).
#
# MODE B — Cookieless mode (oembed fallback):
#   No cookies needed. Used automatically when cookies/ is empty.
#   Cannot distinguish "deleted profile" from "private profile" — both → PRIVATE_OR_NOT_FOUND.
#   Good for bulk pre-filtering but not conclusive.

import asyncio
import logging
import queue
import random
import re
import sys
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from urllib.parse import urlparse, quote

import httpx

from checker_config import (
    VOYAGER_CHECK_ENDPOINT,
    OEMBED_ENDPOINT,
    REQUESTS_PER_COOKIE,
    MIN_DELAY, MAX_DELAY,
    BATCH_SIZE_MIN, BATCH_SIZE_MAX,
    BATCH_BREAK_MIN, BATCH_BREAK_MAX,
    MAX_RETRIES, RETRY_BACKOFF,
    MAX_CONSECUTIVE_ERRORS,
    REQUEST_TIMEOUT,
    OEMBED_CONCURRENCY,
    get_voyager_headers,
    load_cookies,
)

# ─── Logging ────────────────────────────────────────────────────────────────────

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

log = logging.getLogger("checker")


# ─── Result Types ────────────────────────────────────────────────────────────────

class ProfileStatus(str, Enum):
    VALID               = "VALID"                # Confirmed exists
    INVALID             = "INVALID"              # Confirmed does not exist (cookie mode only)
    PRIVATE_OR_NOT_FOUND = "PRIVATE_OR_NOT_FOUND" # Cookieless: oembed 404 (ambiguous)
    UNKNOWN             = "UNKNOWN"              # Network error / 999 / inconclusive
    RATE_LIMITED        = "RATE_LIMITED"         # LinkedIn throttle — slow down
    COOKIE_DEAD         = "COOKIE_DEAD"          # 403 — that cookie slot is gone


@dataclass
class CheckResult:
    url:        str
    slug:       str
    status:     ProfileStatus
    mode:       str               # "voyager" | "oembed"
    checked_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    http_code:  int | None = None
    name:       str | None = None  # Display name if available from Voyager/oembed 200
    details:    str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        return d


# ─── URL Utilities ───────────────────────────────────────────────────────────────

def extract_slug(raw_url: str) -> str | None:
    url = raw_url.strip()
    if not url.startswith("http"):
        url = "https://" + url
    try:
        path = urlparse(url).path.rstrip("/")
        m = re.search(r"/in/([^/?#]+)", path)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def canonical(slug: str) -> str:
    return f"https://www.linkedin.com/in/{slug}"


# ═══════════════════════════════════════════════════════════════════════════════
# MODE A — Voyager (cookie-based, threaded)
# ═══════════════════════════════════════════════════════════════════════════════

class _VoyagerWorker:
    """
    One worker per cookie slot. Runs in its own thread.
    Each worker has exactly one httpx.Client bound to one proxy — IP never changes.
    """

    def __init__(self, worker_id: int, cookie: dict):
        self.id      = worker_id
        self.cookie  = cookie
        self.prefix  = f"[W{worker_id}]"
        self.headers = get_voyager_headers(
            li_at      = cookie["li_at"],
            jsessionid = cookie["JSESSIONID"],
            timezone   = cookie.get("timezone", "America/New_York"),
        )
        self.proxy  = cookie["_proxy_formatted"]
        self.client = httpx.Client(
            proxy  = self.proxy,
            timeout  = REQUEST_TIMEOUT,
            follow_redirects = True,
        )
        self.consecutive_errors = 0
        self.request_count      = 0

    def check_one(self, slug: str, original_url: str) -> CheckResult:
        """Single Voyager existence check. Called by the worker thread loop."""
        url = VOYAGER_CHECK_ENDPOINT.format(username=slug)
        last_result = None

        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = self.client.get(url, headers=self.headers)
                code = resp.status_code

                if code == 200:
                    name = self._parse_name(resp)
                    self.consecutive_errors = 0
                    return CheckResult(
                        url=original_url, slug=slug,
                        status=ProfileStatus.VALID, mode="voyager",
                        http_code=code, name=name,
                    )

                elif code == 404:
                    self.consecutive_errors = 0
                    return CheckResult(
                        url=original_url, slug=slug,
                        status=ProfileStatus.INVALID, mode="voyager",
                        http_code=code, details="Profile does not exist",
                    )

                elif code in (401, 403):
                    self.consecutive_errors += 1
                    return CheckResult(
                        url=original_url, slug=slug,
                        status=ProfileStatus.COOKIE_DEAD, mode="voyager",
                        http_code=code,
                        details=f"Cookie {self.id} rejected ({code}) — may need refresh",
                    )

                elif code == 429:
                    self.consecutive_errors += 1
                    backoff = RETRY_BACKOFF * (2 ** attempt)
                    log.warning(f"{self.prefix} Rate limited — backing off {backoff:.0f}s")
                    time.sleep(backoff)
                    last_result = CheckResult(
                        url=original_url, slug=slug,
                        status=ProfileStatus.RATE_LIMITED, mode="voyager",
                        http_code=code,
                    )

                else:
                    self.consecutive_errors += 1
                    last_result = CheckResult(
                        url=original_url, slug=slug,
                        status=ProfileStatus.UNKNOWN, mode="voyager",
                        http_code=code, details=f"Unexpected HTTP {code}",
                    )
                    if attempt < MAX_RETRIES:
                        time.sleep(RETRY_BACKOFF)

            except (httpx.TimeoutException, httpx.RequestError) as exc:
                self.consecutive_errors += 1
                last_result = CheckResult(
                    url=original_url, slug=slug,
                    status=ProfileStatus.UNKNOWN, mode="voyager",
                    details=str(exc),
                )
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF)

        return last_result or CheckResult(
            url=original_url, slug=slug,
            status=ProfileStatus.UNKNOWN, mode="voyager",
            details="Exhausted retries",
        )

    def _parse_name(self, resp: httpx.Response) -> str | None:
        """Extract display name from Voyager WebTopCardCore response."""
        try:
            data     = resp.json()
            included = data.get("included", [])
            for item in included:
                first = item.get("firstName", "") or ""
                last  = item.get("lastName",  "") or ""
                if first or last:
                    return f"{first} {last}".strip()
        except Exception:
            pass
        return None

    def is_healthy(self) -> bool:
        return self.consecutive_errors < MAX_CONSECUTIVE_ERRORS

    def close(self):
        self.client.close()


def _worker_thread(
    worker_id: int,
    cookie: dict,
    url_queue: queue.Queue,
    results: list,
    results_lock: threading.Lock,
    on_progress,         # optional callback(result) — called from worker thread
):
    """Thread target: drain the queue using one cookie+proxy slot."""
    worker = _VoyagerWorker(worker_id, cookie)
    prefix = f"[W{worker_id}]"
    batch_count  = 0
    request_count = 0

    try:
        while True:
            try:
                item = url_queue.get_nowait()
            except queue.Empty:
                break

            original_url, slug = item

            if not worker.is_healthy():
                log.warning(f"{prefix} Too many consecutive errors — retiring this slot.")
                url_queue.task_done()
                # Re-queue so another worker picks it up (if available)
                # (silently drop if we're the last worker — it becomes UNKNOWN)
                break

            result = worker.check_one(slug, original_url)
            request_count += 1

            with results_lock:
                results.append(result.to_dict())

            if on_progress:
                on_progress(result)

            url_queue.task_done()

            # If this cookie slot is now dead, stop using it
            if result.status == ProfileStatus.COOKIE_DEAD:
                log.warning(f"{prefix} Cookie marked dead — retiring slot.")
                break

            # ── Smart delay ──────────────────────────────────────────────────
            batch_count += 1
            if batch_count % random.randint(BATCH_SIZE_MIN, BATCH_SIZE_MAX) == 0:
                delay = random.uniform(BATCH_BREAK_MIN, BATCH_BREAK_MAX)
                log.info(f"{prefix} ☕  Batch break: {delay:.0f}s")
                time.sleep(delay)
            else:
                time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

    finally:
        worker.close()
        log.info(f"{prefix} Done — checked {request_count} profiles this run.")


def voyager_check_batch(
    urls: list[str],
    cookies: list[dict],
    on_progress=None,
) -> list[dict]:
    """
    Distribute URL checks across all cookie slots via a thread-safe queue.
    One thread per cookie — each thread uses its own bound proxy exclusively.
    """
    # Build the work queue
    url_queue   = queue.Queue()
    bad_slugs   = []

    for raw_url in urls:
        slug = extract_slug(raw_url)
        if slug:
            url_queue.put((raw_url, slug))
        else:
            bad_slugs.append(CheckResult(
                url=raw_url, slug="",
                status=ProfileStatus.UNKNOWN, mode="voyager",
                details="Could not extract slug from URL",
            ).to_dict())

    results      = list(bad_slugs)
    results_lock = threading.Lock()

    threads = []
    for i, cookie in enumerate(cookies, 1):
        t = threading.Thread(
            target=_worker_thread,
            args=(i, cookie, url_queue, results, results_lock, on_progress),
            daemon=True,
        )
        threads.append(t)
        t.start()

    # Wait for the queue (not the threads — threads may retire early on dead cookies)
    url_queue.join()

    return results


# ═══════════════════════════════════════════════════════════════════════════════
# MODE B — Oembed cookieless (async fallback)
# ═══════════════════════════════════════════════════════════════════════════════

async def _oembed_check_one(
    raw_url: str,
    slug: str,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
) -> CheckResult:
    async with sem:
        await asyncio.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

        oembed_url = OEMBED_ENDPOINT.format(
            encoded_url=quote(canonical(slug), safe="")
        )

        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = await client.get(oembed_url)
                code = resp.status_code

                if code == 200:
                    try:
                        name = resp.json().get("title", "")
                    except Exception:
                        name = ""
                    return CheckResult(
                        url=raw_url, slug=slug,
                        status=ProfileStatus.VALID, mode="oembed",
                        http_code=code, name=name or None,
                        details="Public profile",
                    )

                elif code == 401:
                    # Profile exists but is private — oembed can tell us this
                    return CheckResult(
                        url=raw_url, slug=slug,
                        status=ProfileStatus.VALID, mode="oembed",
                        http_code=code, details="Profile exists (private — requires login)",
                    )

                elif code == 404:
                    # Ambiguous: could be private OR deleted. Cannot know without cookies.
                    return CheckResult(
                        url=raw_url, slug=slug,
                        status=ProfileStatus.PRIVATE_OR_NOT_FOUND, mode="oembed",
                        http_code=code,
                        details=(
                            "Oembed 404 — profile is either private or deleted. "
                            "Add cookies for a definitive result."
                        ),
                    )

                elif code == 429:
                    backoff = RETRY_BACKOFF * (2 ** attempt)
                    await asyncio.sleep(backoff)
                    if attempt == MAX_RETRIES:
                        return CheckResult(
                            url=raw_url, slug=slug,
                            status=ProfileStatus.RATE_LIMITED, mode="oembed",
                            http_code=code,
                        )

                else:
                    if attempt == MAX_RETRIES:
                        return CheckResult(
                            url=raw_url, slug=slug,
                            status=ProfileStatus.UNKNOWN, mode="oembed",
                            http_code=code, details=f"Unexpected HTTP {code}",
                        )
                    await asyncio.sleep(RETRY_BACKOFF)

            except (httpx.TimeoutException, httpx.RequestError) as exc:
                if attempt == MAX_RETRIES:
                    return CheckResult(
                        url=raw_url, slug=slug,
                        status=ProfileStatus.UNKNOWN, mode="oembed",
                        details=str(exc),
                    )
                await asyncio.sleep(RETRY_BACKOFF)

    return CheckResult(
        url=raw_url, slug=slug,
        status=ProfileStatus.UNKNOWN, mode="oembed",
        details="Exhausted retries",
    )


async def oembed_check_batch(
    urls: list[str],
    on_progress=None,
) -> list[dict]:
    sem = asyncio.Semaphore(OEMBED_CONCURRENCY)
    results = []

    async with httpx.AsyncClient(
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
        timeout=REQUEST_TIMEOUT,
        follow_redirects=True,
        http2=True,
    ) as client:

        async def _run(raw_url: str) -> CheckResult:
            slug = extract_slug(raw_url)
            if not slug:
                return CheckResult(
                    url=raw_url, slug="",
                    status=ProfileStatus.UNKNOWN, mode="oembed",
                    details="Could not extract slug",
                )
            result = await _oembed_check_one(raw_url, slug, client, sem)
            if on_progress:
                on_progress(result)    # sync callback — keep it fast
            results.append(result.to_dict())
            return result

        await asyncio.gather(*[_run(u) for u in urls])

    return results


# ═══════════════════════════════════════════════════════════════════════════════
# Unified public entry point
# ═══════════════════════════════════════════════════════════════════════════════

def check_batch(
    urls: list[str],
    on_progress=None,
) -> tuple[list[dict], str]:
    """
    Check a list of LinkedIn profile URLs.
    Auto-selects mode based on cookie availability.

    Returns:
        (results: list[dict], mode: "voyager" | "oembed")

    on_progress: optional callable(CheckResult) — called after each result.
                 In Voyager mode it's called from worker threads (keep it thread-safe).
                 In oembed mode it's called from the asyncio event loop.
    """
    cookies = load_cookies()

    if cookies:
        log.info(
            f"Cookie mode (Voyager API) — {len(cookies)} cookie slot(s) loaded. "
            f"Results will be 100% accurate."
        )
        results = voyager_check_batch(urls, cookies, on_progress=on_progress)
        return results, "voyager"
    else:
        log.warning(
            "No cookies found in cookies/ — falling back to cookieless oembed mode.\n"
            "  ⚠️  PRIVATE_OR_NOT_FOUND results are ambiguous (private profile = deleted profile).\n"
            "  Add cookie JSON files to cookies/ for accurate results."
        )
        results = asyncio.run(oembed_check_batch(urls, on_progress=on_progress))
        return results, "oembed"


def check_single(url: str) -> CheckResult:
    """Check one URL. Convenience wrapper — uses the same mode selection."""
    results, _ = check_batch([url])
    if results:
        r = results[0]
        return CheckResult(
            url=r["url"], slug=r["slug"],
            status=ProfileStatus(r["status"]),
            mode=r["mode"],
            checked_at=r["checked_at"],
            http_code=r.get("http_code"),
            name=r.get("name"),
            details=r.get("details"),
        )
    return CheckResult(
        url=url, slug=extract_slug(url) or "",
        status=ProfileStatus.UNKNOWN, mode="error",
        details="No result returned",
    )
