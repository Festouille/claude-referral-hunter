"""Tests for the merged-in features: validation, claimed filter, desktop/browser alerts."""

import time
from unittest import mock

from claude_referral_hunter.hunter import Hunter
from claude_referral_hunter.models import Finding, extract_links
from claude_referral_hunter.notifiers.channels import BrowserOpener, DesktopNotifier
from claude_referral_hunter.sources.base import Source
from claude_referral_hunter.store import SeenStore
from claude_referral_hunter import validator


def _finding(context="", code="AbC123"):
    return Finding(f"https://claude.ai/referral/{code}", "test", context, posted_ts=time.time())


# ── claimed-context filter ─────────────────────────────────────────────

def test_looks_claimed():
    assert _finding("sorry, already claimed!").looks_claimed()
    assert _finding("This one is expired now").looks_claimed()
    assert _finding("all passes are gone").looks_claimed()
    assert not _finding("claim now before it expires!").looks_claimed()
    assert not _finding("fresh guest pass, enjoy").looks_claimed()
    assert not _finding("").looks_claimed()


def test_hunter_skips_claimed_context():
    src = Source("t", lambda: [_finding("already claimed", "Dead1"), _finding("fresh pass", "Live1")], 1)
    sent = []
    hunter = Hunter([src], store=SeenStore(None), filter_claimed=True,
                    on_findings=lambda fs: sent.extend(fs))
    fresh = hunter.scan()
    assert [f.code for f in fresh] == ["Live1"]
    # the dead one is recorded, so it never comes back either
    assert hunter.scan() == []


def test_hunter_filter_claimed_off():
    src = Source("t", lambda: [_finding("already claimed", "Dead2")], 1)
    hunter = Hunter([src], store=SeenStore(None), filter_claimed=False)
    assert len(hunter.scan()) == 1


# ── validator ──────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data or {}

    def json(self):
        return self._data


def test_validator_parses_common_shapes():
    validator._cache.clear()
    with mock.patch.object(validator, "cffi_requests") as cffi:
        cffi.get.return_value = _Resp(200, {"is_valid": True})
        assert validator.check("A") is True
        cffi.get.return_value = _Resp(200, {"status": "claimed"})
        assert validator.check("B") is False
        cffi.get.return_value = _Resp(200, {"something": "else"})
        assert validator.check("C") is None
        cffi.get.return_value = _Resp(404)
        assert validator.check("D") is False


def test_validator_caches_results():
    validator._cache.clear()
    with mock.patch.object(validator, "cffi_requests") as cffi:
        cffi.get.return_value = _Resp(200, {"is_valid": True})
        assert validator.check("E") is True
        assert validator.check("E") is True
        assert cffi.get.call_count == 1  # second call served from cache


def test_validator_survives_network_errors():
    validator._cache.clear()
    with mock.patch.object(validator, "cffi_requests") as cffi:
        cffi.get.side_effect = RuntimeError("boom")
        assert validator.check("F") is None


def test_load_proxies(tmp_path):
    f = tmp_path / "p.txt"
    f.write_text("# comment\n1.2.3.4:8080\nhttp://5.6.7.8:3128\n\n")
    proxies = validator.load_proxies("http://9.9.9.9:1", str(f))
    assert proxies == ["http://9.9.9.9:1", "http://1.2.3.4:8080", "http://5.6.7.8:3128"]


# ── browser opener ─────────────────────────────────────────────────────

def test_browser_opens_only_valid_when_validating():
    with mock.patch("webbrowser.open") as op, mock.patch("time.sleep"), \
         mock.patch("claude_referral_hunter.validator.check", side_effect=[True, False, None]):
        BrowserOpener(validate=True).send([_finding(code="A"), _finding(code="B"), _finding(code="C")])
    assert op.call_count == 2  # valid + unknown open; claimed does not


