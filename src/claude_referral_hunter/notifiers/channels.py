"""Ready-made notifiers: console, Telegram bot, WhatsApp Cloud API (official),
OpenWA (unofficial WhatsApp), Discord, generic webhook, Python callback."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Optional, Sequence

import requests

from ..models import Finding
from .base import render, split_text

logger = logging.getLogger("claude_referral_hunter")
TIMEOUT = 20


def _post(url: str, *, retry_statuses: tuple = (429, 502, 503, 504), attempts: int = 3, **kw) -> requests.Response:
    """POST with a small retry on transient gateway errors only.

    HTTP 500 is NOT retried: several WhatsApp gateways (OpenWA) answer 500 after
    the message was actually delivered, so a retry would send it twice.
    """
    resp = None
    for attempt in range(1, attempts + 1):
        resp = requests.post(url, timeout=TIMEOUT, **kw)
        if resp.status_code not in retry_statuses or attempt == attempts:
            return resp
        wait = float(resp.headers.get("Retry-After") or attempt * 2)
        time.sleep(min(wait, 30))
    return resp


class ConsoleNotifier:
    name = "console"

    def __init__(self, tz_offset_hours: float = 0) -> None:
        self.tz = tz_offset_hours

    def send(self, findings: Sequence[Finding]) -> None:
        print(render(findings, "plain", tz_offset_hours=self.tz), flush=True)


class TelegramBotNotifier:
    """Telegram Bot API (create a bot with @BotFather). chat_ids: users, groups or @channels.

    With ``validate=True`` each link is sent at once as "⏳ verifying…", checked
    against Anthropic's referral status endpoint, and the same message is then
    edited in place to ✅ claimable / ❌ claimed — you see links within a second
    and never spam the chat with follow-up messages.
    """

    name = "telegram"

    def __init__(self, token: str, chat_ids: Sequence[str], tz_offset_hours: float = 0,
                 api_base: str = "https://api.telegram.org", validate: bool = False,
                 translate_lang: str = "fr") -> None:
        self.base = f"{api_base.rstrip('/')}/bot{token}"
        self.chat_ids, self.tz = list(chat_ids), tz_offset_hours
        self.validate = validate
        self.translate_lang = translate_lang

    def _api(self, method: str, payload: dict) -> Optional[dict]:
        resp = _post(f"{self.base}/{method}", json=payload)
        if resp.status_code != 200:
            logger.error("telegram %s → %s: HTTP %s %s", method, payload.get("chat_id"),
                         resp.status_code, resp.text[:200])
            return None
        try:
            return resp.json().get("result")
        except (ValueError, AttributeError):
            return None

    def _send_verified(self, f: Finding) -> None:
        from ..models import TARGETS
        from ..validator import check_link

        label = TARGETS.get(getattr(f, "target", "") or "claude", (None, "Claude referral"))[1]
        age = f.age_sec()
        age_txt = "just now" if age is None or age < 120 else f"{int(age // 60)} min ago"
        head = (f"⚡ <b>{label} detected!</b>\n\n🔗 {f.url}\n"
                f"📣 {f.source}{' · ' + f.author if f.author else ''} — <i>{age_txt}</i>\n")
        if f.context:
            ctx = _translate_text(f.context, self.translate_lang)
            ctx = ctx if len(ctx) <= 200 else ctx[:197] + "..."
            head += f"<i>{ctx}</i>\n"
        if f.permalink:
            head += f"↪ {f.permalink}\n"
        resale = (getattr(f, "extra", None) or {}).get("resale")
        if resale:
            head += f"💰 {resale}\n"
        verifiable = (getattr(f, "target", "") or "claude") == "claude"
        for chat in self.chat_ids:
            if not verifiable:  # deals, nitro… nothing to check: send as-is
                self._api("sendMessage", {"chat_id": chat, "text": head.rstrip(),
                                          "parse_mode": "HTML", "disable_web_page_preview": False})
                continue
            result = self._api("sendMessage", {"chat_id": chat, "text": head + "\nStatus: ⏳ verifying…",
                                               "parse_mode": "HTML", "disable_web_page_preview": False})
            valid = check_link(f)
            if valid is True:
                status = "Status: ✅ <b>VALID — claim now before it's gone!</b>"
            elif valid is False:
                status = "Status: ❌ already claimed / expired"
            else:
                status = "Status: ❓ could not verify (open it and see)"
            text = head + "\n" + status
            if result and result.get("message_id"):
                self._api("editMessageText", {"chat_id": chat, "message_id": result["message_id"],
                                              "text": text, "parse_mode": "HTML",
                                              "disable_web_page_preview": False})
            else:  # send succeeded nowhere? fall back to a plain send
                if not result:
                    self._api("sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                              "disable_web_page_preview": False})

    def send(self, findings: Sequence[Finding]) -> None:
        if self.validate:
            for f in findings:
                self._send_verified(f)
            return
        findings = [_localized(f, self.translate_lang) for f in findings]
        text = render(findings, "telegram_html", tz_offset_hours=self.tz)
        for chat in self.chat_ids:
            for part in split_text(text, 4000):
                self._api("sendMessage", {"chat_id": chat, "text": part, "parse_mode": "HTML",
                                          "disable_web_page_preview": False})

    def send_text(self, text: str) -> None:
        """Plain status message (used by the heartbeat)."""
        for chat in self.chat_ids:
            self._api("sendMessage", {"chat_id": chat, "text": text,
                                      "disable_web_page_preview": True})


class WhatsAppCloudNotifier:
    """Official WhatsApp Business Cloud API (Meta).

    Free-form text is only delivered inside a 24 h customer-service window (the
    recipient messaged your business number recently). Outside it, Meta requires
    an approved template — set ``template`` to a template with one body
    parameter and the message text is passed as that parameter.
    """

    name = "whatsapp_cloud"

    def __init__(self, token: str, phone_number_id: str, recipients: Sequence[str], *,
                 api_version: str = "v21.0", template: str = "", template_lang: str = "en_US",
                 tz_offset_hours: float = 0) -> None:
        self.url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self.recipients, self.template, self.template_lang = list(recipients), template, template_lang
        self.tz = tz_offset_hours

    def _payload(self, to: str, text: str) -> dict:
        if self.template:
            return {"messaging_product": "whatsapp", "to": to, "type": "template",
                    "template": {"name": self.template, "language": {"code": self.template_lang},
                                 "components": [{"type": "body", "parameters": [{"type": "text", "text": text}]}]}}
        return {"messaging_product": "whatsapp", "to": to, "type": "text",
                "text": {"body": text, "preview_url": True}}

    def send(self, findings: Sequence[Finding]) -> None:
        text = render(findings, "whatsapp", tz_offset_hours=self.tz)
        limit = 1000 if self.template else 4000
        for to in self.recipients:
            for part in split_text(text, limit):
                resp = _post(self.url, headers=self.headers, json=self._payload(to, part))
                if resp.status_code not in (200, 201):
                    logger.error("whatsapp_cloud → %s: HTTP %s %s", to, resp.status_code, resp.text[:300])


class OpenWANotifier:
    """Unofficial WhatsApp through an OpenWA gateway (WhatsApp Web session).

    ``POST {base}/api/sessions/{session}/messages/send-text`` with ``X-API-Key``.
    chat ids look like ``6281234567890@c.us`` (person) or ``...@g.us`` (group).
    """

    name = "openwa"

    def __init__(self, base_url: str, api_key: str, session: str, chat_ids: Sequence[str],
                 tz_offset_hours: float = 0) -> None:
        self.url = f"{base_url.rstrip('/')}/api/sessions/{session}/messages/send-text"
        self.headers = {"Content-Type": "application/json", "X-API-Key": api_key}
        self.chat_ids, self.tz = [self._jid(c) for c in chat_ids], tz_offset_hours

    @staticmethod
    def _jid(chat: str) -> str:
        chat = chat.strip()
        if "@" in chat:
            return chat
        digits = "".join(ch for ch in chat if ch.isdigit())
        if digits.startswith("0"):
            digits = "62" + digits[1:]  # Indonesian local format 08… → 628…
        return f"{digits}@c.us"

    def send(self, findings: Sequence[Finding]) -> None:
        text = render(findings, "whatsapp", tz_offset_hours=self.tz)
        for chat in self.chat_ids:
            for part in split_text(text, 3500):
                resp = _post(self.url, headers=self.headers, json={"chatId": chat, "text": part})
                if resp.status_code >= 400:
                    logger.error("openwa → %s: HTTP %s %s", chat, resp.status_code, resp.text[:200])


_X_HOST_RE = re.compile(r"https?://(?:www\.)?(?:x\.com|twitter\.com)")
# CJK (Chinese/Japanese) — these communities break glitch deals first, but the
# tweets need translating: fixupx serves a translated embed with a lang suffix.
_CJK_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿]")
_translate_cache: dict = {}


def _translate_text(text: str, lang: str = "fr") -> str:
    """Translate CJK text to ``lang`` via Google's free endpoint; original on failure."""
    if not text or not lang or lang == "en" or not _CJK_RE.search(text):
        return text
    key = (lang, text)
    if key in _translate_cache:
        return _translate_cache[key]
    out = ""
    try:
        resp = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": lang, "dt": "t", "q": text[:1200]},
            timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        data = resp.json()
        out = "".join(part[0] for part in (data or [[]])[0] if part and part[0])
    except Exception:
        out = ""
    if not out:  # fallback: MyMemory (zh/ja → lang)
        src = "ja" if re.search(r"[぀-ヿ]", text) else "zh"
        try:
            resp = requests.get("https://api.mymemory.translated.net/get",
                                params={"q": text[:900], "langpair": f"{src}|{lang}"}, timeout=6)
            out = ((resp.json() or {}).get("responseData") or {}).get("translatedText") or ""
        except Exception:
            out = ""
    result = out.strip() or text
    if len(_translate_cache) > 1000:
        _translate_cache.clear()
    _translate_cache[key] = result
    return result


