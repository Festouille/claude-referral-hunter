"""Anonymous sources (no account needed). Low hit-rate, but free and safe."""

from __future__ import annotations

from typing import Iterable
from urllib.parse import quote
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from .. import http
from ..models import Finding, extract_links, parse_ts

KEYWORDS = ("referral", "trial", "invite", "free week", "7 day", "7-day", "claude pro", "claude.ai/",
            "nitro", "discord.gift", "canva", "perplexity", "chatgpt.com/rf", "grok.com/refer",
            "g1referral", "google ai pro")


def _relevant(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in KEYWORDS)


def hackernews(queries: Iterable[str] = (
        "claude.ai/referral", "claude referral", "claude pro trial",
        "chatgpt.com/rf", "g.co/g1referral", "grok.com/refer")) -> list[Finding]:
    out: list[Finding] = []
    for q in queries:
        resp = http.get(
            f"https://hn.algolia.com/api/v1/search_by_date?query={quote(q)}&tags=(story,comment)&hitsPerPage=30"
        )
        if not resp:
            continue
        for hit in resp.json().get("hits", []):
            blob = " ".join(str(hit.get(k) or "") for k in ("title", "story_text", "comment_text", "url"))
            for link in extract_links(blob):
                out.append(Finding(
                    link, "hackernews", (hit.get("title") or hit.get("comment_text") or "")[:200],
                    posted_ts=parse_ts(hit.get("created_at_i") or hit.get("created_at")),
                    author=hit.get("author") or "",
                    permalink=f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                ))
    return out


def reddit_rss(subs: Iterable[str] = ("ClaudeAI", "ClaudeCode", "claude", "Anthropic")) -> list[Finding]:
    """Reddit Atom feeds. Rate-limited (HTTP 429) quickly — prefer the OAuth source."""
    out: list[Finding] = []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for sub in subs:
        resp = http.get(f"https://www.reddit.com/r/{sub}/new/.rss?limit=50")
        if not resp:
            continue
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError:
            continue
        for entry in root.findall("a:entry", ns):
            title = entry.findtext("a:title", default="", namespaces=ns) or ""
            content = entry.findtext("a:content", default="", namespaces=ns) or ""
            ts = parse_ts(entry.findtext("a:published", default="", namespaces=ns)
                          or entry.findtext("a:updated", default="", namespaces=ns))
            link_el = entry.find("a:link", ns)
            for link in extract_links(f"{title}\n{content}"):
                out.append(Finding(link, f"reddit:{sub}", title[:200], posted_ts=ts,
                                   permalink=link_el.get("href", "") if link_el is not None else ""))
    return out


def github(queries: Iterable[str] = (
        "claude.ai/referral", "chatgpt.com/rf", "g.co/g1referral", "discord.gift")) -> list[Finding]:
    out: list[Finding] = []
    for q in queries:
        resp = http.get(
            f"https://api.github.com/search/issues?q={quote(q)}&sort=created&order=desc&per_page=20",
            headers={"Accept": "application/vnd.github+json"},
        )
        if not resp:
            continue
        for item in resp.json().get("items", []):
            blob = f"{item.get('title') or ''}\n{item.get('body') or ''}"
            for link in extract_links(blob):
                out.append(Finding(link, "github", (item.get("title") or "")[:200],
                                   posted_ts=parse_ts(item.get("created_at")),
                                   author=(item.get("user") or {}).get("login", ""),
                                   permalink=item.get("html_url", "")))
    return out


def lobsters() -> list[Finding]:
    resp = http.get("https://lobste.rs/newest.rss")
    if not resp:
        return []
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError:
        return []
    out: list[Finding] = []
    for item in root.iter("item"):
        title = item.findtext("title", default="")
        desc = item.findtext("description", default="")
        for link in extract_links(f"{title}\n{desc}"):
            out.append(Finding(link, "lobsters", title[:200], posted_ts=parse_ts(item.findtext("pubDate")),
                               permalink=item.findtext("link", default="")))
    return out


