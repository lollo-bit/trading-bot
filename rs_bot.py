"""Bot a forza relativa su tutto il mercato azionario USA (Alpaca paper trading).

Ogni mattina:
  1. scarica da Alpaca (dati gratuiti) un anno di prezzi giornalieri delle azioni USA;
  2. tiene solo quelle liquide e in trend rialzista e le ordina per forza relativa;
  3. vende le azioni in portafoglio uscite dalla classifica, compra le migliori fino a 10;
  4. scrive un report in reports/daily/ e un log in logs/rs_bot.log.

Uso:
    python rs_bot.py              # scansione + ordini (solo a mercato aperto)
    python rs_bot.py --dry-run    # scansione + report, nessun ordine
    python rs_bot.py --scheduled  # come il primo, ma solo tra le 9:30 e le 10:00 ora di New York
"""

import argparse
import logging
import os
import re
import sys
import time as pytime
from datetime import datetime, time, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetClass, AssetStatus, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetAssetsRequest, GetCalendarRequest, GetOrdersRequest, MarketOrderRequest

import ai4trade
import fills
import notify
import rs_config as cfg

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "logs" / "rs_bot.log"
REPORT_DIR = BASE_DIR / "reports" / "daily"
NY = ZoneInfo("America/New_York")
SCHEDULE_WINDOW = (time(9, 30), time(10, 0))
BATCH = 400

# Nomi tipici di ETF, fondi e strumenti che non sono azioni ordinarie
NOT_A_STOCK = re.compile(
    r"\b(ETF|ETN|Fund|ProShares|Direxion|GraniteShares|Defiance|YieldMax|T-Rex|Tradr|"
    r"Leverage Shares|iShares|SPDR|Vanguard|MicroSectors|Roundhill|Global X|VanEck|WisdomTree|"
    r"First Trust|Leveraged|Inverse|Warrants?|Units?|Rights?|Preferred|Notes)\b",
    re.IGNORECASE,
)

log = logging.getLogger("rs_bot")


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


def get_clients():
    load_dotenv(BASE_DIR / ".env")
    key, secret = os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY")
    if not key or not secret:
        raise RuntimeError("Mancano ALPACA_API_KEY o ALPACA_SECRET_KEY nel file .env")
    if os.getenv("ALPACA_PAPER", "true").strip().lower() != "true":
        raise RuntimeError("Questo bot funziona solo in paper trading: imposta ALPACA_PAPER=true nel file .env")
    return TradingClient(key, secret, paper=True), StockHistoricalDataClient(key, secret)


# ---------------------------------------------------------------- dati

def stock_universe(trading: TradingClient) -> list:
    assets = trading.get_all_assets(
        GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY)
    )
    symbols = []
    for a in assets:
        exchange = getattr(a.exchange, "value", str(a.exchange))
        if not (a.tradable and a.fractionable) or exchange not in cfg.EXCHANGES:
            continue
        if any(ch in a.symbol for ch in "./-") or NOT_A_STOCK.search(a.name or ""):
            continue
        symbols.append(a.symbol)
    return sorted(set(symbols))


