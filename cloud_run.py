"""Avvio dei bot da GitHub Actions (vedi .github/workflows/bots.yml).

    python cloud_run.py mattina   # bot medie AAPL e NVDA + bot forza relativa, una sola volta al giorno, a borsa aperta
    python cloud_run.py sera      # report serale + pubblicazione su AI-Trader degli ordini rimasti indietro
    python cloud_run.py prova     # i due bot in modalità prova (nessun ordine): serve a controllare che tutto vada
    python cloud_run.py frequente # ogni 20 minuti: risponde ai comandi Telegram, fa girare il bot copia
                                  # e, se la sera è stata saltata da GitHub, manda lui il report serale

GitHub avvia il workflow più volte (orari in UTC, ora legale e solare, più una riserva se GitHub salta
un'esecuzione): questo script decide se c'è davvero qualcosa da fare.
L'interruttore è il file cloud.json: finché "enabled" è false, mattina e sera non fanno nulla
(i bot girano ancora sul PC) e così non girano mai due volte.
"""

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
SWITCH = BASE_DIR / "cloud.json"
STATE = BASE_DIR / "state" / "cloud_runs.json"
NY = ZoneInfo("America/New_York")


def say(msg: str):
    print(msg, flush=True)


def run(*args: str) -> int:
    say(f"$ python {' '.join(args)}")
    return subprocess.call([sys.executable, *args], cwd=BASE_DIR)


def load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save_state(state: dict):
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1) + "\n", encoding="utf-8")


def market_open() -> bool:
    from alpaca.trading.client import TradingClient
    client = TradingClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"], paper=True)
    return client.get_clock().is_open


def main():
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")   # su GitHub il file .env viene ricreato dai Secrets a ogni avvio
    task = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
    if not os.getenv("ALPACA_API_KEY") or not os.getenv("ALPACA_SECRET_KEY"):
        say("Le chiavi Alpaca non sono ancora nei Secrets del repository GitHub: non faccio nulla.")
        return 0
    if os.getenv("ALPACA_PAPER", "true").lower() != "true":
        say("Solo paper trading: ALPACA_PAPER deve essere true.")
        return 1

    if task == "prova":
        rc = run("bot.py", "--dry-run")
        return run("rs_bot.py", "--dry-run") or rc

    enabled = json.loads(SWITCH.read_text(encoding="utf-8")).get("enabled", False) if SWITCH.exists() else False
    if not enabled:
        say("Interruttore spento (cloud.json): i bot girano ancora sul PC. Non faccio nulla.")
        return 0

    today = str(datetime.now(NY).date())
    state = load_state()

    if task == "mattina":
        if state.get("mattina") == today:
            say(f"I bot della mattina hanno già girato oggi ({today}).")
            return 0
        if not market_open():
            say("Borsa USA chiusa in questo momento (presto, festivo o già chiusa): riprovo alla prossima esecuzione.")
            return 0
        state["mattina"] = today   # segnato PRIMA di partire: meglio saltare un giorno che girare due volte
        save_state(state)
        rc = run("bot.py", "--cloud")
        return run("rs_bot.py", "--cloud") or rc

    if task == "frequente":
        rc = run("telegram_bot.py", "--once")
        rc = run("copy_bot.py", "--scheduled") or rc
        # riserva per il report serale: daily_report.py decide da solo (finestra oraria, una volta al giorno)
        return run("daily_report.py", "--scheduled") or rc

    if task == "sera":
        rc = run("daily_report.py", "--scheduled")
        return run("ai4trade.py", "sync") or rc

    say(f"Compito sconosciuto: {task!r} (usa mattina, sera, frequente o prova)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