def mastodon(instance: str = "mastodon.social", queries: Iterable[str] = (
        "claude referral", "claude.ai/referral", "g.co/g1referral", "chatgpt.com/rf")) -> list[Finding]:
    out: list[Finding] = []
    for q in queries:
        resp = http.get(f"https://{instance}/api/v2/search?q={quote(q)}&resolve=false&limit=20&type=statuses")
        if not resp:
            continue
        for st in resp.json().get("statuses", []):
            text = BeautifulSoup(st.get("content") or "", "html.parser").get_text(" ", strip=True)
            links = [c.get("url", "") for c in [st.get("card") or {}]]
            for link in extract_links(text + "\n" + "\n".join(links)):
                out.append(Finding(link, "mastodon", text[:200], posted_ts=parse_ts(st.get("created_at")),
                                   author=(st.get("account") or {}).get("acct", ""), permalink=st.get("url", "")))
    return out


def lemmy(instance: str = "lemmy.world", queries: Iterable[str] = (
        "claude referral", "g.co/g1referral", "chatgpt.com/rf")) -> list[Finding]:
    out: list[Finding] = []
    for q in queries:
        resp = http.get(f"https://{instance}/api/v3/search?q={quote(q)}&type_=Posts&sort=New&limit=20")
        if not resp:
            continue
        for entry in resp.json().get("posts", []):
            post = entry.get("post") or {}
            body = f"{post.get('name') or ''}\n{post.get('body') or ''}\n{post.get('url') or ''}"
            for link in extract_links(body):
                out.append(Finding(link, "lemmy", (post.get("name") or "")[:200],
                                   posted_ts=parse_ts(post.get("published")), permalink=post.get("ap_id", "")))
    return out


def telegram_public(channels: Iterable[str] = (
        "Real_bin", "omop_channel", "claudegiveaway", "linux_do_channel")) -> list[Finding]:
    """Public channel web previews (https://t.me/s/<channel>), no account needed.

    These channels rebroadcast Claude guest passes and other shared invite
    links. Watching the public preview does not need a Telegram login and is
    not subject to X rate limits.
    """
    out: list[Finding] = []
    for ch in channels:
        resp = http.get(f"https://t.me/s/{ch}")
        if not resp:
            continue
        soup = BeautifulSoup(resp.text, "html.parser")
        for wrap in soup.select(".tgme_widget_message")[-30:]:
            msg = wrap.select_one(".tgme_widget_message_text")
            if not msg:
                continue
            blob = msg.get_text("\n") + "\n" + "\n".join(a.get("href", "") for a in msg.find_all("a", href=True))
            if not _relevant(blob):
                continue
            time_el = wrap.select_one(".tgme_widget_message_date time")
            for link in extract_links(blob):
                out.append(Finding(link, f"telegram:{ch}", msg.get_text(" ", strip=True)[:200],
                                   posted_ts=parse_ts(time_el.get("datetime") if time_el else None)))
    return out


def fourchan(board: str = "g") -> list[Finding]:
    resp = http.get(f"https://a.4cdn.org/{board}/catalog.json")
    if not resp:
        return []
    out: list[Finding] = []
    for page in resp.json() if isinstance(resp.json(), list) else []:
        for th in page.get("threads") or []:
            raw = f"{th.get('sub') or ''} {th.get('com') or ''}"
            text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
            if not _relevant(text):
                continue
            for link in extract_links(text + "\n" + raw):
                out.append(Finding(link, f"4chan:{board}", text[:200], posted_ts=parse_ts(th.get("time"))))
    return out


