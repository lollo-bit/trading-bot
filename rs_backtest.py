"""Backtest della strategia a forza relativa (la stessa logica di rs_bot.py) con varianti.

Simula giorno per giorno: segnali calcolati sulla chiusura, ordini all'apertura del giorno dopo
(come fa il bot alle 9:30), costo di 0,1% per ogni compravendita.

ATTENZIONE: l'universo è quello delle azioni quotate OGGI (le società fallite o delistate mancano),
quindi i rendimenti assoluti sono ottimistici. Serve soprattutto a CONFRONTARE le varianti.

Uso:
    python rs_backtest.py              # scarica i dati (la prima volta, qualche minuto) e confronta le varianti
    python rs_backtest.py --refresh    # riscarica i dati
"""

import argparse
import pickle
import sys
import time as pytime
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

import rs_bot
import rs_config as cfg

BASE_DIR = Path(__file__).resolve().parent
CACHE = BASE_DIR / "data_cache" / "bars_history.pkl"
START = "2019-01-01"          # un anno di riscaldamento: i segnali partono dal 2020
OOS_START = "2024-01-01"      # dati "fuori campione": non usati per scegliere le varianti
SLIPPAGE = 0.001
BATCH = 200


# ---------------------------------------------------------------- dati

def download(refresh=False) -> dict:
    if CACHE.exists() and not refresh:
        age_days = (pytime.time() - CACHE.stat().st_mtime) / 86400
        if age_days < 7:
            return pickle.loads(CACHE.read_bytes())
    trading, data = rs_bot.get_clients()
    symbols = rs_bot.stock_universe(trading) + ["SPY"]
    end = datetime.now(rs_bot.NY) - timedelta(minutes=16)
    frames = []
    t0 = pytime.time()
    for i in range(0, len(symbols), BATCH):
        chunk = symbols[i:i + BATCH]
        for attempt in range(3):
            try:
                df = data.get_stock_bars(StockBarsRequest(
                    symbol_or_symbols=chunk, timeframe=TimeFrame.Day, start=pd.Timestamp(START, tz=rs_bot.NY),
                    end=end, adjustment=Adjustment.ALL, feed=DataFeed.SIP,
                )).df
                if not df.empty:
                    frames.append(df[["open", "high", "close", "volume"]])
                break
            except Exception as exc:
                print(f"  lotto {i // BATCH + 1}: tentativo {attempt + 1} fallito ({exc})", file=sys.stderr)
                pytime.sleep(5 * (attempt + 1))
        print(f"  scaricati {min(i + BATCH, len(symbols))}/{len(symbols)} titoli ({pytime.time() - t0:.0f} s)",
              flush=True)
    bars = pd.concat(frames)
    ts = bars.index.get_level_values("timestamp").tz_convert(rs_bot.NY).normalize().tz_localize(None)
    bars.index = pd.MultiIndex.from_arrays([bars.index.get_level_values("symbol"), ts], names=["symbol", "date"])
    wide = {col: bars[col].unstack("symbol").sort_index() for col in ["open", "high", "close", "volume"]}
    today = pd.Timestamp(datetime.now(rs_bot.NY).date())
    wide = {k: v[v.index < today] for k, v in wide.items()}   # niente barra parziale di oggi
    CACHE.parent.mkdir(exist_ok=True)
    CACHE.write_bytes(pickle.dumps(wide))
    return wide


# ---------------------------------------------------------------- segnali

def signals(d: dict, p: dict) -> dict:
    C, H, V = d["close"], d["high"], d["volume"]
    stocks = [s for s in C.columns if s != "SPY" and s not in cfg.EXCLUDE]
    C, H, V = C[stocks], H[stocks], V[stocks]
    dv = (C * V).rolling(20, min_periods=15).mean()
    sma50, sma200 = C.rolling(50).mean(), C.rolling(200).mean()
    high52 = H.rolling(252, min_periods=200).max()
    if p.get("score") == "clenow":
        score = clenow_score(C, p.get("clenow_days", 90))
    else:
        score = sum(w * (C / C.shift(n) - 1) for n, w in p["weights"].items())
    eligible = (
        C.shift(max(p["weights"])).notna()
        & (C >= cfg.MIN_PRICE) & (dv >= cfg.MIN_DOLLAR_VOLUME)
        & (C > sma50) & (sma50 > sma200)
        & (C / high52 - 1 >= -cfg.MAX_FROM_HIGH)
    )
    if p.get("universe_top"):
        # solo le N azioni più scambiate (in dollari, ultimi 60 giorni): in pratica le grandi aziende
        dv60 = (C * V).rolling(60, min_periods=40).mean()
        eligible &= dv60.rank(axis=1, ascending=False) <= p["universe_top"]
    if p.get("gap_filter"):
        biggest_move = C.pct_change(fill_method=None).abs().rolling(90, min_periods=60).max()
        eligible &= biggest_move <= p["gap_filter"]
    rank = score.where(eligible).rank(axis=1, ascending=False, method="first")

    spy = d["close"]["SPY"]
    regime = spy > spy.rolling(200).mean()
    # volatilità: ampiezza media giornaliera (in % del prezzo) degli ultimi 20 giorni
    vol = C.pct_change(fill_method=None).abs().rolling(20, min_periods=15).mean()
    return {"rank": rank, "regime": regime, "vol": vol}


