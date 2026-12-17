"""Bot che copia i trader scelti su AI-Trader (ai4trade.ai), su un SECONDO conto Alpaca paper.

Perché un secondo conto: le azioni copiate non si mescolano con quelle del bot forza relativa,
che altrimenti le venderebbe perché non sono nella sua classifica.

Ogni esecuzione (ogni 30 minuti a borsa aperta):
  1. legge le posizioni pubbliche dei trader in copy_config.LEADERS (solo azioni USA, solo long);
  2. tiene fino a 10 azioni, quelle che pesano di più nei loro portafogli;
  3. vende quelle che i trader non hanno più e compra quelle nuove (9% del conto ciascuna).

Senza COPY_ALPACA_API_KEY e COPY_ALPACA_SECRET_KEY nel file .env lavora in SIMULAZIONE:
calcola cosa farebbe e te lo scrive, ma non invia ordini.

Uso:
    python copy_bot.py              # esegue (ordini solo a borsa aperta)
    python copy_bot.py --dry-run    # mostra il piano senza inviare ordini
    python copy_bot.py --scheduled  # per l'attività pianificata: esce subito se la borsa è chiusa
"""

import argparse
import json
import logging
import os
import sys
import time as pytime
from collections import defaultdict
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest

import ai4trade
import copy_config as cfg
import fills
import notify

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "logs" / "copy_bot.log"
STATE_FILE = BASE_DIR / "state" / "copy_bot.json"
NY = ZoneInfo("America/New_York")

log = logging.getLogger("copy_bot")


def setup_logging():
    LOG_FILE.parent.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    log.setLevel(logging.INFO)
    log.addHandler(fh)
    log.addHandler(ch)


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def get_client():
    """Restituisce (client, simulazione). In simulazione usa il conto principale SOLO per leggere dati."""
    load_dotenv(BASE_DIR / ".env")
    if os.getenv("ALPACA_PAPER", "true").strip().lower() != "true":
        raise RuntimeError("Questo bot funziona solo in paper trading: imposta ALPACA_PAPER=true nel file .env")
    key, secret = os.getenv("COPY_ALPACA_API_KEY", "").strip(), os.getenv("COPY_ALPACA_SECRET_KEY", "").strip()
    if key and secret:
        if key == os.getenv("ALPACA_API_KEY", "").strip():
            raise RuntimeError("COPY_ALPACA_API_KEY è uguale alla chiave del conto principale: "
                               "serve un secondo conto paper, altrimenti il bot forza relativa venderebbe le copie")
        return TradingClient(key, secret, paper=True), False
    return TradingClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"), paper=True), True


# ---------------------------------------------------------------- cosa tengono i trader

def target_portfolio(trading: TradingClient) -> list:
    """Le azioni da tenere, ordinate per peso medio nei portafogli dei trader copiati.

    Solleva Ai4TradeError se anche un solo trader non è leggibile: meglio non fare nulla
    che vendere tutto per un errore di rete.
    """
    weight, holders = defaultdict(float), defaultdict(list)
    for leader_id in cfg.LEADERS:
        data = ai4trade.leader_positions(leader_id)
        name = data.get("agent_name") or f"#{leader_id}"
        longs = []
        for p in data.get("positions", []):
            price = p.get("current_price") or p.get("entry_price")
            if p.get("market") == "us-stock" and p.get("side") == "long" and price and float(p["quantity"]) > 0:
                longs.append((p["symbol"].upper(), float(p["quantity"]) * float(price)))
        total = sum(v for _, v in longs) + max(float(data.get("cash") or 0), 0)
        log.info("Trader %s: %d azioni USA in portafoglio", name, len(longs))
        for sym, value in longs:
            w = value / total if total else 0
            if w >= cfg.MIN_LEADER_WEIGHT:
                weight[sym] += w / len(cfg.LEADERS)
                holders[sym].append(name)

    target = []
    for sym in sorted(weight, key=weight.get, reverse=True):
        if len(target) >= cfg.MAX_POSITIONS:
            break
        try:
            asset = trading.get_asset(sym)
        except Exception:
            log.info("%s non è negoziabile su Alpaca: saltata", sym)
            continue
        if not (asset.tradable and asset.fractionable):
            log.info("%s non è negoziabile in frazioni su Alpaca: saltata", sym)
            continue
        target.append(sym)
        log.info("Da tenere: %s (peso %.1f%%, tenuta da %s)", sym, weight[sym] * 100, ", ".join(holders[sym]))
    return target


