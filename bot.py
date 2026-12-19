"""Bot di trading con incrocio di medie mobili (SMA) su Alpaca paper trading, per ogni titolo di config.SYMBOLS.

Uso:
    python bot.py              # calcola il segnale e, se c'è un incrocio, invia l'ordine
    python bot.py --dry-run    # calcola il segnale senza inviare ordini
    python bot.py --scheduled  # come sopra, ma procede solo alle 9:30 ET di un giorno di borsa
                               # (usato dall'attività pianificata di Windows)

Ogni esecuzione viene registrata in logs/bot.log.
"""

import argparse
import logging
import os
import sys
from datetime import datetime, time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from alpaca.common.exceptions import APIError
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetCalendarRequest, GetOrdersRequest, MarketOrderRequest

import ai4trade
import config
import fills
import notify

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "logs" / "bot.log"
NY = ZoneInfo("America/New_York")

# Finestra in cui l'esecuzione pianificata è valida (ora di New York)
SCHEDULE_WINDOW = (time(9, 25), time(9, 45))

log = logging.getLogger("bot")


def setup_logging():
    LOG_FILE.parent.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)

    log.setLevel(logging.INFO)
    log.addHandler(file_handler)
    log.addHandler(console)


def fetch_closes(symbol: str, days: int) -> pd.Series:
    """Chiusure giornaliere degli ultimi `days` giorni di borsa CONCLUSI.

    La barra di oggi viene esclusa: a mercato aperto è ancora parziale.
    """
    # 1 anno di calendario copre abbondantemente 100 giorni di borsa
    try:
        history = yf.Ticker(symbol).history(period="1y", interval="1d", auto_adjust=True)
    except Exception as exc:
        log.warning("yfinance non risponde (%s): uso i dati di Alpaca", exc)
        history = pd.DataFrame()
    if history.empty:
        # Yahoo a volte blocca i server cloud (GitHub Actions): stessi prezzi giornalieri presi da Alpaca
        closes = fetch_closes_alpaca(symbol)
    else:
        closes = history["Close"].dropna()
    today_ny = datetime.now(NY).date()
    closes = closes[[ts.date() < today_ny for ts in closes.index]]
    return closes.tail(days)


def fetch_closes_alpaca(symbol: str) -> pd.Series:
    from datetime import timedelta
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    load_dotenv(BASE_DIR / ".env")
    data = StockHistoricalDataClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"))
    end = datetime.now(NY) - timedelta(minutes=16)
    bars = data.get_stock_bars(StockBarsRequest(
        symbol_or_symbols=symbol, timeframe=TimeFrame.Day, start=end - timedelta(days=365), end=end,
        adjustment=Adjustment.ALL, feed=DataFeed.SIP,
    )).df
    if bars.empty:
        raise RuntimeError(f"Nessun dato ricevuto per {symbol} né da yfinance né da Alpaca")
    closes = bars.xs(symbol, level="symbol")["close"]
    closes.index = closes.index.tz_convert(NY)
    return closes


def detect_crossover(closes: pd.Series, short_window: int, long_window: int):
    """Restituisce 'buy', 'sell' o None confrontando gli ultimi due giorni.

    'buy'  = la media corta passa da sotto (o pari) a sopra la media lunga
    'sell' = la media corta passa da sopra (o pari) a sotto la media lunga
    """
    if len(closes) < long_window + 1:
        raise ValueError(
            f"Servono almeno {long_window + 1} chiusure, ricevute {len(closes)}"
        )

    short_ma = closes.rolling(short_window).mean()
    long_ma = closes.rolling(long_window).mean()

    prev_diff = short_ma.iloc[-2] - long_ma.iloc[-2]
    curr_diff = short_ma.iloc[-1] - long_ma.iloc[-1]

    if prev_diff <= 0 < curr_diff:
        signal = "buy"
    elif prev_diff >= 0 > curr_diff:
        signal = "sell"
    else:
        signal = None

    return signal, short_ma, long_ma


def get_trading_client() -> TradingClient:
    load_dotenv(BASE_DIR / ".env")
    api_key = os.getenv("ALPACA_API_KEY")
    secret_key = os.getenv("ALPACA_SECRET_KEY")
    paper = os.getenv("ALPACA_PAPER", "true").strip().lower() == "true"

    if not api_key or not secret_key:
        raise RuntimeError("Mancano ALPACA_API_KEY o ALPACA_SECRET_KEY nel file .env")
    if not paper:
        raise RuntimeError("Questo bot funziona solo in paper trading: imposta ALPACA_PAPER=true nel file .env")

    return TradingClient(api_key, secret_key, paper=True)


def is_trading_day(client: TradingClient) -> bool:
    today = datetime.now(NY).date()
    days = client.get_calendar(GetCalendarRequest(start=today, end=today))
    return len(days) > 0


def current_position_qty(client: TradingClient, symbol: str) -> float:
    try:
        return float(client.get_open_position(symbol).qty)
    except APIError:
        return 0.0  # nessuna posizione aperta


def has_open_orders(client: TradingClient, symbol: str) -> bool:
    orders = client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol])
    )
    return len(orders) > 0