def _localized(f: Finding, lang: str) -> Finding:
    """Copy of ``f`` with CJK context translated; unchanged otherwise."""
    if not lang or not _CJK_RE.search(f.context or ""):
        return f
    import dataclasses

    return dataclasses.replace(f, context=_translate_text(f.context or "", lang))


class DiscordNotifier:
    """Discord webhook. With ``targets`` set, only those findings are sent —
    point one webhook per channel: #claude, #nitro, #canva, #perplexity.

    X/Twitter links are rewritten to fixupx.com so Discord shows the tweet as
    a rich embed; CJK tweets get a ``/<translate_lang>`` suffix (default fr)
    so the embed is auto-translated.
    """

    name = "discord"

    def __init__(self, webhook_url: str, tz_offset_hours: float = 0,
                 targets: Optional[set] = None, translate_lang: str = "fr") -> None:
        self.url, self.tz = webhook_url, tz_offset_hours
        self.targets = set(targets) if targets else None
        self.translate_lang = translate_lang.strip("/")
        if self.targets:
            self.name = f"discord:{','.join(sorted(self.targets))}"

    def _fixup(self, findings: Sequence[Finding]) -> list[Finding]:
        import dataclasses

        out = []
        for f in findings:
            url = _X_HOST_RE.sub("https://fixupx.com", f.url or "")
            permalink = _X_HOST_RE.sub("https://fixupx.com", f.permalink or "")
            context = f.context or ""
            if _CJK_RE.search(context):
                if "fixupx.com" in url:
                    url += f"/{self.translate_lang}"
                if "fixupx.com" in permalink:
                    permalink += f"/{self.translate_lang}"
                context = _translate_text(context, self.translate_lang)
            out.append(dataclasses.replace(f, url=url, permalink=permalink, context=context))
        return out

    def send(self, findings: Sequence[Finding]) -> None:
        if self.targets is not None:
            findings = [f for f in findings
                        if (getattr(f, "target", "") or "claude") in self.targets]
            if not findings:
                return
        findings = self._fixup(findings)
        for part in split_text(render(findings, "markdown", tz_offset_hours=self.tz), 1900):
            resp = _post(self.url, json={"content": part, "allowed_mentions": {"parse": []}})
            if resp.status_code >= 400:
                logger.error("discord: HTTP %s %s", resp.status_code, resp.text[:200])

    def send_text(self, text: str) -> None:
        """Plain status message (used by the heartbeat)."""
        resp = _post(self.url, json={"content": text, "allowed_mentions": {"parse": []}})
        if resp.status_code >= 400:
            logger.error("discord: HTTP %s %s", resp.status_code, resp.text[:200])