# ---------------------------------------------------------------- ordini

def execute(trading: TradingClient, sells: list, buys: list) -> list:
    pending = {o.symbol for o in trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))}
    order_ids = []
    for sym in sells:
        if sym in pending:
            log.info("VENDITA %s saltata: c'è già un ordine aperto", sym)
            continue
        order = trading.close_position(sym)
        order_ids.append(order.id)
        log.info("ORDINE VENDITA %s: chiusa tutta la posizione (id %s)", sym, order.id)

    if sells:
        pytime.sleep(5)   # lascia eseguire le vendite prima di calcolare la liquidità
    account = trading.get_account()
    cash = float(account.cash)
    target = round(float(account.equity) * cfg.POSITION_PCT, 2)
    for sym in buys:
        if sym in pending:
            log.info("ACQUISTO %s saltato: c'è già un ordine aperto", sym)
            continue
        notional = round(min(target, cash - 1), 2)
        if notional < 1:
            log.info("ACQUISTO %s saltato: liquidità insufficiente ($%.2f)", sym, cash)
            continue
        order = trading.submit_order(MarketOrderRequest(
            symbol=sym, notional=notional, side=OrderSide.BUY, time_in_force=TimeInForce.DAY,
        ))
        cash -= notional
        order_ids.append(order.id)
        log.info("ORDINE ACQUISTO %s per $%.2f (id %s)", sym, notional, order.id)
    return order_ids


# ---------------------------------------------------------------- main

def run(args) -> bool:
    """Restituisce True se c'è qualcosa da notificare."""
    trading, simulation = get_client()
    if args.scheduled and not trading.get_clock().is_open:
        return False   # borsa chiusa: esce in silenzio

    if not cfg.LEADERS:
        if args.scheduled:
            return False   # nessun trader scelto: esce in silenzio (gira ogni 20 minuti)
        log.info("Nessun trader da copiare: metti i loro ID in copy_config.py (li trovi con: python ai4trade.py leaders)")
        return not args.scheduled

    state = load_state()
    target = target_portfolio(trading)

    if simulation:
        held = state.get("simulated", [])
    else:
        held = [p.symbol for p in trading.get_all_positions()]
    sells = [s for s in held if s not in target]
    buys = [s for s in target if s not in held]

    if not sells and not buys:
        log.info("Nessuna modifica: il portafoglio copia già i trader (%s)", ", ".join(target) or "vuoto")
        return not args.scheduled

    log.info("Piano: vendere %s | comprare %s", sells or "-", buys or "-")
    if args.dry_run:
        log.info("Modalità prova: nessun ordine inviato.")
        return True
    if simulation:
        state["simulated"] = target
        save_state(state)
        log.info("SIMULAZIONE: nessun ordine inviato. Per copiare davvero aggiungi le chiavi di un secondo "
                 "conto Alpaca paper (COPY_ALPACA_API_KEY e COPY_ALPACA_SECRET_KEY nel file .env).")
        return True
    if not trading.get_clock().is_open:
        log.info("Mercato chiuso: nessun ordine inviato.")
        return True
    fills.report_fills(trading, execute(trading, sells, buys), log, account_label="Conto copia")
    return True


def main():
    parser = argparse.ArgumentParser(description="Copia su Alpaca paper i trader scelti su AI-Trader")
    parser.add_argument("--dry-run", action="store_true", help="mostra il piano senza inviare ordini")
    parser.add_argument("--scheduled", action="store_true", help="esce subito se la borsa è chiusa")
    args = parser.parse_args()

    setup_logging()
    collector = notify.Collector()
    log.addHandler(collector)
    mode = "dry-run" if args.dry_run else ("pianificata" if args.scheduled else "manuale")
    title = f"Bot copia AI-Trader ({mode})"
    try:
        if run(args):
            notify.send_run_summary(title, collector)
    except ai4trade.Ai4TradeError as exc:
        # sito irraggiungibile: nessun ordine; avviso al massimo una volta al giorno
        log.warning("Dati di AI-Trader non disponibili, nessuna operazione: %s", exc)
        state, today = load_state(), str(datetime.now(NY).date())
        if not args.scheduled or state.get("last_alert") != today:
            state["last_alert"] = today
            save_state(state)
            notify.send_run_summary(title, collector)
    except Exception as exc:
        log.exception("Errore durante l'esecuzione")
        collector.lines.append(f"Errore: {exc}")
        notify.send_run_summary(f"{title}: ERRORE", collector, failed=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
