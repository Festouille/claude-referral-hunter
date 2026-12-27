"""Resale hints for glitch deals: bought ~X €, resells ~Y €, margin ~Z €.

Leboncoin/eBay block scrapers (403/captcha), so prices are estimated from
search-result snippets (leboncoin/ebay/comparison pages indexed by
DuckDuckGo) and shown only when several coherent prices agree. Best effort:
no line is better than a made-up number — every failure path returns None.
"""

from __future__ import annotations

import re
import statistics

import requests

from .models import Finding

_EUR_RE = re.compile(r"(\d+(?:[.,]\d{1,2})?)\s*(?:€|EUR\b|euros?\b)", re.IGNORECASE)
_USD_RE = re.compile(r"(\d+(?:[.,]\d{1,2})?)\s*(?:\$|USD\b|dollars?\b)", re.IGNORECASE)
_CTS_RE = re.compile(r"(\d+)\s*(?:cts|ctts|centimes?)\b", re.IGNORECASE)
_USD_TO_EUR = 0.92

# Words that describe the deal, not the product — stripped before searching.
_JUNK = {
    "price", "error", "pricing", "glitch", "deal", "deals", "bon", "plan", "promo",
    "erreur", "de", "prix", "gratuit", "offert", "free", "for", "the", "a", "an",
    "low", "lowest", "baisse", "漏洞价", "羊毛", "低价", "错误", "京东", "淘宝",
}
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_BRACKET_RE = re.compile(r"[【\[［（(][^】\]］）)]{0,40}[】\]］）)]")


def _num(text: str) -> float:
    return float(text.replace("\xa0", "").replace(" ", "").replace(",", "."))


def extract_buy_price(text: str) -> float | None:
    """Euro price (or converted $ / centimes) mentioned in the post, if any."""
    m = _CTS_RE.search(text or "")
    if m:
        return int(m.group(1)) / 100.0
    m = _EUR_RE.search(text or "")
    if m:
        value = _num(m.group(1))
        return value if 0 < value <= 20000 else None
    m = _USD_RE.search(text or "")
    if m:
        value = _num(m.group(1)) * _USD_TO_EUR
        return value if 0 < value <= 20000 else None
    return None


def clean_product(text: str) -> str:
    """Product search terms from a post title: deal words and prices removed."""
    text = _URL_RE.sub(" ", text or "")
    text = _BRACKET_RE.sub(" ", text)
    text = _EUR_RE.sub(" ", text)
    text = _USD_RE.sub(" ", text)
    text = _CTS_RE.sub(" ", text)
    tokens = []
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-+]*|[\u4e00-\u9fff]+", text):
        if tok.lower() in _JUNK or tok.lower() in {"gb", "go", "mb", "tb", "cm", "mm"}:
            continue
        if tok.isdigit() and len(tok) > 4:  # leftover year/price fragment, not a model no.
            continue
        tokens.append(tok)
    return " ".join(tokens[:6]).strip()


def _ddg_prices(query: str) -> list[float]:
    """Euro prices found in DuckDuckGo result snippets for ``query``."""
    try:
        resp = requests.get(
            "https://html.duckduckgo.com/html/", params={"q": query}, timeout=6,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"})
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(resp.text, "html.parser")
        out: list[float] = []
        for el in soup.select(".result__snippet, .result__a"):
            for m in _EUR_RE.finditer(el.get_text(" ", strip=True)):
                out.append(_num(m.group(1)))
        return out
    except Exception:
        return []


def _median_coherent(prices: list[float]) -> float | None:
    """Median resale price, or None when there is not enough agreement."""
    vals = [p for p in prices if 2 <= p <= 20000]
    if len(vals) < 2:
        return None
    med = statistics.median(vals)
    keep = [p for p in vals if 0.35 * med <= p <= 2.8 * med]
    if len(keep) < 2:
        return None
    return float(statistics.median(keep))


_cache: dict = {}


def estimate_resale(text: str, fetch=_ddg_prices) -> tuple[float | None, float | None]:
    """(buy price, resale price) estimated from post text; either may be None."""
    buy = extract_buy_price(text)
    product = clean_product(text)
    if len(product) < 3:
        return buy, None
    if product in _cache:
        return buy, _cache[product]
    prices: list[float] = []
    for query in (f"leboncoin {product} occasion prix", f'"{product}" occasion "€"'):
        prices.extend(fetch(query))
    resale = _median_coherent(prices)
    _cache[product] = resale
    return buy, resale


def resale_line(buy: float | None, resale: float | None) -> str | None:
    """Human line for Discord/Telegram, or None when there is nothing to show."""
    if resale is None:
        return None
    if buy is not None and resale > buy:
        return f"Acheté ~{buy:.2f} € · occasion ~{resale:.0f} € · marge ~{resale - buy:.0f} € (est.)"
    if buy is not None:
        return f"Acheté ~{buy:.2f} € · occasion ~{resale:.0f} € (est.)"
    return f"Occasion ~{resale:.0f} € (est. Leboncoin/eBay)"


def enrich(finding: Finding) -> None:
    """Attach a resale hint to a deal finding (``extra['resale']``), if found."""
    if (getattr(finding, "target", "") or "") != "deal":
        return
    try:
        buy, resale = estimate_resale(finding.context or "")
    except Exception:
        return
    line = resale_line(buy, resale)
    if line:
        finding.extra["resale"] = line
