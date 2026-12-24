"""One-off: push repo secrets for the GitHub Actions cloud workflow."""

import base64
import json
import os
import sys
import urllib.request

from nacl import encoding, public

TOKEN = os.environ["GH_TOKEN"]
REPO = "Festouille/claude-referral-hunter"
SECRETS = {
    "TELEGRAM_BOT_TOKEN": open(sys.argv[1], encoding="utf-8").read().strip(),
    "TELEGRAM_CHAT_IDS": "5339060885",
    "DISCORD_WEBHOOK_URL": open(sys.argv[2], encoding="utf-8").read().strip(),
}


def api(method, path, body=None):
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json"},
        data=json.dumps(body).encode() if body is not None else None,
    )
    with urllib.request.urlopen(req) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


key_info = api("GET", f"/repos/{REPO}/actions/secrets/public-key")
pub = public.PublicKey(key_info["key"].encode(), encoding.Base64Encoder)
box = public.SealedBox(pub)
for name, value in SECRETS.items():
    encrypted = base64.b64encode(box.encrypt(value.encode())).decode()
    api("PUT", f"/repos/{REPO}/actions/secrets/{name}",
        {"encrypted_value": encrypted, "key_id": key_info["key_id"]})
    print(f"set {name}")