class WebhookNotifier:
    """POST JSON ``{"event": "referral.found", "findings": [...], "text": "..."}``.

    With a secret, the body is signed: header ``X-Signature-256: sha256=<hex>``
    (HMAC-SHA256 of the raw body), so your bot can verify the sender. Use this to
    plug the hunter into any bot framework, n8n, Make, Zapier, etc.
    """

    name = "webhook"

    def __init__(self, url: str, secret: str = "", tz_offset_hours: float = 0) -> None:
        self.url, self.secret, self.tz = url, secret, tz_offset_hours

    def body(self, findings: Sequence[Finding]) -> bytes:
        payload = {
            "event": "referral.found",
            "sent_at": int(time.time()),
            "findings": [f.to_dict() for f in findings],
            "text": render(findings, "plain", tz_offset_hours=self.tz),
        }
        return json.dumps(payload, ensure_ascii=False).encode()

    def send(self, findings: Sequence[Finding]) -> None:
        raw = self.body(findings)
        headers = {"Content-Type": "application/json"}
        if self.secret:
            sig = hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()
            headers["X-Signature-256"] = f"sha256={sig}"
        resp = _post(self.url, headers=headers, data=raw)
        if resp.status_code >= 400:
            logger.error("webhook: HTTP %s %s", resp.status_code, resp.text[:200])