def test_browser_respects_batch_cap():
    with mock.patch("webbrowser.open") as op, mock.patch("time.sleep"):
        BrowserOpener(validate=False, max_per_batch=2).send([_finding(code=c) for c in "ABCDE"])
    assert op.call_count == 2


# ── desktop notifier ───────────────────────────────────────────────────

# ── multi-target hunting ───────────────────────────────────────────────

def test_extract_multiple_targets():
    from claude_referral_hunter import models

    models.set_targets(["claude", "nitro", "canva", "perplexity", "chatgpt", "grok", "gemini"])
    text = ("claude: https://claude.ai/referral/AbC1 "
            "nitro: https://discord.gift/xYz123Ab "
            "canva: https://www.canva.com/brand/join?token=ABC123_jtm "
            "perp: https://perplexity.ai/pro?referral_code=ZZ99 "
            "gpt: https://chatgpt.com/rf/43FXWR6X "
            "grok: https://grok.com/refer/bot?code=2YXS3T3HMHC4 "
            "gemini: g.co/g1referral/GLRWJTDM "
            "bare-gpt: chatgpt.com/rf/BARECODE1 "
            "bare-grok: grok.com/refer/bot?code=BAREGROK1")
    links = extract_links(text)
    assert len(links) == 9
    by_target = {Finding(u, "t").target for u in links}
    assert by_target == {"claude", "nitro", "canva", "perplexity", "chatgpt", "grok", "gemini"}
    assert Finding("https://chatgpt.com/rf/43FXWR6X", "t").code == "43FXWR6X"
    assert Finding("https://grok.com/refer/bot?code=2YXS3T3HMHC4", "t").code == "2YXS3T3HMHC4"
    assert Finding("https://g.co/g1referral/GLRWJTDM", "t").code == "GLRWJTDM"
    assert Finding("https://chatgpt.com/rf/BARECODE1", "t").target == "chatgpt"
    assert Finding("https://grok.com/refer/bot?code=BAREGROK1", "t").target == "grok"
    assert Finding("https://discord.gift/xYz123Ab", "t").code == "xYz123Ab"
    assert Finding("https://discord.gift/xYz123Ab?s=x", "t").key == \
        Finding("https://discord.gift/xYz123Ab", "t").key


def test_targets_can_be_restricted():
    from claude_referral_hunter import models

    models.set_targets(["nitro"])
    assert extract_links("https://claude.ai/referral/AbC1 https://discord.gift/xYz123Ab") == \
        ["https://discord.gift/xYz123Ab"]
    models.set_targets(["claude", "nitro", "canva", "perplexity", "chatgpt", "grok", "gemini"])  # restore


def test_non_claude_targets_skip_validation():
    from claude_referral_hunter import validator

    nitro = Finding("https://discord.gift/xYz123Ab", "t")
    assert validator.check_link(nitro) is None  # no API for nitro: treated as "open it"


def test_discord_routing_per_channel():
    from claude_referral_hunter.notifiers.channels import DiscordNotifier

    posts = []

    class R:
        status_code = 200
        text = "ok"

    nitro = Finding("https://discord.gift/xYz123Ab", "t", posted_ts=time.time())
    claude = Finding("https://claude.ai/referral/AbC1", "t", posted_ts=time.time())
    with mock.patch("requests.post", side_effect=lambda url, **kw: posts.append(url) or R()):
        DiscordNotifier("https://hook/nitro", targets={"nitro"}).send([nitro, claude])
        assert posts == ["https://hook/nitro"]
        posts.clear()
        DiscordNotifier("https://hook/claude", targets={"claude"}).send([nitro])
        assert posts == []  # nothing for the claude channel in a nitro batch


# ── glitch deals ───────────────────────────────────────────────────────

