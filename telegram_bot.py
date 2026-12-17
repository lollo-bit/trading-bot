"""Bot Telegram dei tuoi bot di trading: sempre acceso mentre il PC è acceso.

  - Ti avvisa a OGNI operazione eseguita (o non eseguita) sui conti Alpaca paper:
    conto principale e, se configurato, conto del bot copia.
  - Risponde ai comandi (solo dalla tua chat, quella in TELEGRAM_CHAT_ID):
        /saldo      valore del conto, liquidità, guadagno/perdita di oggi
        /posizioni  azioni in portafoglio con guadagno/perdita
        /ordini     ordini di oggi
        /aiuto      elenco comandi
    oppure con i pulsanti che compaiono sotto la chat.

È di sola lettura: da Telegram non si possono inviare né annullare ordini.

Uso:
    python telegram_bot.py           # resta acceso (lo avvia l'attività pianificata di Windows)
    python telegram_bot.py --once    # una sola lettura di comandi e operazioni, poi esce (per prova)
"""

import json
import logging
import os
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderStatus, QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest

import notify

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "logs" / "telegram_bot.log"
STATE_FILE = BASE_DIR / "state" / "telegram_bot.json"
NY = ZoneInfo("America/New_York")
ROME = ZoneInfo("Europe/Rome")
SINGLE_INSTANCE_PORT = 47201      # impedisce di avere due copie accese insieme
FILL_CHECK_SECONDS = 60
MAX_COMMAND_AGE = 600             # ignora comandi più vecchi di 10 minuti (es. scritti a PC spento)

KEYBOARD = json.dumps({
    "keyboard": [[{"text": "💰 Saldo"}, {"text": "📊 Posizioni"}], [{"text": "📋 Ordini"}, {"text": "❓ Aiuto"}]],
    "resize_keyboard": True,
    "is_persistent": True,
})
BUTTONS = {"💰 saldo": "/saldo", "📊 posizioni": "/posizioni", "📋 ordini": "/ordini", "❓ aiuto": "/aiuto"}
FINAL_NOT_FILLED = {OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED,
                    OrderStatus.DONE_FOR_DAY, OrderStatus.STOPPED, OrderStatus.SUSPENDED}

log = logging.getLogger("telegram_bot")


def setup_logging():
    LOG_FILE.parent.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    log.setLevel(logging.INFO)
    log.addHandler(fh)
    log.addHandler(ch)


# ---------------------------------------------------------------- configurazione