def fetch_bars(data: StockHistoricalDataClient, symbols: list) -> pd.DataFrame:
    """Barre giornaliere dell'ultimo anno abbondante, esclusa la giornata di oggi (parziale)."""
    end = datetime.now(NY) - timedelta(minutes=16)   # il piano gratuito vuole dati più vecchi di 15 minuti
    start = end - timedelta(days=400)
    frames = []
    for i in range(0, len(symbols), BATCH):
        chunk = symbols[i:i + BATCH]
        for attempt in range(3):
            try:
                df = data.get_stock_bars(StockBarsRequest(
                    symbol_or_symbols=chunk, timeframe=TimeFrame.Day, start=start, end=end,
                    adjustment=Adjustment.ALL, feed=DataFeed.SIP,
                )).df
                if not df.empty:
                    frames.append(df[["high", "close", "volume"]])
                break
            except Exception as exc:  # errori di rete o limiti di richieste: riprova
                log.warning("Lotto %d: tentativo %d fallito (%s)", i // BATCH + 1, attempt + 1, exc)
                pytime.sleep(5 * (attempt + 1))
        else:
            log.error("Lotto %d saltato dopo 3 tentativi", i // BATCH + 1)
    if not frames:
        raise RuntimeError("Nessun dato di prezzo ricevuto da Alpaca")
    bars = pd.concat(frames)
    dates = bars.index.get_level_values("timestamp").tz_convert(NY).date
    return bars[dates < datetime.now(NY).date()]


def market_trend(bars: pd.DataFrame) -> dict:
    """Filtro di mercato: SPY sopra o sotto la sua media a 200 giorni."""
    try:
        c = bars.xs(cfg.MARKET_SYMBOL, level="symbol")["close"].to_numpy()
    except KeyError:
        raise RuntimeError(f"Mancano i prezzi di {cfg.MARKET_SYMBOL}: non posso valutare il mercato")
    sma = c[-cfg.MARKET_SMA:].mean()
    return {"ok": bool(c[-1] > sma), "close": float(c[-1]), "sma": float(sma)}


def compute_table(bars: pd.DataFrame) -> pd.DataFrame:
    last_day = bars.index.get_level_values("timestamp").max()
    need = max(cfg.RS_WEIGHTS) + 1
    rows = []
    for sym, g in bars.groupby(level="symbol"):
        if sym == cfg.MARKET_SYMBOL or len(g) < 40 or g.index[-1][1] != last_day:   # titolo fermo
            continue
        c, h, v = g["close"].to_numpy(), g["high"].to_numpy(), g["volume"].to_numpy()
        price = c[-1]
        row = {"symbol": sym, "price": price, "dv60": float((c[-60:] * v[-60:]).mean())}
        if len(g) >= need:   # serve un anno di storia per il punteggio
            rets = {n: price / c[-1 - n] - 1 for n in cfg.RS_WEIGHTS}
            recent = c[-(cfg.GAP_LOOKBACK + 1):]
            row.update({
                "dollar_volume": float((c[-20:] * v[-20:]).mean()),
                "sma50": c[-50:].mean(),
                "sma200": c[-200:].mean(),
                "high52": h[-252:].max(),
                "max_move": float(np.max(np.abs(np.diff(recent) / recent[:-1]))),
                "vol20": float(np.mean(np.abs(np.diff(c[-21:]) / c[-21:-1]))),
                "r3m": rets[63], "r6m": rets[126], "r12m": rets[252],
                "score": sum(w * rets[n] for n, w in cfg.RS_WEIGHTS.items()),
            })
        rows.append(row)
    table = pd.DataFrame(rows).set_index("symbol")
    table.attrs["last_day"] = pd.Timestamp(last_day).tz_convert(NY).date()
    return table


def rank_stocks(table: pd.DataFrame) -> pd.DataFrame:
    table = table.copy()
    table["dv_rank"] = table.dv60.rank(ascending=False)
    full = table[table.score.notna()]
    liquid = full[(full.price >= cfg.MIN_PRICE) & (full.dollar_volume >= cfg.MIN_DOLLAR_VOLUME)].copy()
    liquid["rs_pct"] = liquid.score.rank(pct=True) * 100
    liquid["from_high"] = liquid.price / liquid.high52 - 1
    trend = (liquid.price > liquid.sma50) & (liquid.sma50 > liquid.sma200)
    near_high = liquid.from_high >= -cfg.MAX_FROM_HIGH
    big = liquid.dv_rank <= cfg.UNIVERSE_TOP
    calm = liquid.max_move <= cfg.MAX_DAILY_MOVE
    ranked = liquid[trend & near_high & big & calm].sort_values("score", ascending=False)
    ranked = ranked[~ranked.index.isin(cfg.EXCLUDE)]
    ranked["rank"] = range(1, len(ranked) + 1)
    ranked.attrs.update(table.attrs, liquid=len(liquid), total=len(table), big=int(big.sum()))
    return ranked


def why(row) -> str:
    return (
        f"Forza relativa nel {row.rs_pct:.0f}° percentile delle azioni liquide: "
        f"{row.r3m:+.0%} in 3 mesi, {row.r6m:+.0%} in 6, {row.r12m:+.0%} in 12. "
        f"Prezzo sopra le medie a 50 e 200 giorni, {abs(row.from_high):.0%} sotto il massimo di 52 settimane; "
        f"{row.dv_rank:.0f}ª azione più scambiata (${row.dollar_volume / 1e6:,.0f} mln al giorno), "
        f"movimento giornaliero massimo negli ultimi {cfg.GAP_LOOKBACK} giorni {row.max_move:.0%}."
    )


# ---------------------------------------------------------------- ordini

def open_order_symbols(trading: TradingClient) -> set:
    return {o.symbol for o in trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))}