def test_deals_source_parses_and_filters():
    from claude_referral_hunter.sources import public

    atom = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
      <entry><title>Google AI Ultra + Fi for $0.10 - price error?!</title>
        <content>promo glitch, grab it fast</content>
        <published>2026-12-24T12:00:00+00:00</published>
        <link href="https://old.reddit.com/r/GoogleFi/comments/abc"/></entry>
      <entry><title>My pixel battery drains fast</title>
        <content>anyone else? no deal here</content>
        <published>2026-12-24T12:00:00+00:00</published>
        <link href="https://old.reddit.com/r/GoogleFi/comments/def"/></entry>
    </feed>"""
    resp = mock.MagicMock()
    resp.content = atom.encode()
    with mock.patch.object(public.http, "get", return_value=resp), mock.patch("time.sleep"):
        found = public.deals(subs=["GoogleFi"], queries=[])
    assert len(found) == 1
    assert found[0].target == "deal"
    assert found[0].url == "https://old.reddit.com/r/GoogleFi/comments/abc"


def test_x_tweet_becomes_deal_when_keywords_match():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from claude_referral_hunter.sources import credentialed as cred

    deal = SimpleNamespace(
        full_text="Google Fi price error, grab it now",
        urls=[], id="99", created_at_datetime=datetime.now(timezone.utc),
        user=SimpleNamespace(screen_name="deals"),
    )
    [f] = cred.x_tweet_findings(deal, deal_keywords=("price error",))
    assert f.target == "deal"
    assert f.url == "https://x.com/deals/status/99"

    no_match = SimpleNamespace(
        full_text="nice weather today",
        urls=[], id="100", created_at_datetime=datetime.now(timezone.utc),
        user=SimpleNamespace(screen_name="deals"),
    )
    assert cred.x_tweet_findings(no_match, deal_keywords=("price error",)) == []

    # a real referral link still wins over the deal fallback
    referral = SimpleNamespace(
        full_text="price error https://claude.ai/referral/Zz9",
        urls=[], id="101", created_at_datetime=datetime.now(timezone.utc),
        user=SimpleNamespace(screen_name="deals"),
    )
    [g] = cred.x_tweet_findings(referral, deal_keywords=("price error",))
    assert g.target == "claude" and g.code == "Zz9"


def test_discord_rewrites_x_to_fixupx_and_translates_cjk():
    from claude_referral_hunter.notifiers.channels import DiscordNotifier

    posts = []

    class R:
        status_code = 204
        text = "ok"

    en = Finding("https://x.com/alice/status/1", "x", "Google Fi price error",
                 posted_ts=time.time(), target="deal", permalink="https://x.com/alice/status/1")
    zh = Finding("https://x.com/bob/status/2", "x", "价格错误 Google Fi 羊毛",
                 posted_ts=time.time(), target="deal", permalink="https://x.com/bob/status/2")
    with mock.patch("requests.post", side_effect=lambda url, **kw: posts.append(kw["json"]["content"]) or R()), \
         mock.patch("requests.get", side_effect=Exception("offline")):
        DiscordNotifier("https://hook", translate_lang="fr").send([en])
        DiscordNotifier("https://hook", translate_lang="fr").send([zh])
    assert "https://fixupx.com/alice/status/1" in posts[0]
    assert "/fr" not in posts[0].split("fixupx.com/alice/status/1")[-1][:4]
    assert "https://fixupx.com/bob/status/2/fr" in posts[1]


def test_discord_translates_cjk_deal_context_to_french():
    from claude_referral_hunter.notifiers import channels as ch

    posts = []

    class R:
        status_code = 204
        text = "ok"

    class Gt:
        def json(self):
            return [[["Nouveau service mail gratuit, 10 Go offerts"]]]

    zh = Finding("https://linux.do/t/topic/123", "deals", "新出的邮箱服务，免费 10 GB 空间",
                 posted_ts=time.time(), target="deal", permalink="https://linux.do/t/topic/123")
    ch._translate_cache.clear()
    with mock.patch("requests.post", side_effect=lambda url, **kw: posts.append(kw["json"]["content"]) or R()), \
         mock.patch("requests.get", return_value=Gt()):
        ch.DiscordNotifier("https://hook", translate_lang="fr").send([zh])
    assert "Nouveau service mail gratuit" in posts[0]
    assert "新出的邮箱服务" not in posts[0]


def test_deal_freshness_override():
    old_deal = Finding("https://old.reddit.com/r/GoogleFi/comments/x", "deals",
                       "price error", posted_ts=time.time() - 1800, target="deal")
    old_pass = Finding("https://claude.ai/referral/Old1", "x", posted_ts=time.time() - 1800)
    src = Source("t", lambda: [old_deal, old_pass], 1)
    hunter = Hunter([src], store=SeenStore(None), fresh_max_age=600,
                    fresh_overrides={"deal": 3600})
    fresh = hunter.scan()
    # the 30-min-old deal passes its 1h window; the 30-min-old pass does not
    assert [f.target for f in fresh] == ["deal"]


def test_resale_extract_buy_price_and_line():
    from claude_referral_hunter import resale

    assert resale.extract_buy_price("AirPods Pro erreur de prix 24,99 €") == 24.99
    assert resale.extract_buy_price("Google Fi promo 10cts") == 0.10
    assert resale.extract_buy_price("no price here") is None
    assert resale.resale_line(24.99, 120.0) == \
        "Acheté ~24.99 € · occasion ~120 € · marge ~95 € (est.)"
    assert resale.resale_line(None, 300.0) == "Occasion ~300 € (est. Leboncoin/eBay)"
    assert resale.resale_line(10.0, None) is None


def test_resale_enrich_only_with_coherent_prices():
    from claude_referral_hunter import resale
    from claude_referral_hunter.notifiers.base import render

    resale._cache.clear()
    deal = Finding("https://linux.do/t/topic/9", "deals",
                   "【漏洞价】AirPods Pro 24,99 €", posted_ts=time.time(), target="deal")
    with mock.patch.object(resale, "estimate_resale", return_value=(24.99, 120.0)):
        resale.enrich(deal)
    assert deal.extra["resale"] == "Acheté ~24.99 € · occasion ~120 € · marge ~95 € (est.)"
    assert "💰" in render([deal], "markdown") and "marge ~95 €" in render([deal], "markdown")
    assert resale.clean_product("【漏洞价】AirPods Pro 24,99 € bon plan") == "AirPods Pro"

    resale._cache.clear()
    seen = []

    def fake_fetch(query):
        seen.append(query)
        return [110.0, 125.0, 130.0, 999.0]

    buy, res = resale.estimate_resale("AirPods Pro erreur de prix 24,99 €", fetch=fake_fetch)
    assert buy == 24.99 and res == 125.0  # 999 trimmed as outlier, median of the rest
    assert len(seen) == 2


def test_claude_only_shares_posts_two_minutes_old_or_less():
    now = time.time()
    recent = Finding("https://claude.ai/referral/Fresh2m", "x", posted_ts=now - 90)
    late = Finding("https://claude.ai/referral/Late3m", "x", posted_ts=now - 180)
    undated = Finding("https://claude.ai/referral/NoDate", "directory")
    src = Source("t", lambda: [recent, late, undated], 1)
    hunter = Hunter([src], store=SeenStore(None), fresh_max_age=600,
                    fresh_overrides={"claude": 120})
    assert [f.code for f in hunter.scan()] == ["Fresh2m"]


def test_desktop_notifier_never_raises():
    n = DesktopNotifier(sound=True)
    winsound = mock.MagicMock()
    winsound.Beep.side_effect = RuntimeError("x")
    with mock.patch.object(DesktopNotifier, "_windows_toast", side_effect=RuntimeError("x")), \
         mock.patch("subprocess.run", side_effect=RuntimeError("x")), \
         mock.patch("shutil.which", return_value=None), \
         mock.patch.dict("sys.modules", {"winsound": winsound}):  # keep tests silent
        n.send([_finding()])  # popup thread + beep failures are swallowed
