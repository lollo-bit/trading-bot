"""Report serale su Telegram, dopo la chiusura della borsa USA.

Per ogni conto Alpaca paper (principale e, se configurato, quello del bot copia):
  - guadagno/perdita del giorno, confrontato con l'indice SPY;
  - risultato dall'apertura del conto;
  - calo dal massimo raggiunto, con un avviso quando supera il 10%, 20% o 30%
    (solo un avviso: non cambia il comportamento dei bot);
  - migliori e peggiori posizioni del giorno.

Uso:
    python daily_report.py              # invia il report
    python daily_report.py --scheduled  # solo tra le 16:05 e le 23:59 ora di New York, una volta al giorno
                                        # (finestra ampia: GitHub Actions avvia spesso con ore di ritardo)
    python daily_report.py --print      # lo mostra a schermo senza inviarlo
"""

import json
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.enums import DataFeed
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.requests import GetCalendarRequest, GetPortfolioHistoryRequest

import notify
import telegram_bot as tb

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state" / "daily_report.json"
WINDOW = (time(16, 5), time(23, 59))
DD_LEVELS = [0.10, 0.20, 0.30]


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def spy_day_change() -> float | None:
    import os
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
    try:
        data = StockHistoricalDataClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"))
        end = datetime.now(tb.NY) - timedelta(minutes=16)
        bars = data.get_stock_bars(StockBarsRequest(symbol_or_symbols="SPY", timeframe=TimeFrame.Day,
                                                    start=end - timedelta(days=10), end=end, feed=DataFeed.SIP)).df
        c = bars["close"].to_numpy()
        return c[-1] / c[-2] - 1
    except Exception:
        return None


def account_section(name: str, client, state: dict, alerts: list) -> str:
    a = client.get_account()
    equity, last = float(a.equity), float(a.last_equity)
    day = equity - last
    hist = client.get_portfolio_history(GetPortfolioHistoryRequest(period="1A", timeframe="1D"))
    values = [v for v in (hist.equity or []) if v] + [equity]
    start_value = float(hist.base_value or values[0])
    peak = max(values)
    dd = equity / peak - 1 if peak else 0

    # avviso sul calo dal massimo, una volta per livello (si azzera a un nuovo massimo)
    key = f"dd_level_{name}"
    level = state.get(key, 0.0)
    if equity >= peak:
        level = 0.0
    for lv in DD_LEVELS:
        if -dd >= lv > level:
            level = lv
            alerts.append(f"⚠️ Conto {name}: il valore è sceso del {-dd:.0%} dal massimo ({tb.money(peak)}). "
                          "I bot continuano a seguire le loro regole; è un avviso, non un ordine.")
    state[key] = level

    lines = [
        f"🏦 Conto {name}",
        f"Valore: {tb.money(equity)}",
        f"Oggi: {tb.signed(day)} ({day / last * 100 if last else 0:+.2f}%)",
        f"Dall'inizio: {tb.signed(equity - start_value)} ({(equity / start_value - 1) * 100 if start_value else 0:+.1f}%)",
        f"Calo dal massimo: {dd * 100:.1f}%",
        f"Liquidità: {tb.money(float(a.cash))}",
    ]
    positions = client.get_all_positions()
    if positions:
        movers = sorted(positions, key=lambda p: float(p.change_today or 0), reverse=True)
        best, worst = movers[0], movers[-1]
        lines.append(f"Meglio oggi: {best.symbol} {float(best.change_today or 0) * 100:+.1f}% · "
                     f"Peggio: {worst.symbol} {float(worst.change_today or 0) * 100:+.1f}%")
    else:
        lines.append("Nessuna posizione aperta.")
    return "\n".join(lines)


def build_report(state: dict) -> str:
    accs = tb.accounts()
    alerts = []
    sections = [account_section(name, client, state, alerts) for name, client in accs.items()]
    spy = spy_day_change()
    head = f"🌙 Chiusura borsa USA – {datetime.now(tb.NY):%d/%m/%Y}"
    if spy is not None:
        head += f"\nIndice SPY oggi: {spy * 100:+.2f}%"
    return "\n\n".join([head] + sections + alerts)


def main():
    args = sys.argv[1:]
    state = load_state()
    now_ny = datetime.now(tb.NY)
    today = str(now_ny.date())
    if "--scheduled" in args:
        if state.get("last_report") == today:
            print(f"Report serale già inviato oggi ({today}).")
            return
        if not (WINDOW[0] <= now_ny.time() <= WINDOW[1]):
            print(f"Fuori dalla finestra del report ({now_ny:%H:%M} a New York, serve 16:05-23:59).")
            return
        main_client = tb.accounts()["principale"]
        if not main_client.get_calendar(GetCalendarRequest(start=now_ny.date(), end=now_ny.date())):
            print("Oggi la borsa era chiusa: nessun report.")
            return
    try:
        text = build_report(state)
    except Exception as exc:
        text = f"❌ Report serale non riuscito: {exc}"
    if "--print" in args:
        print(text)
        return
    if notify.send(text):
        state["last_report"] = today
        print("Report serale inviato.")
    else:
        print("Invio del report su Telegram non riuscito: riprovo alla prossima esecuzione.")
    save_state(state)


if __name__ == "__main__":
    main()