def plan_trades(ranked: pd.DataFrame, held: list, market_ok: bool = True):
    if cfg.MARKET_FILTER and not market_ok:
        return list(held), [], []   # mercato in calo: vende tutto e non compra
    rank_of = ranked["rank"].to_dict()
    sells = [s for s in held if rank_of.get(s, 10**9) > cfg.EXIT_RANK]
    keep = [s for s in held if s not in sells]
    slots = max(cfg.MAX_POSITIONS - len(keep), 0)
    buys = [s for s in ranked.index if s not in held][:slots]
    return sells, keep, buys


def position_pct(ranked: pd.DataFrame, sym: str) -> float:
    if cfg.POSITION_SIZING == "volatility":
        vol = ranked.at[sym, "vol20"]
        if vol > 0:
            return min(cfg.VOL_TARGET / vol, cfg.MAX_POSITION_PCT)
    return cfg.POSITION_PCT


def execute(trading: TradingClient, sells: list, buys: list, order_ids: list, ranked=None) -> list:
    actions = []
    pending = open_order_symbols(trading)
    for sym in sells:
        if sym in pending:
            actions.append(f"VENDITA {sym} saltata: c'è già un ordine aperto")
            continue
        order = trading.close_position(sym)
        order_ids.append(order.id)
        actions.append(f"VENDITA {sym}: chiusa tutta la posizione (ordine {order.id})")
        log.info("ORDINE VENDITA %s (id %s)", sym, order.id)

    if sells:
        pytime.sleep(5)   # lascia eseguire le vendite prima di calcolare la liquidità
    account = trading.get_account()
    cash = float(account.cash)
    equity = float(account.equity)
    for sym in buys:
        target = round(equity * (position_pct(ranked, sym) if ranked is not None else cfg.POSITION_PCT), 2)
        if sym in pending:
            actions.append(f"ACQUISTO {sym} saltato: c'è già un ordine aperto")
            continue
        notional = round(min(target, cash - 1), 2)
        if notional < 1:
            actions.append(f"ACQUISTO {sym} saltato: liquidità insufficiente (${cash:,.2f})")
            log.info("Liquidità insufficiente per %s", sym)
            continue
        order = trading.submit_order(MarketOrderRequest(
            symbol=sym, notional=notional, side=OrderSide.BUY, time_in_force=TimeInForce.DAY,
        ))
        order_ids.append(order.id)
        cash -= notional
        actions.append(f"ACQUISTO {sym}: ${notional:,.2f} (ordine {order.id})")
        log.info("ORDINE ACQUISTO %s per $%.2f (id %s)", sym, notional, order.id)
    return actions


# ---------------------------------------------------------------- report

