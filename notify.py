"""Invio di notifiche Telegram per i bot.

Legge TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID dal file .env.
Se mancano, non fa nulla: i bot funzionano lo stesso.

Uso da terminale:
    python notify.py "testo del messaggio"
    python notify.py --file reports/daily/commento-2026-12-17.md
    python notify.py --chat-id     # mostra il chat id dopo che hai scritto /start al tuo bot
"""

import json
import logging
import os
import ssl
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
MAX_LEN = 4000  # limite Telegram: 4096 caratteri per messaggio


def _config():
    load_dotenv(BASE_DIR / ".env")
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()


def _ssl_context():
    # certifi porta con sé i certificati delle autorità: su Windows quelli di sistema
    # a volte non includono la radice usata da api.telegram.org
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _api(token: str, method: str, params: dict | None = None, timeout: int = 20) -> dict:
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        return json.loads(resp.read().decode())


def send(text: str) -> bool:
    """Invia un messaggio. Restituisce False (senza errori) se Telegram non è configurato o non risponde."""
    token, chat_id = _config()
    if not token or not chat_id:
        return False
    try:
        for i in range(0, len(text), MAX_LEN):
            _api(token, "sendMessage", {
                "chat_id": chat_id,
                "text": text[i:i + MAX_LEN],
                "disable_web_page_preview": "true",
            })
        return True
    except Exception as exc:  # una notifica fallita non deve fermare il bot
        print(f"Notifica Telegram non inviata: {exc}", file=sys.stderr)
        return False


class Collector(logging.Handler):
    """Raccoglie i messaggi di log di un'esecuzione per mandarli in un'unica notifica."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        msg = record.getMessage()
        if not msg.startswith("====="):
            self.lines.append(("⚠️ " if record.levelno >= logging.WARNING else "") + msg)


def send_run_summary(title: str, collector: "Collector", failed: bool = False):
    head = f"{'❌' if failed else '🤖'} {title}"
    send(head + "\n\n" + "\n".join(collector.lines))


def show_chat_ids():
    token, _ = _config()
    if not token:
        sys.exit("Manca TELEGRAM_BOT_TOKEN nel file .env")
    updates = _api(token, "getUpdates").get("result", [])
    chats = {}
    for u in updates:
        msg = u.get("message") or u.get("channel_post") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat.get("username") or chat.get("title") or chat.get("first_name", "")
    if not chats:
        print("Nessun messaggio trovato: apri il tuo bot su Telegram, premi Avvia (/start) e riprova.")
    for cid, name in chats.items():
        print(f"chat id: {cid}  ({name})")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--chat-id"]:
        show_chat_ids()
    elif args[:1] == ["--file"] and len(args) == 2:
        ok = send(Path(args[1]).read_text(encoding="utf-8"))
        sys.exit(0 if ok else 1)
    elif args:
        sys.exit(0 if send(" ".join(args)) else 1)
    else:
        sys.exit(__doc__)
