"""Validate a referral code against Anthropic's referral status endpoint.

``GET https://claude.ai/api/referral/code/<code>`` answers whether a pass is
still claimable. The page sits behind Cloudflare, so plain ``requests`` is
often challenged — when `curl_cffi <https://pypi.org/project/curl-cffi/>`_
is installed (``pip install claude-referral-hunter[validate]``) the request
impersonates Chrome and gets through. Without it we still try, and simply
report "unknown" instead of failing.

Optional proxy rotation (``CRH_PROXY`` / ``CRH_PROXIES_FILE``) spreads the
checks across exits, which helps against rate limits when many links arrive.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from typing import Optional

import requests

logger = logging.getLogger("claude_referral_hunter")

API_URL = "https://claude.ai/api/referral/code/{code}"
TIMEOUT = 8

# result: True = claimable, False = claimed/expired, None = could not check
Validity = Optional[bool]

try:  # Chrome TLS fingerprint — passes the Cloudflare challenge
    from curl_cffi import requests as cffi_requests
except ImportError:  # pragma: no cover - optional dependency
    cffi_requests = None

_proxies: list[str] = []
_proxies_loaded = False
_lock = threading.Lock()

# code → (result, timestamp); several notifiers may check the same link
_cache: dict[str, tuple[Validity, float]] = {}
CACHE_TTL = 600


def load_proxies(proxy: str = "", proxies_file: str = "") -> list[str]:
    """Proxy list from a single ``CRH_PROXY`` and/or a file (one per line)."""
    out: list[str] = []

    def _add(raw: str) -> None:
        raw = raw.strip()
        if raw and not raw.startswith("#"):
            out.append(raw if "://" in raw else f"http://{raw}")

    _add(proxy)
    if proxies_file and os.path.exists(proxies_file):
        with open(proxies_file, "r", encoding="utf-8") as fh:
            for line in fh:
                _add(line)
    return list(dict.fromkeys(out))


def configure(proxy: str = "", proxies_file: str = "") -> None:
    """Set the proxy pool once (called from config). Empty pool = direct."""
    global _proxies, _proxies_loaded
    with _lock:
        _proxies = load_proxies(proxy, proxies_file)
        _proxies_loaded = True


def _pick_proxy() -> Optional[dict]:
    with _lock:
        pool = list(_proxies) if _proxies_loaded else load_proxies(
            os.getenv("CRH_PROXY", ""), os.getenv("CRH_PROXIES_FILE", "proxies.txt"))
    if not pool:
        return None
    p = random.choice(pool)
    return {"http": p, "https": p}


def check_link(finding) -> Validity:
    """Validate a Finding. Only Claude has a public status endpoint — every
    other target returns None (unknown), which notifiers treat as 'open it'."""
    if getattr(finding, "target", "claude") not in ("", "claude"):
        return None
    return check(finding.code)


def check(code: str, *, attempts: int = 2) -> Validity:
    """Is ``claude.ai/referral/<code>`` still claimable? None = unknown.

    Results are cached for 10 minutes so Telegram, the browser opener and the
    desktop alerter don't each hit the endpoint for the same link.
    """
    now = time.time()
    with _lock:
        hit = _cache.get(code)
        if hit and now - hit[1] < CACHE_TTL:
            return hit[0]
    result = _check_remote(code, attempts=attempts)
    with _lock:
        _cache[code] = (result, now)
    return result


def _check_remote(code: str, *, attempts: int = 2) -> Validity:
    url = API_URL.format(code=code)
    for _ in range(max(1, attempts)):
        proxies = _pick_proxy()
        try:
            if cffi_requests is not None:
                resp = cffi_requests.get(url, impersonate="chrome", proxies=proxies, timeout=TIMEOUT)
            else:
                resp = requests.get(url, proxies=proxies, timeout=TIMEOUT,
                                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                                                           "Chrome/126.0.0.0 Safari/537.36"})
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    for key in ("is_valid", "valid", "claimable", "available"):
                        if key in data:
                            return bool(data[key])
                    status = str(data.get("status", "")).lower()
                    if status in ("valid", "active", "available", "claimable"):
                        return True
                    if status in ("claimed", "expired", "used", "invalid", "redeemed"):
                        return False
                return None
            if resp.status_code in (404, 410):
                return False
        except Exception as exc:
            logger.debug("validate %s failed: %s", code, exc)
    return None
