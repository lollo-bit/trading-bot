"""Avvisi Telegram sull'esito degli ordini, inviati dai bot stessi subito dopo averli inviati.

Funziona ovunque giri il bot (PC o GitHub Actions): aspetta qualche minuto che gli ordini
vengano eseguiti e manda un messaggio per ciascuno ("✅ Vendita eseguita: KOD ...").
Non solleva mai eccezioni: un problema con gli avvisi non deve fermare il bot.
"""

import time

from alpaca.trading.enums import OrderStatus

import notify
from telegram_bot import FINAL_NOT_FILLED, order_detail


def report_fills(trading, order_ids, logger, max_wait: int = 240, account_label: str = ""):
    if not order_ids:
        return
    try:
        ids = [str(i) for i in order_ids]
        final, pending = {}, set(ids)
        deadline = time.time() + max_wait
        while pending:
            for oid in list(pending):
                o = trading.get_order_by_id(oid)
                if o.status == OrderStatus.FILLED or o.status in FINAL_NOT_FILLED:
                    final[oid] = o
                    pending.discard(oid)
            if not pending or time.time() > deadline:
                break
            time.sleep(10)

        suffix = f"\n{account_label}" if account_label else ""
        for oid in ids:
            o = final.get(oid) or trading.get_order_by_id(oid)
            side = "Acquisto" if o.side.value == "buy" else "Vendita"
            done = "Acquisto eseguito" if o.side.value == "buy" else "Vendita eseguita"
            if o.status == OrderStatus.FILLED:
                text = f"✅ {done}: {o.symbol}\n{order_detail(o)}"
            elif o.status in FINAL_NOT_FILLED:
                partial = " (eseguito in parte)" if float(o.filled_qty or 0) else ""
                text = f"⚠️ {side} {o.symbol} non eseguito: ordine {o.status.value}{partial}\n{order_detail(o)}"
            else:
                text = (f"⏳ {side} {o.symbol}: non ancora eseguito dopo {max_wait // 60} minuti "
                        f"(stato {o.status.value}). Lo vedi con /ordini.")
            logger.info("Esito ordine: %s", text.replace("\n", " | "))
            notify.send(text + suffix)
    except Exception as exc:
        logger.warning("Avvisi sugli ordini non inviati (%s)", exc)