def clenow_score(C: pd.DataFrame, n: int = 90) -> pd.DataFrame:
    """Punteggio di Clenow: pendenza annualizzata della retta di regressione sul log del prezzo
    negli ultimi n giorni, moltiplicata per R² (premia le salite regolari, penalizza i balzi)."""
    y = np.log(C.where(C > 0))
    j = np.arange(len(y), dtype=float)
    sy = y.rolling(n).sum()
    sjy = y.mul(j, axis=0).rolling(n).sum()
    syy = (y * y).rolling(n).sum()
    start = pd.Series(j - n + 1, index=y.index)
    sxy = sjy.sub(sy.mul(start, axis=0)) - (n - 1) / 2 * sy        # somma (x - media x) * y
    sxx = n * (n * n - 1) / 12
    slope = sxy / sxx
    var_y = syy - sy * sy / n
    r2 = (sxy * sxy) / (sxx * var_y)
    return (np.exp(slope * 252) - 1) * r2


# ---------------------------------------------------------------- simulazione

def simulate(d: dict, p: dict, sig: dict) -> pd.Series:
    O, Cf = d["open"], d["close"].ffill()
    rank, regime, vol = sig["rank"], sig["regime"], sig["vol"]
    dates = rank.index
    start = dates.searchsorted(pd.Timestamp("2020-01-02"))
    cash, held = 1.0, {}       # held: simbolo -> numero di azioni
    peak = {}                  # prezzo massimo da quando è in portafoglio (per lo stop)
    curve = {}
    trades = 0
    for i in range(start, len(dates) - 1):
        t, nxt = dates[i], dates[i + 1]
        # settimanale: si opera solo il primo giorno di borsa della settimana
        trade_today = not p.get("weekly") or nxt.isocalendar().week != t.isocalendar().week

        def px_open(s):
            v = O.at[nxt, s]
            return v if v == v and v > 0 else Cf.at[t, s]

        stop = p.get("trailing_stop")
        for s in list(held):
            peak[s] = max(peak.get(s, 0), Cf.at[t, s])
            exit_all = p.get("regime_exit") and not regime.loc[t]
            if exit_all or (stop and Cf.at[t, s] < peak[s] * (1 - stop)):
                cash += held.pop(s) * px_open(s) * (1 - SLIPPAGE)
                peak.pop(s, None)
                trades += 1
        if trade_today:
            r = rank.loc[t]
            for s in list(held):
                if not (r.get(s, np.nan) <= p["exit_rank"]):
                    cash += held.pop(s) * px_open(s) * (1 - SLIPPAGE)
                    peak.pop(s, None)
                    trades += 1
            if regime.loc[t] or not p.get("regime"):
                equity = cash + sum(q * px_open(s) for s, q in held.items())
                slots = p["max_positions"] - len(held)
                if slots > 0:
                    for s in r.dropna().sort_values().index:
                        if slots == 0:
                            break
                        if s in held:
                            continue
                        if p.get("vol_target"):
                            v = vol.at[t, s]
                            pct = min(p["vol_target"] / v, p["max_pct"]) if v and v == v else p["position_pct"]
                        else:
                            pct = p["position_pct"]
                        value = min(equity * pct, cash)
                        if value <= equity * 0.01:
                            break
                        price = px_open(s) * (1 + SLIPPAGE)
                        held[s] = value / price
                        cash -= value
                        slots -= 1
                        trades += 1
        curve[nxt] = cash + sum(q * Cf.at[nxt, s] for s, q in held.items())
    out = pd.Series(curve)
    out.attrs["trades"] = trades
    return out


def stats(curve: pd.Series) -> dict:
    if len(curve) < 20:
        return {}
    rets = curve.pct_change().dropna()
    years = (curve.index[-1] - curve.index[0]).days / 365.25
    cagr = (curve.iloc[-1] / curve.iloc[0]) ** (1 / years) - 1
    dd = (curve / curve.cummax() - 1).min()
    sharpe = rets.mean() / rets.std() * np.sqrt(252) if rets.std() else 0
    return {"CAGR": cagr, "MaxDD": dd, "Sharpe": sharpe, "Calmar": cagr / abs(dd) if dd else 0}