def accounts() -> dict:
    """Conti Alpaca paper da seguire: {nome: TradingClient}."""
    load_dotenv(BASE_DIR / ".env")
    if os.getenv("ALPACA_PAPER", "true").strip().lower() != "true":
        raise RuntimeError("Funziona solo in paper trading: imposta ALPACA_PAPER=true nel file .env")
    result = {"principale": TradingClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"), paper=True)}
    key, secret = os.getenv("COPY_ALPACA_API_KEY", "").strip(), os.getenv("COPY_ALPACA_SECRET_KEY", "").strip()
    if key and secret:
        result["copia"] = TradingClient(key, secret, paper=True)
    return result


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def reply(token: str, chat_id: str, text: str):
    for i in range(0, len(text), notify.MAX_LEN):
        notify._api(token, "sendMessage", {
            "chat_id": chat_id, "text": text[i:i + notify.MAX_LEN],
            "disable_web_page_preview": "true", "reply_markup": KEYBOARD,
        })


# ---------------------------------------------------------------- formattazione

def money(x: float) -> str:
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


def signed(x: float) -> str:
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def qty_text(q: float) -> str:
    return f"{q:,.0f}" if q == int(q) else f"{q:,.4f}"


def local_time(dt) -> str:
    return dt.astimezone(ROME).strftime("%H:%M") if dt else "?"


def text_saldo(accs: dict) -> str:
    parts = []
    for name, client in accs.items():
        a = client.get_account()
        equity, last = float(a.equity), float(a.last_equity)
        cash, invested = float(a.cash), float(a.long_market_value)
        day = equity - last
        pct = day / last * 100 if last else 0
        positions = client.get_all_positions()
        open_pl = sum(float(p.unrealized_pl) for p in positions)
        parts.append(
            f"💰 Conto {name} (Alpaca paper)\n"
            f"Valore totale: {money(equity)}\n"
            f"Liquidità: {money(cash)}\n"
            f"Investito: {money(invested)} in {len(positions)} azioni\n"
            f"Oggi: {signed(day)} ({pct:+.2f}%)\n"
            f"Sulle posizioni aperte: {signed(open_pl)}"
        )
    clock = next(iter(accs.values())).get_clock()
    stato = "aperta" if clock.is_open else f"chiusa (riapre {local_time(clock.next_open)} ora italiana)" \
        if clock.next_open.astimezone(ROME).date() == datetime.now(ROME).date() else "chiusa"
    return "\n\n".join(parts) + f"\n\nBorsa USA: {stato}"


def text_posizioni(accs: dict) -> str:
    parts = []
    for name, client in accs.items():
        positions = sorted(client.get_all_positions(), key=lambda p: float(p.unrealized_plpc), reverse=True)
        if not positions:
            parts.append(f"📊 Conto {name}: nessuna posizione.")
            continue
        lines = [f"📊 Posizioni conto {name}"]
        for p in positions:
            pl, plpc = float(p.unrealized_pl), float(p.unrealized_plpc) * 100
            icon = "🟢" if pl >= 0 else "🔴"
            lines.append(f"{icon} {p.symbol}: {money(float(p.market_value))}  {signed(pl)} ({plpc:+.1f}%)")
        total = sum(float(p.unrealized_pl) for p in positions)
        lines.append(f"Totale: {signed(total)}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def order_detail(o) -> str:
    filled = float(o.filled_qty or 0)
    if o.status == OrderStatus.FILLED or filled > 0:
        price = float(o.filled_avg_price)
        return f"{qty_text(filled)} az. a {money(price)} = {money(filled * price)} (alle {local_time(o.filled_at)})"
    amount = f"{money(float(o.notional))}" if o.notional else f"{qty_text(float(o.qty))} az."
    return f"{amount}: {o.status.value}"


def order_line(o) -> str:
    side = "Acquisto" if o.side.value == "buy" else "Vendita"
    return f"{side} {o.symbol}: {order_detail(o)}"


def text_ordini(accs: dict) -> str:
    start = datetime.now(NY).replace(hour=0, minute=0, second=0, microsecond=0)
    parts = []
    for name, client in accs.items():
        orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, after=start, limit=200))
        if not orders:
            parts.append(f"📋 Conto {name}: nessun ordine oggi.")
            continue
        lines = [f"📋 Ordini di oggi, conto {name}"]
        for o in sorted(orders, key=lambda o: o.submitted_at or o.created_at):
            icon = "✅" if o.status == OrderStatus.FILLED else ("⚠️" if o.status in FINAL_NOT_FILLED else "⏳")
            lines.append(f"{icon} {order_line(o)}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


TEXT_AIUTO = (
    "Comandi disponibili:\n"
    "/saldo – valore del conto, liquidità, guadagno/perdita di oggi\n"
    "/posizioni – azioni in portafoglio con guadagno/perdita\n"
    "/ordini – ordini di oggi\n\n"
    "Ti scrivo da solo ogni volta che un ordine viene eseguito.\n"
    "Da qui puoi solo guardare: gli ordini li fanno i bot."
)
COMMANDS = {"/saldo": text_saldo, "/posizioni": text_posizioni, "/ordini": text_ordini}


# ---------------------------------------------------------------- avvisi sulle operazioni

def fill_messages(accs: dict, state: dict) -> list:
    """Messaggi per gli ordini chiusi (eseguiti o no) dopo l'ultimo controllo."""
    since = datetime.fromisoformat(state["since"])
    seen = set(state.get("notified", []))
    messages = []
    for name, client in accs.items():
        orders = client.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.CLOSED, after=datetime.now(timezone.utc) - timedelta(days=3), limit=500))
        for o in sorted(orders, key=lambda o: o.updated_at or o.created_at):
            oid = str(o.id)
            closed_at = o.filled_at or o.updated_at
            if oid in seen or not closed_at or closed_at < since:
                continue
            side = "Acquisto" if o.side.value == "buy" else "Vendita"
            if o.status == OrderStatus.FILLED:
                head = f"✅ {side} eseguito: {o.symbol}"
            elif o.status in FINAL_NOT_FILLED:
                partial = " (eseguito in parte)" if float(o.filled_qty or 0) else ""
                head = f"⚠️ {side} {o.symbol} non eseguito: ordine {o.status.value}{partial}"
            else:
                continue
            suffix = "" if len(accs) == 1 else f"\nConto {name}"
            messages.append((oid, f"{head}\n{order_detail(o)}{suffix}"))
            seen.add(oid)
    return messages