def reddit_fast(subs: Iterable[str] = ("ClaudeCode", "ClaudeAI", "Anthropic", "claude")) -> list[Finding]:
    """old.reddit.com Atom feeds: new posts, new comments and a site-wide search.

    Much faster than ``reddit_rss`` (comments included, short interval) and
    old.reddit.com tolerates polling better than www. Requests are signed with
    your personal RSS feed token (REDDIT_FEED_TOKEN + REDDIT_USERNAME, from
    reddit.com/prefs/feeds) when set — Reddit accepts those where it 403/429s
    anonymous polling, and no "script app" is needed.
    """
    import os

    feeds: list[str] = []
    for sub in subs:
        feeds.append(f"https://old.reddit.com/r/{sub}/new/.rss?limit=50")
        feeds.append(f"https://old.reddit.com/r/{sub}/comments/.rss?limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=claude.ai%2Freferral&sort=new&limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=%22guest+pass%22+claude&sort=new&limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=discord.gift&sort=new&limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=canva.com%2Fbrand%2Fjoin&sort=new&limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=perplexity+referral&sort=new&limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=chatgpt.com%2Frf&sort=new&limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=grok.com%2Frefer%2Fbot&sort=new&limit=50")
    feeds.append("https://old.reddit.com/search.rss?q=g.co%2Fg1referral&sort=new&limit=50")

    feed_token = os.getenv("REDDIT_FEED_TOKEN", "").strip()
    feed_user = os.getenv("REDDIT_USERNAME", "").strip()
    if feed_token and feed_user:
        feeds = [f"{u}{'&' if '?' in u else '?'}feed={feed_token}&user={feed_user}" for u in feeds]

    ns = {"a": "http://www.w3.org/2005/Atom"}
    # old.reddit.com 403s anything that doesn't look exactly like a browser
    browser_ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"}
    import time as _time

    out: list[Finding] = []
    for i, feed in enumerate(feeds):
        if i:
            _time.sleep(1.2)  # 10 feeds back-to-back is what earns the 429
        resp = http.get(feed, headers=browser_ua)
        if not resp:
            continue
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError:
            continue
        for entry in root.findall("a:entry", ns):
            title = entry.findtext("a:title", default="", namespaces=ns) or ""
            content = entry.findtext("a:content", default="", namespaces=ns) or ""
            ts = parse_ts(entry.findtext("a:published", default="", namespaces=ns)
                          or entry.findtext("a:updated", default="", namespaces=ns))
            link_el = entry.find("a:link", ns)
            for link in extract_links(f"{title}\n{content}"):
                out.append(Finding(link, "reddit_fast", title[:200], posted_ts=ts,
                                   permalink=link_el.get("href", "") if link_el is not None else ""))
    return out


def _rss_feed(url: str, source: str) -> list[Finding]:
    """Plain RSS 2.0 feed → findings (NodeLoc, Linux.do, …)."""
    resp = http.get(url)
    if not resp:
        return []
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError:
        return []
    out: list[Finding] = []
    for item in root.iter("item"):
        title = item.findtext("title", default="")
        desc = item.findtext("description", default="")
        for link in extract_links(f"{title}\n{desc}"):
            out.append(Finding(link, source, title[:200], posted_ts=parse_ts(item.findtext("pubDate")),
                               permalink=item.findtext("link", default="")))
    return out


def directories() -> list[Finding]:
    """Guest-pass directories and forums where people post their links.

    - claudecoworkcourse.com keeps a public directory of passes; entries marked
      retired/claimed are skipped (struck-through or labelled).
    - NodeLoc and Linux.do are forums with a steady stream of shared passes.
    """
    out: list[Finding] = []

    resp = http.get("https://claudecoworkcourse.com/claude-guest-passes")
    if resp:
        soup = BeautifulSoup(resp.text, "html.parser")
        # The page has no per-pass post time. HTTP Date is "now", which would
        # make every listed Claude pass look fresh. Leave it undated.
        for el in soup.find_all(["s", "del", "strike"]):  # crossed-out = claimed
            el.decompose()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            label = a.get_text(" ", strip=True).lower()
            if any(word in label for word in ("retired", "claimed", "expired", "used")):
                continue
            for link in extract_links(href):
                out.append(Finding(link, "directory", label[:200] or "guest pass directory",
                                   posted_ts=None,
                                   permalink="https://claudecoworkcourse.com/claude-guest-passes"))

    out.extend(_rss_feed("https://www.nodeloc.com/latest.rss", "nodeloc"))
    out.extend(_rss_feed("https://linux.do/latest.rss", "linuxdo"))
    return out