def place_order(client: TradingClient, symbol: str, qty: int, side: OrderSide):
    order = client.submit_order(
        MarketOrderRequest(
            symbol=symbol,
            qty=qty,
            side=side,
            time_in_force=TimeInForce.DAY,
        )
    )
    log.info("ORDINE INVIATO: %s %d %s (id %s, stato %s)",
             side.value.upper(), qty, symbol, order.id, order.status)
    return order


def run(args):
    client = None if args.dry_run else get_trading_client()
    order_ids = []
    result = trade(args, client, order_ids)
    if client is not None and order_ids:
        fills.report_fills(client, order_ids, log)   # avviso Telegram con l'esito di ogni ordine
    if client is not None and result is not False:
        # pubblica su AI-Trader gli ordini eseguiti (anche quelli rimasti indietro da altre esecuzioni)
        ai4trade.publish_fills(client, log, order_ids)
    return result


def trade(args, client, order_ids: list):
    now_ny = datetime.now(NY)

    if args.scheduled:
        start, end = SCHEDULE_WINDOW
        if not (start <= now_ny.time() <= end):
            # L'attività parte sia alle 14:30 che alle 15:30 ora italiana per coprire
            # le settimane in cui USA ed Europa cambiano l'ora in date diverse:
            # una delle due esecuzioni esce qui.
            log.info("Esecuzione pianificata fuori dalle 9:30 ET (ora NY %s): salto.",
                     now_ny.strftime("%H:%M"))
            return False  # niente notifica per le esecuzioni saltate

    if args.cloud and client is not None and not client.get_clock().is_open:
        log.info("Borsa USA chiusa in questo momento: nessuna operazione.")
        return False

    if client is not None and not is_trading_day(client):
        log.info("Oggi (%s) la borsa USA è chiusa: nessuna operazione.", now_ny.date())
        return

    failed = []
    for symbol in config.SYMBOLS:
        try:
            trade_symbol(args, client, order_ids, symbol)
        except Exception:
            # un errore su un titolo non deve fermare gli altri
            log.exception("Errore su %s", symbol)
            failed.append(symbol)
    if failed:
        raise RuntimeError(f"errore su {', '.join(failed)}")


def trade_symbol(args, client, order_ids: list, symbol: str):
    log.info("--- %s ---", symbol)
    closes = fetch_closes(symbol, config.LOOKBACK_DAYS)
    signal, short_ma, long_ma = detect_crossover(closes, config.SHORT_WINDOW, config.LONG_WINDOW)

    log.info("%s ultima chiusura %s: %.2f", symbol, closes.index[-1].date(), closes.iloc[-1])
    log.info("SMA%d: %.2f (giorno prima %.2f)", config.SHORT_WINDOW, short_ma.iloc[-1], short_ma.iloc[-2])
    log.info("SMA%d: %.2f (giorno prima %.2f)", config.LONG_WINDOW, long_ma.iloc[-1], long_ma.iloc[-2])

    if signal is None:
        log.info("Nessun incrocio tra gli ultimi due giorni: nessun ordine.")
        return

    log.info("Incrocio rilevato: segnale %s", signal.upper())

    if args.dry_run:
        log.info("Modalità --dry-run: nessun ordine inviato.")
        return

    if has_open_orders(client, symbol):
        log.info("C'è già un ordine aperto su %s: non ne invio un altro.", symbol)
        return

    held = current_position_qty(client, symbol)

    if signal == "buy":
        if held >= config.TRADE_QTY:
            log.info("Hai già %g azioni %s: acquisto saltato (evita doppi ordini).", held, symbol)
            return
        order_ids.append(place_order(client, symbol, config.TRADE_QTY, OrderSide.BUY).id)
    else:
        if held < config.TRADE_QTY:
            log.info("Hai %g azioni %s: niente da vendere (il bot non va allo scoperto).", held, symbol)
            return
        order_ids.append(place_order(client, symbol, config.TRADE_QTY, OrderSide.SELL).id)


def main():
    parser = argparse.ArgumentParser(description="Bot SMA crossover su Alpaca paper trading")
    parser.add_argument("--dry-run", action="store_true", help="mostra il segnale senza inviare ordini")
    parser.add_argument("--scheduled", action="store_true",
                        help="procede solo tra le 9:25 e le 9:45 ora di New York")
    parser.add_argument("--cloud", action="store_true",
                        help="esecuzione da GitHub Actions: procede solo a borsa aperta")
    args = parser.parse_args()

    setup_logging()
    collector = notify.Collector()
    log.addHandler(collector)
    mode = "dry-run" if args.dry_run else ("GitHub" if args.cloud else ("pianificata" if args.scheduled else "manuale"))
    log.info("===== Avvio bot (%s) =====", mode)
    try:
        if run(args) is not False:
            notify.send_run_summary(f"Bot medie {' + '.join(config.SYMBOLS)} ({mode})", collector)
    except Exception as exc:
        log.exception("Errore durante l'esecuzione")
        collector.lines.append(f"Errore: {exc}")
        notify.send_run_summary(f"Bot medie {' + '.join(config.SYMBOLS)} ({mode}): ERRORE", collector, failed=True)
        sys.exit(1)
    finally:
        log.info("===== Fine =====")


if __name__ == "__main__":
    main()