class CallbackNotifier:
    """Call your own Python function — the simplest way to embed in an existing bot."""

    def __init__(self, func: Callable[[Sequence[Finding]], None], name: Optional[str] = None) -> None:
        self.func, self.name = func, name or getattr(func, "__name__", "callback")

    def send(self, findings: Sequence[Finding]) -> None:
        self.func(findings)


class BrowserOpener:
    """Open fresh links in your default browser — the fastest possible "notification".

    Passes are first-come-first-served and die in seconds, so for the hottest
    leads nothing beats having the claim page already open. With
    ``validate=True`` a link is checked against Anthropic's status endpoint
    first and only opened when it is claimable (or the check is inconclusive).
    """

    name = "browser"

    def __init__(self, validate: bool = False, max_per_batch: int = 3) -> None:
        self.validate, self.max_per_batch = validate, max_per_batch

    def send(self, findings: Sequence[Finding]) -> None:
        import webbrowser

        from ..validator import check_link

        for f in list(findings)[: self.max_per_batch]:
            if self.validate and check_link(f) is False:
                logger.info("browser: %s already claimed — not opening", f.code)
                continue
            webbrowser.open(f.url)
            time.sleep(0.5)  # let the browser keep up with a burst


class DesktopNotifier:
    """Native desktop alert: a notification popup plus a sound whose urgency
    matches the link's priority.

    With ``validate=True`` each link is checked first: ✅ claimable → popup +
    alarm, ❓ unverifiable → popup + one soft tone, ❌ already claimed → nothing
    at all. ``volume`` (0.0–1.0) scales the synthesized tone — winsound.Beep
    can't control loudness, so the WAV is generated at the wanted amplitude.

    Zero dependencies. Windows: PowerShell toast + winsound. macOS: osascript
    + afplay. Linux: notify-send + paplay. Failures are skipped silently.
    """

    name = "desktop"

    def __init__(self, sound: bool = True, validate: bool = False, volume: float = 0.5) -> None:
        self.sound, self.validate = sound, validate
        self.volume = min(1.0, max(0.0, volume))

    @staticmethod
    def _tone(freq: float, ms: int, volume: float) -> bytes:
        """In-memory WAV of a sine tone with a fade-out (no click)."""
        import io
        import math
        import struct
        import wave

        rate = 44100
        n = int(rate * ms / 1000)
        fade = max(1, n // 5)
        frames = bytearray()
        for i in range(n):
            amp = volume * (1.0 - i / fade if i > n - fade else 1.0)
            frames += struct.pack("<h", int(32767 * amp * math.sin(2 * math.pi * freq * i / rate)))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(bytes(frames))
        return buf.getvalue()

    def _play(self, urgent: bool) -> None:
        """urgent=True: three rising tones. False: one soft tone."""
        try:
            if sys.platform == "win32":
                import winsound

                pattern = [(1175, 150), (1568, 150), (1976, 300)] if urgent else [(880, 250)]
                for freq, ms in pattern:
                    winsound.PlaySound(self._tone(freq, ms, self.volume),
                                       winsound.SND_MEMORY)
            elif sys.platform == "darwin":
                subprocess.run(["afplay", "/System/Library/Sounds/Glass.aiff"],
                               capture_output=True, timeout=5)
            else:
                for player in ("paplay", "canberra-gtk-play"):
                    if shutil.which(player):
                        subprocess.run([player, "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga"]
                                       if player == "paplay" else [player, "-i", "complete"],
                                       capture_output=True, timeout=5)
                        break
        except Exception as exc:
            logger.debug("desktop sound failed: %s", exc)

    # ── platform bits ────────────────────────────────────────────────────
    @staticmethod
    def _windows_toast(title: str, message: str) -> None:
        import subprocess

        safe_title = title.replace("'", "''")
        safe_msg = message.replace("'", "''")[:180]
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
            "ContentType = WindowsRuntime] | Out-Null; "
            "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
            "$x = $t.GetElementsByTagName('text'); "
            f"$x.Item(0).AppendChild($t.CreateTextNode('{safe_title}')) | Out-Null; "
            f"$x.Item(1).AppendChild($t.CreateTextNode('{safe_msg}')) | Out-Null; "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($t); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
            "'claude-referral-hunter').Show($toast)"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=15)

    def _popup(self, title: str, message: str) -> None:
        try:
            if sys.platform == "win32":
                self._windows_toast(title, message)
            elif sys.platform == "darwin":
                subprocess.run(["osascript", "-e",
                                f'display notification "{message[:180]}" with title "{title}"'],
                               capture_output=True, timeout=5)
            elif shutil.which("notify-send"):
                subprocess.run(["notify-send", title, message[:250]], capture_output=True, timeout=5)
        except Exception as exc:
            logger.debug("desktop popup failed: %s", exc)

    def send(self, findings: Sequence[Finding]) -> None:
        from ..validator import check_link

        for f in list(findings)[:3]:
            valid = check_link(f) if self.validate else None
            if valid is False:
                logger.info("desktop: %s already claimed — staying quiet", f.code)
                continue
            urgent = valid is True
            title = "⚡ VALID Claude pass!" if urgent else f"🎁 Claude referral ({len(findings)} fresh)"
            message = f"{f.url}\nvia {f.source}"
            threading.Thread(target=self._popup, args=(title, message), daemon=True).start()
            if self.sound:
                self._play(urgent)
            if not self.validate:
                break  # without validation one alert per batch is enough