def write_report(ranked, held_positions, sells, buys, actions, mode, note, market) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now(NY).date()
    # le prove (dry-run) non sovrascrivono il report vero del giorno
    path = REPORT_DIR / (f"screening-{today}-prova.md" if mode.startswith("prova") else f"screening-{today}.md")
    top = ranked.head(cfg.MAX_POSITIONS)
    lines = [
        f"# Screening forza relativa – {today}",
        "",
        f"Modalità: **{mode}** · Dati fino alla chiusura del {ranked.attrs['last_day']} · "
        f"Azioni analizzate: {ranked.attrs['total']:,} · liquide: {ranked.attrs['liquid']:,} · "
        f"tra le {cfg.UNIVERSE_TOP} più scambiate, in trend, vicine ai massimi e senza salti: {len(ranked):,}",
        "",
        f"Mercato: {cfg.MARKET_SYMBOL} {market['close']:,.2f} contro media a {cfg.MARKET_SMA} giorni "
        f"{market['sma']:,.2f} → " + ("**sopra: si compra**" if market["ok"] else
                                      "**sotto: il bot resta in liquidità e non compra**"),
        "",
    ]
    if note:
        lines += [f"> {note}", ""]
    lines += [
        "## Le prime 10 della classifica",
        "",
        "| # | Titolo | Prezzo | 3 mesi | 6 mesi | 12 mesi | Dal massimo | Percentile FR |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for sym, r in top.iterrows():
        lines.append(
            f"| {int(r['rank'])} | {sym} | ${r.price:,.2f} | {r.r3m:+.0%} | {r.r6m:+.0%} | {r.r12m:+.0%} | "
            f"{r.from_high:.0%} | {r.rs_pct:.0f} |"
        )
    lines += ["", "### Perché sono in classifica", ""]
    for sym, r in top.iterrows():
        lines.append(f"- **{sym}** – {why(r)}")

    lines += ["", "## Operazioni", ""]
    if actions:
        lines += [f"- {a}" for a in actions]
    else:
        planned = [f"vendere {s}" for s in sells] + [f"comprare {s}" for s in buys]
        lines.append("- Nessun ordine inviato." + (f" Il piano sarebbe: {', '.join(planned)}." if planned else ""))

    lines += ["", "## Portafoglio gestito dal bot (prima delle operazioni)", ""]
    if held_positions:
        rank_of = ranked["rank"].to_dict()
        lines += ["| Titolo | Valore | Guadagno/perdita | Posizione in classifica |", "|---|---|---|---|"]
        for p in held_positions:
            pos = rank_of.get(p.symbol)
            lines.append(
                f"| {p.symbol} | ${float(p.market_value):,.2f} | {float(p.unrealized_plpc):+.1%} | "
                f"{pos if pos else 'fuori dai filtri'} |"
            )
    else:
        lines.append("Nessuna posizione.")

    lines += [
        "",
        "## Regole usate",
        "",
        f"- Azioni USA ordinarie su {', '.join(cfg.EXCHANGES)}, prezzo ≥ ${cfg.MIN_PRICE:.0f}, "
        f"scambi medi ≥ ${cfg.MIN_DOLLAR_VOLUME / 1e6:.0f} mln/giorno, almeno 1 anno di storia, "
        f"tra le {cfg.UNIVERSE_TOP} più scambiate degli ultimi 60 giorni.",
        f"- Esclusi i titoli con un movimento di oltre il {cfg.MAX_DAILY_MOVE:.0%} in un giorno negli ultimi "
        f"{cfg.GAP_LOOKBACK} giorni.",
        f"- Filtro di mercato: con {cfg.MARKET_SYMBOL} sotto la media a {cfg.MARKET_SMA} giorni vende tutto "
        "e non compra.",
        "- Trend: prezzo sopra la media a 50 giorni e media a 50 sopra quella a 200; "
        f"non più del {cfg.MAX_FROM_HIGH:.0%} sotto il massimo di 52 settimane.",
        "- Punteggio: 40% rendimento a 3 mesi + 20% ciascuno a 6, 9 e 12 mesi.",
        f"- Compra le prime {cfg.MAX_POSITIONS} ({cfg.POSITION_PCT:.0%} del conto ciascuna), vende quando un titolo "
        f"esce dalle prime {cfg.EXIT_RANK} o dai filtri. Esclusi: {', '.join(cfg.EXCLUDE) or 'nessuno'}.",
        "",
        "_Classifica calcolata con regole meccaniche su conto paper: non è un consiglio di investimento._",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- main

def run(args):
    now_ny = datetime.now(NY)
    if args.scheduled and not (SCHEDULE_WINDOW[0] <= now_ny.time() <= SCHEDULE_WINDOW[1]):
        log.info("Esecuzione pianificata fuori dalla finestra 9:30-10:00 ET (ora NY %s): salto.",
                 now_ny.strftime("%H:%M"))
        return False  # niente notifica per le esecuzioni saltate

    trading, data = get_clients()
    if args.cloud and not trading.get_clock().is_open:
        log.info("Borsa USA chiusa in questo momento: nessuna operazione.")
        return False
    if args.scheduled and not trading.get_calendar(GetCalendarRequest(start=now_ny.date(), end=now_ny.date())):
        log.info("Oggi (%s) la borsa USA è chiusa: nessuna operazione.", now_ny.date())
        return

    t0 = pytime.time()
    symbols = stock_universe(trading)
    log.info("Universo: %d azioni. Scarico i prezzi...", len(symbols))
    bars = fetch_bars(data, symbols + [cfg.MARKET_SYMBOL])
    market = market_trend(bars)
    ranked = rank_stocks(compute_table(bars))
    log.info("Analisi completata in %.0f s: %d liquide, %d passano i filtri.",
             pytime.time() - t0, ranked.attrs["liquid"], len(ranked))
    log.info("Prime 10: %s", ", ".join(ranked.index[:cfg.MAX_POSITIONS]))
    log.info("Mercato: %s %.2f, media %d giorni %.2f -> %s", cfg.MARKET_SYMBOL, market["close"], cfg.MARKET_SMA,
             market["sma"], "sopra, si compra" if market["ok"] else "SOTTO: resto in liquidità, non compro")

    held_positions = [p for p in trading.get_all_positions() if p.symbol not in cfg.EXCLUDE]
    sells, keep, buys = plan_trades(ranked, [p.symbol for p in held_positions], market["ok"])
    log.info("Piano: vendere %s | tenere %s | comprare %s", sells or "-", keep or "-", buys or "-")

    actions, note, order_ids = [], "", []
    if args.dry_run:
        mode, note = "prova (dry-run)", "Modalità prova: nessun ordine inviato."
    elif not trading.get_clock().is_open:
        mode, note = "manuale", "Mercato chiuso: nessun ordine inviato, solo analisi."
        log.info(note)
    else:
        mode = "GitHub" if args.cloud else ("pianificata" if args.scheduled else "manuale")
        actions = execute(trading, sells, buys, order_ids, ranked)

    path = write_report(ranked, held_positions, sells, buys, actions, mode, note, market)
    log.info("Report scritto: %s", path)

    if order_ids:
        fills.report_fills(trading, order_ids, log)   # avviso Telegram con l'esito di ogni ordine
    if not args.dry_run:
        # pubblica su AI-Trader gli ordini eseguiti (anche quelli rimasti indietro da altre esecuzioni)
        ai4trade.publish_fills(trading, log, order_ids)


def main():
    parser = argparse.ArgumentParser(description="Bot a forza relativa su Alpaca paper trading")
    parser.add_argument("--dry-run", action="store_true", help="analisi e report senza ordini")
    parser.add_argument("--scheduled", action="store_true", help="procede solo tra le 9:30 e le 10:00 ET")
    parser.add_argument("--cloud", action="store_true", help="esecuzione da GitHub Actions: solo a borsa aperta")
    args = parser.parse_args()

    setup_logging()
    collector = notify.Collector()
    log.addHandler(collector)
    mode = "dry-run" if args.dry_run else ("GitHub" if args.cloud else ("pianificata" if args.scheduled else "manuale"))
    log.info("===== Avvio bot forza relativa (%s) =====", mode)
    try:
        if run(args) is not False:
            notify.send_run_summary(f"Bot forza relativa ({mode})", collector)
    except Exception as exc:
        log.exception("Errore durante l'esecuzione")
        collector.lines.append(f"Errore: {exc}")
        notify.send_run_summary(f"Bot forza relativa ({mode}): ERRORE", collector, failed=True)
        sys.exit(1)
    finally:
        log.info("===== Fine =====")


if __name__ == "__main__":
    main()