DEAL_KEYWORDS = (
    "price error", "pricing error", "price glitch", "glitch deal", "misprice",
    "erreur de prix", "erreur prix", "bon plan", "promo", "gratuit",
    "0.10", "10cts", "giveaway", "offert", "for free", "free week",
    # Chinese deal-hunting communities break glitches first:
    "价格错误",   # price error
    "漏洞价",     # glitch price
    "薅羊毛",     # "pulling wool" = snagging freebies/deals
    "羊毛",       # freebie (short form)
    "免费",       # free
)


def deals(subs: Iterable[str] = ("GoogleFi", "GoogleOne", "google"),
          queries: Iterable[str] = ("price error", "pricing error", "glitch deal",
                                    "erreur de prix", "bon plan google", "google fi promo")) -> list[Finding]:
    """Glitch deals & promos: dedicated subs (where the Google Fi 10cts deal
    broke first) plus site-wide keyword searches. The finding's URL is the
    post itself — for a deal, the post IS the thing to open."""
    feeds = [f"https://old.reddit.com/r/{s}/new/.rss?limit=50" for s in subs]
    feeds += [f"https://old.reddit.com/search.rss?q={quote(q)}&sort=new&limit=50" for q in queries]
    # Chinese forums where glitch deals surface early (RSS 2.0, not Atom)
    cn_feeds = ["https://www.nodeloc.com/latest.rss", "https://linux.do/latest.rss"]

    ns = {"a": "http://www.w3.org/2005/Atom"}
    browser_ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"}
    import time as _time

    out: list[Finding] = []
    for i, feed in enumerate(feeds):
        if i:
            _time.sleep(1.2)
        resp = http.get(feed, headers=browser_ua)
        if not resp:
            continue
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError:
            continue
        for entry in root.findall("a:entry", ns):
            title = entry.findtext("a:title", default="", namespaces=ns) or ""
            content = entry.findtext("a:content", default="", namespaces=ns) or ""
            blob = f"{title}\n{content}".lower()
            if not any(k in blob for k in DEAL_KEYWORDS):
                continue
            link_el = entry.find("a:link", ns)
            permalink = link_el.get("href", "") if link_el is not None else ""
            if not permalink:
                continue
            out.append(Finding(permalink, "deals", title[:200],
                               posted_ts=parse_ts(entry.findtext("a:published", default="", namespaces=ns)
                                                  or entry.findtext("a:updated", default="", namespaces=ns)),
                               target="deal"))

    for feed in cn_feeds:
        resp = http.get(feed, headers=browser_ua)
        if not resp:
            continue
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError:
            continue
        for item in root.iter("item"):
            title = item.findtext("title", default="")
            desc = item.findtext("description", default="")
            blob = f"{title}\n{desc}".lower()
            if not any(k in blob for k in DEAL_KEYWORDS):
                continue
            link = item.findtext("link", default="")
            if link:
                out.append(Finding(link, "deals", title[:200],
                                   posted_ts=parse_ts(item.findtext("pubDate")), target="deal"))
    return out


# name → (fetcher, default interval seconds)
PUBLIC_SOURCES = {
    "deals": (deals, 120),
    "hackernews": (hackernews, 30),
    "reddit_rss": (reddit_rss, 120),
    "reddit_fast": (reddit_fast, 30),
    "directories": (directories, 120),
    "github": (github, 180),
    "lobsters": (lobsters, 300),
    "mastodon": (mastodon, 120),
    "lemmy": (lemmy, 300),
    "telegram_public": (telegram_public, 15),
    "fourchan": (fourchan, 300),
}
