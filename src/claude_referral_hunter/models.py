"""Findings and the pure helpers around them (link extraction, dedup key, time)."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

# Claude referral / invite URL shapes. Codes are case-sensitive.
REFERRAL_RE = re.compile(
    r"https?://(?:www\.)?claude\.(?:ai|com)/(?:referral|r|invite)/[A-Za-z0-9_\-]+",
    re.IGNORECASE,
)
_CODE_RE = re.compile(r"claude\.(ai|com)/(referral|r|invite)/([A-Za-z0-9_\-]+)", re.IGNORECASE)

# ── hunt targets ───────────────────────────────────────────────────────
# name → (url regex with one code group, human label). First-come-first-served
# links people drop publicly and that die within seconds.
TARGETS: dict[str, tuple[re.Pattern, str]] = {
    "claude": (_CODE_RE, "Claude pass"),
    "nitro": (re.compile(r"discord(?:\.gift|\.com/gifts?|\.gg/gifts?)/([A-Za-z0-9_\-]+)", re.IGNORECASE),
              "Discord Nitro"),
    "canva": (re.compile(r"canva\.com/brand/join\?([A-Za-z0-9_=&%\-]+)", re.IGNORECASE), "Canva Pro"),
    "perplexity": (re.compile(
        r"perplexity\.ai/(?:pro\?referral_code=|invite/|r/)([A-Za-z0-9_\-]+)", re.IGNORECASE),
        "Perplexity Pro"),
    "chatgpt": (re.compile(
        r"(?:chatgpt\.com|chat\.openai\.com)/rf/([A-Za-z0-9_\-]+)", re.IGNORECASE),
        "ChatGPT invite"),
    "grok": (re.compile(
        r"grok\.com/refer(?:/bot)?\?code=([A-Za-z0-9_\-]+)", re.IGNORECASE),
        "Grok / X Premium trial"),
    "gemini": (re.compile(
        r"g\.co/g1referral/([A-Za-z0-9_\-]+)", re.IGNORECASE),
        "Google AI Pro invite"),
    # pseudo-target: glitch deals / promos have no magic URL — the deals source
    # creates findings pointing at the post itself. Regex never matches.
    "deal": (re.compile(r"(?!)"), "Bon plan / deal"),
}
_BARE_URL_RE = {
    "gemini": re.compile(r"(?<![\w./])g\.co/g1referral/[A-Za-z0-9_\-]+", re.IGNORECASE),
    "chatgpt": re.compile(
        r"(?<![\w./])(?:chatgpt\.com|chat\.openai\.com)/rf/[A-Za-z0-9_\-]+", re.IGNORECASE),
    "grok": re.compile(r"(?<![\w./])grok\.com/refer(?:/bot)?\?code=[A-Za-z0-9_\-]+", re.IGNORECASE),
}
_URL_RE = {
    name: re.compile(r"https?://(?:www\.)?" + pattern.pattern, re.IGNORECASE)
    for name, (pattern, _label) in TARGETS.items()
}
_enabled: set[str] = set(TARGETS)


def set_targets(names: list[str]) -> None:
    """Restrict which targets are hunted (CRH_TARGETS). Unknown names ignored."""
    global _enabled
    chosen = {n for n in names if n in TARGETS}
    _enabled = chosen or set(TARGETS)


def enabled_targets() -> set[str]:
    return set(_enabled)


def target_of(url: str) -> str:
    for name in _enabled:
        if _URL_RE[name].search(url or ""):
            return name
        bare = _BARE_URL_RE.get(name)
        if bare and bare.search(url or ""):
            return name
    return "claude"

# Post text that tells you the pass is already gone — don't notify for these.
CLAIMED_RE = re.compile(
    r"\b(claimed|redeemed|expired|gone already|already (?:gone|taken|used|claimed)|"
    r"no longer (?:valid|available)|all (?:passes|codes) (?:are )?(?:gone|taken|used))\b",
    re.IGNORECASE,
)


def extract_links(text: str) -> list[str]:
    """Unique target URLs in ``text`` (trailing punctuation dropped)."""
    seen: set[str] = set()
    out: list[str] = []
    for name in TARGETS:
        if name not in _enabled:
            continue
        for match in _URL_RE[name].finditer(text or ""):
            url = match.group(0).rstrip(").,;!?\"'")
            if url not in seen:
                seen.add(url)
                out.append(url)
    for name, bare in _BARE_URL_RE.items():
        if name not in _enabled:
            continue
        for match in bare.finditer(text or ""):
            url = "https://" + match.group(0).rstrip(").,;!?\"'")
            if url not in seen:
                seen.add(url)
                out.append(url)
    return out


def referral_key(url: str) -> str:
    """Dedup basis ``<kind>/<code>``: the same code shared twice counts once."""
    m = _CODE_RE.search(url or "")
    if m:
        return f"{m.group(2).lower()}/{m.group(3)}"
    for name, (pattern, _label) in TARGETS.items():
        if name == "claude":
            continue
        m2 = pattern.search(url or "")
        if m2:
            return f"{name}/{m2.group(1)}"
    return (url or "").lower()


def canonical_url(url: str) -> str:
    m = _CODE_RE.search(url or "")
    if not m:
        return url
    return f"https://claude.{m.group(1).lower()}/{m.group(2).lower()}/{m.group(3)}"


def parse_ts(value: Any) -> Optional[float]:
    """Epoch seconds from epoch numbers, ISO 8601 or RFC 822 strings; else None."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text.isdigit():
        return float(text)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    # Threads/Graph API style: 2026-10-12T14:00:00+0000
    try:
        dt = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z")
        return dt.timestamp()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, IndexError):
        return None


@dataclass
class Finding:
    """One referral link spotted by a source."""

    url: str
    source: str
    context: str = ""
    posted_ts: Optional[float] = None
    author: str = ""
    permalink: str = ""
    extra: dict = field(default_factory=dict)
    target: str = ""

    def __post_init__(self) -> None:
        self.url = canonical_url(self.url)
        if not self.target:
            self.target = target_of(self.url)

    @property
    def key(self) -> str:
        return hashlib.sha1(referral_key(self.url).encode()).hexdigest()

    @property
    def code(self) -> str:
        return referral_key(self.url).split("/", 1)[-1]

    def age_sec(self, now: Optional[float] = None) -> Optional[float]:
        if self.posted_ts is None:
            return None
        return (now if now is not None else time.time()) - self.posted_ts

    def is_fresh(self, max_age_sec: float, allow_undated: bool = False, now: Optional[float] = None) -> bool:
        age = self.age_sec(now)
        if age is None:
            return allow_undated
        return -60 <= age <= max_age_sec  # small negative tolerance for clock skew

    def looks_claimed(self) -> bool:
        """The surrounding text already says the pass is gone."""
        return bool(CLAIMED_RE.search(self.context or ""))

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "code": self.code,
            "source": self.source,
            "target": self.target,
            "context": self.context,
            "posted_ts": self.posted_ts,
            "age_sec": None if self.posted_ts is None else round(self.age_sec() or 0),
            "author": self.author,
            "permalink": self.permalink,
            "resale": (self.extra or {}).get("resale"),
        }