# Parametri della strategia che gira davvero (letti da rs_config.py)
LIVE = {
    "weights": cfg.RS_WEIGHTS, "max_positions": cfg.MAX_POSITIONS, "position_pct": cfg.POSITION_PCT,
    "exit_rank": cfg.EXIT_RANK, "universe_top": cfg.UNIVERSE_TOP, "gap_filter": cfg.MAX_DAILY_MOVE,
    "regime": cfg.MARKET_FILTER, "regime_exit": cfg.MARKET_FILTER,
    "vol_target": cfg.VOL_TARGET if cfg.POSITION_SIZING == "volatility" else None,
    "max_pct": cfg.MAX_POSITION_PCT,
}
# La strategia originale (fino al 17/12/2026), per confronto
ORIGINAL = {**LIVE, "universe_top": None, "gap_filter": None, "regime": False, "regime_exit": False}

# Ogni variante parte da LIVE e cambia solo quello che è scritto.
# Registro dei test del 17/12/2026 (IS 2020-23 / OOS 2024-26, rendimento annuo e calo massimo):
#   originale -4,9%/-76% | -1,5%/-54%      scelta attuale +26,6%/-32% | +40,4%/-49%
#   20 posizioni +20,3%/-30% | +34,5%/-44%  Clenow (pendenza×R²) peggiore: +5..8%/-30%
#   stop 20%, taglia per volatilità, operare 1 volta a settimana: nessun miglioramento.
VARIANTS = {
    "originale (fino al 17/12)": ORIGINAL,
    "attuale (rs_config)": {},
    "senza filtro mercato": {"regime": False, "regime_exit": False},
    "filtro mercato solo sugli acquisti": {"regime_exit": False},
    "salti 15%": {"gap_filter": 0.15},
    "senza filtro salti": {"gap_filter": None},
    "top 300": {"universe_top": 300},
    "top 1000": {"universe_top": 1000},
    "20 posizioni": {"max_positions": 20, "position_pct": 0.045, "exit_rank": 50},
    "uscita dalle prime 20": {"exit_rank": 20},
    "uscita dalle prime 50": {"exit_rank": 50},
    "stop 20%": {"trailing_stop": 0.20},
    "settimanale": {"weekly": True},
    "taglia per volatilità": {"vol_target": 0.003, "max_pct": 0.15},
    "taglia uguale": {"vol_target": None},
    "punteggio Clenow": {"score": "clenow"},
    "punteggio 6-12 mesi": {"weights": {126: 0.5, 252: 0.5}},
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--only", help="esegue solo le varianti il cui nome contiene questo testo")
    args = parser.parse_args()

    print("Carico i dati storici...", flush=True)
    d = download(args.refresh)
    print(f"Dati: {d['close'].shape[1]} titoli, dal {d['close'].index[0].date()} al {d['close'].index[-1].date()}\n")

    spy = d["close"]["SPY"].loc["2020-01-02":]
    rows = []
    for name, extra in VARIANTS.items():
        if args.only and args.only not in name:
            continue
        p = {**LIVE, **extra}
        t0 = pytime.time()
        curve = simulate(d, p, signals(d, p))
        row = {"variante": name, "trade/anno": curve.attrs["trades"] / ((curve.index[-1] - curve.index[0]).days / 365.25)}
        for label, part in (("IS", curve.loc[:OOS_START]), ("OOS", curve.loc[OOS_START:])):
            for k, v in stats(part).items():
                row[f"{label} {k}"] = v
        rows.append(row)
        print(f"  {name}: fatto in {pytime.time() - t0:.0f} s", flush=True)
    for label, part in (("IS", spy.loc[:OOS_START]), ("OOS", spy.loc[OOS_START:])):
        for k, v in stats(part).items():
            rows[-1].setdefault("_spy", {})[f"{label} {k}"] = v
    spy_row = {"variante": "SPY (comprare e tenere)", "trade/anno": 0, **rows[-1].pop("_spy")}
    table = pd.DataFrame(rows + [spy_row]).set_index("variante")
    fmt = {c: "{:.1%}".format for c in table.columns if "CAGR" in c or "MaxDD" in c}
    print("\nIS = 2020-2023 (usato per scegliere) · OOS = dal 2024 (verifica)\n")
    print(table.to_string(formatters={**fmt, **{c: "{:.2f}".format for c in table.columns if "Sharpe" in c or "Calmar" in c},
                                      "trade/anno": "{:.0f}".format}))


if __name__ == "__main__":
    main()
