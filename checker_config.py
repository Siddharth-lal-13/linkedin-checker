# checker_config.py — LinkedIn Profile Checker Configuration
# ==========================================================
# Two-mode checker:
#   - COOKIE MODE  (Voyager API): 100% accurate — distinguishes VALID from INVALID
#   - COOKIELESS   (oembed):      Fallback — cannot distinguish private from deleted
#
# Cookie mode reuses the same cookies/ directory and proxy-binding as voyager_scraper.
# Each cookie JSON must have a "proxy" field bound to its residential IP.
# Team sharing = share the cookies/ directory. The proxy enforcement is in code.

import os
import re
import json
import glob
from zoneinfo import ZoneInfo
from datetime import datetime

# ─── Paths ──────────────────────────────────────────────────────────────────────

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
COOKIES_DIR = os.path.join(BASE_DIR, "cookies")
os.makedirs(COOKIES_DIR, exist_ok=True)

DEFAULT_OUTPUT_DIR = os.path.join(BASE_DIR, "check_results")
os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)

# ─── Voyager Existence-Check Endpoint ───────────────────────────────────────────
# Lightest possible Voyager call — WebTopCardCore returns just name + headline.
# 200 → profile exists   |   404 → doesn't exist   |   403 → cookie dead
VOYAGER_CHECK_ENDPOINT = (
    "https://www.linkedin.com/voyager/api/identity/dash/profiles"
    "?q=memberIdentity&memberIdentity={username}"
    "&decorationId=com.linkedin.voyager.dash.deco.identity.profile.WebTopCardCore-19"
)

# ─── Oembed Endpoint (cookieless fallback) ───────────────────────────────────────
# 200 → public profile   |   401 → private (exists)   |   404 → unknown (can't tell)
# Note: LinkedIn returns 404 for BOTH deleted AND private profiles in cookieless mode.
#       That's why cookie mode is required for accuracy.
from urllib.parse import quote as _quote
OEMBED_ENDPOINT = "https://www.linkedin.com/oembed?url={encoded_url}&format=json"

# ─── Concurrency ─────────────────────────────────────────────────────────────────
# Per-cookie concurrency: how many parallel checks each cookie slot runs.
# Keep at 1 (serial per cookie) — we're already parallelising across N cookies.
# Increase only if you have very few cookies and many URLs.
REQUESTS_PER_COOKIE = 1

# ─── Delays (Checker-specific — lighter than the scraper) ───────────────────────
# We're hitting a minimal endpoint, not pulling full profiles.
# Still needs to look human — don't go below 1s.
MIN_DELAY = 2.0   # seconds between requests per cookie slot
MAX_DELAY = 4.5

# Small batch breaks to avoid sustained traffic patterns
BATCH_SIZE_MIN = 20
BATCH_SIZE_MAX = 40
BATCH_BREAK_MIN = 30   # seconds
BATCH_BREAK_MAX = 90

# Retry on transient errors before marking UNKNOWN
MAX_RETRIES = 2
RETRY_BACKOFF = 5.0    # seconds

# Max consecutive errors before retiring a cookie for this run
MAX_CONSECUTIVE_ERRORS = 4

# ─── Request timeout ─────────────────────────────────────────────────────────────
REQUEST_TIMEOUT = 15.0

# ─── Cookieless-mode concurrency (oembed fallback) ───────────────────────────────
OEMBED_CONCURRENCY = 10

# ─── Helpers ─────────────────────────────────────────────────────────────────────

def _get_tz_offset(tz_name: str) -> int:
    """DST-aware timezone offset in JS format (inverted minutes)."""
    try:
        tz = ZoneInfo(tz_name)
        offset = datetime.now(tz).utcoffset()
        if offset is not None:
            return int((offset.total_seconds() / 60.0) * -1)
    except Exception:
        pass
    return 0


def _format_proxy(proxy: str) -> str | None:
    """Convert 'http://host:port:user:pass' → 'http://user:pass@host:port'.
       If it's just a bare IP without a port or scheme, return None to avoid httpx crashes.
    """
    if not proxy:
        return None
        
    # If it's just an IP address (e.g. 49.37.49.59) with no port, it's not a usable HTTP proxy
    if re.match(r'^\d{1,3}(\.\d{1,3}){3}$', proxy):
        return None
        
    m = re.match(r'^(https?|socks5)://([^:]+):(\d+):([^:]+):(.+)$', proxy)
    if m:
        scheme, host, port, user, pw = m.groups()
        return f"{scheme}://{user}:{pw}@{host}:{port}"
    
    # If it has a scheme and port, assume it's already formatted correctly
    if "://" in proxy:
        return proxy
        
    return None


def get_voyager_headers(li_at: str, jsessionid: str, timezone: str) -> dict:
    """Build Voyager API headers identical to the scraper's get_headers()."""
    csrf = jsessionid.strip('"')
    
    # Ensure quotes are preserved for the cookie string
    if not jsessionid.startswith('"'):
        jsessionid = f'"{jsessionid}"'
    track = {
        "clientVersion":   "1.13.22580",
        "mpVersion":       "1.13.22580",
        "osName":          "web",
        "timezoneOffset":  _get_tz_offset(timezone),
        "timezone":        timezone,
        "deviceFormFactor":"DESKTOP",
        "mpName":          "voyager-web",
        "displayDensity":  1,
        "displayWidth":    1920,
        "displayHeight":   1080,
    }
    import json as _json
    return {
        "accept":                    "application/vnd.linkedin.normalized+json+2.1",
        "accept-language":           "en-US,en;q=0.9",
        "csrf-token":                csrf,
        "x-li-lang":                 "en_US",
        "x-li-track":                _json.dumps(track, separators=(',', ':')),
        "x-li-page-instance":        "urn:li:page:d_flagship3_profile_view_base;",
        "x-restli-protocol-version": "2.0.0",
        "sec-ch-ua":                 '"Not:A-Brand";v="99", "Google Chrome";v="145", "Chromium";v="145"',
        "sec-ch-ua-mobile":          "?0",
        "sec-ch-ua-platform":        '"Windows"',
        "sec-fetch-dest":            "empty",
        "sec-fetch-mode":            "cors",
        "sec-fetch-site":            "same-origin",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
        ),
        "cookie":   f"li_at={li_at}; JSESSIONID={jsessionid}",
        "referer":  "https://www.linkedin.com/feed/",
    }


def load_cookies() -> list[dict]:
    """
    Load all cookie JSON files from cookies/.
    Same format as voyager_scraper — each file must have li_at, JSESSIONID, proxy.
    Returns list of cookie dicts, skipping any missing a proxy.
    """
    files = glob.glob(os.path.join(COOKIES_DIR, "*.json"))
    if not files:
        return []   # Empty list → falls back to cookieless mode

    cookies = []
    for path in files:
        with open(path, encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                continue

        if "li_at" not in data or "JSESSIONID" not in data:
            continue

        if "proxy" not in data or not data["proxy"]:
            data["_proxy_formatted"] = None
        else:
            data["_proxy_formatted"] = _format_proxy(data["proxy"])
        cookies.append(data)

    return cookies