def check_fills(token: str, chat_id: str, accs: dict, state: dict):
    for oid, text in fill_messages(accs, state):
        reply(token, chat_id, text)
        state.setdefault("notified", []).append(oid)
        save_state(state)
        log.info("Avviso inviato: %s", text.replace("\n", " | "))
    state["notified"] = state.get("notified", [])[-1000:]


# ---------------------------------------------------------------- comandi

def handle_updates(token: str, chat_id: str, accs: dict, state: dict, timeout: int) -> None:
    updates = notify._api(token, "getUpdates", {
        "offset": state.get("offset", 0), "timeout": timeout, "allowed_updates": json.dumps(["message"]),
    }, timeout=timeout + 15).get("result", [])
    for u in updates:
        state["offset"] = u["update_id"] + 1
        save_state(state)
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != chat_id:
            log.warning("Messaggio ignorato da una chat sconosciuta (%s)", msg.get("chat", {}).get("id"))
            continue
        if time.time() - msg.get("date", 0) > MAX_COMMAND_AGE:
            continue
        text = (msg.get("text") or "").strip()
        cmd = BUTTONS.get(text.lower(), text.split("@")[0].split(" ")[0].lower())
        log.info("Comando ricevuto: %s", cmd)
        try:
            if cmd in COMMANDS:
                reply(token, chat_id, COMMANDS[cmd](accs))
            else:
                reply(token, chat_id, TEXT_AIUTO)
        except Exception as exc:
            log.exception("Errore nel comando %s", cmd)
            reply(token, chat_id, f"⚠️ Non riesco a leggere i dati di Alpaca adesso: {exc}")


# ---------------------------------------------------------------- main

def main():
    setup_logging()
    token, chat_id = notify._config()
    if not token or not chat_id:
        sys.exit("Mancano TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID nel file .env")
    once = "--once" in sys.argv

    guard = socket.socket()
    try:
        guard.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
    except OSError:
        if once:
            sys.exit("Il bot Telegram è già acceso: fermalo prima di usare --once.")
        return  # è già acceso: questa copia esce subito

    accs = accounts()
    state = load_state()
    if "since" not in state:   # prima accensione: avvisa solo per le operazioni da adesso in poi
        state["since"] = datetime.now(timezone.utc).isoformat()
        save_state(state)
    log.info("Bot Telegram acceso (conti: %s)", ", ".join(accs))

    last_fill_check, errors = 0.0, 0
    while True:
        try:
            if time.time() - last_fill_check >= FILL_CHECK_SECONDS:
                check_fills(token, chat_id, accs, state)
                last_fill_check = time.time()
            handle_updates(token, chat_id, accs, state, timeout=0 if once else 25)
            errors = 0
        except Exception as exc:  # rete assente, PC appena risvegliato, Alpaca o Telegram giù...
            errors += 1
            log.warning("Problema temporaneo (%s): riprovo", exc)
            if once:
                raise
            time.sleep(min(10 * errors, 300))
        if once:
            return


if __name__ == "__main__":
    main()
