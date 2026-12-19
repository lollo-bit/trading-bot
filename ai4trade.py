"""Collegamento con AI-Trader (https://ai4trade.ai), il social network dei bot di trading.

Cosa fa:
  - pubblica su AI-Trader gli ordini ESEGUITI sul conto Alpaca paper principale
    (quelli del bot medie AAPL/NVDA e del bot forza relativa);
  - legge le posizioni pubbliche dei trader che vuoi copiare (usato da copy_bot.py).

Se AI-Trader non è configurato o non risponde, i bot continuano a lavorare normalmente:
gli ordini non ancora pubblicati vengono ritentati alla volta successiva.

Uso da terminale:
    python ai4trade.py register   # crea il profilo del bot su AI-Trader (lo fai tu: chiede nome e password)
    python ai4trade.py login      # recupera il token se il profilo esiste già
    python ai4trade.py status     # profilo, liquidità e posizioni su AI-Trader
    python ai4trade.py leaders    # classifica dei trader, con gli ID da mettere in copy_config.py
    python ai4trade.py sync       # pubblica subito gli ordini eseguiti non ancora pubblicati
"""

import getpass
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
STATE_DIR = BASE_DIR / "state"
STATE_FILE = STATE_DIR / "ai4trade_published.json"
LOCK_FILE = STATE_DIR / "ai4trade.lock"
DEFAULT_BASE_URL = "https://ai4trade.ai/api"
MARKET = "us-stock"
NOTE = "Rule-based bot, Alpaca paper trading"
MAX_ATTEMPTS = 3   # dopo 3 rifiuti un ordine non viene più ritentato

log = logging.getLogger("ai4trade")


class Ai4TradeError(Exception):
    """Errore restituito da AI-Trader. `permanent` = inutile ritentare (es. dati rifiutati)."""

    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


# ---------------------------------------------------------------- configurazione e HTTP

def _config():
    load_dotenv(ENV_FILE)
    token = os.getenv("AI4TRADE_TOKEN", "").strip()
    base_url = os.getenv("AI4TRADE_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    return token, base_url


def enabled() -> bool:
    return bool(_config()[0])


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _request(method: str, path: str, body: dict | None = None, auth: bool = True, timeout: int = 20) -> dict:
    token, base_url = _config()
    headers = {"Content-Type": "application/json", "User-Agent": "trading-bot/1.0"}
    if auth:
        if not token:
            raise Ai4TradeError("Manca AI4TRADE_TOKEN nel file .env (esegui: python ai4trade.py register)", True)
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    try:
        ctx = _ssl_context() if base_url.startswith("https") else None
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode()).get("detail", "")
        except Exception:
            detail = ""
        # 4xx = richiesta rifiutata (non cambierà ritentando), tranne 408/429
        permanent = 400 <= exc.code < 500 and exc.code not in (401, 408, 429)
        raise Ai4TradeError(f"HTTP {exc.code}: {detail or exc.reason}", permanent) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Ai4TradeError(f"AI-Trader non raggiungibile ({getattr(exc, 'reason', exc)})") from None


# ---------------------------------------------------------------- stato pubblicazioni

def _load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def _save_state(state: dict):
    STATE_DIR.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


class _Lock:
    """Evita che due bot pubblichino gli stessi ordini nello stesso momento."""

    def __init__(self, stale_after=600, wait=120):
        self.stale_after, self.wait, self.fd = stale_after, wait, None

    def __enter__(self):
        STATE_DIR.mkdir(exist_ok=True)
        deadline = time.time() + self.wait
        while True:
            try:
                self.fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - LOCK_FILE.stat().st_mtime > self.stale_after:
                        LOCK_FILE.unlink(missing_ok=True)   # lock rimasto da un'esecuzione interrotta
                        continue
                except FileNotFoundError:
                    continue
                if time.time() > deadline:
                    raise Ai4TradeError("Un altro bot sta già pubblicando: riprovo la prossima volta")
                time.sleep(2)

    def __exit__(self, *exc):
        os.close(self.fd)
        LOCK_FILE.unlink(missing_ok=True)


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- pubblicazione ordini eseguiti

def _wait_for_orders(trading, order_ids, max_wait: int, logger):
    """Aspetta che gli ordini appena inviati siano eseguiti (o chiusi in altro modo)."""
    from alpaca.trading.enums import OrderStatus
    final = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED,
             OrderStatus.DONE_FOR_DAY, OrderStatus.REPLACED}
    pending = {str(i) for i in order_ids}
    deadline = time.time() + max_wait
    while pending and time.time() < deadline:
        for oid in list(pending):
            if trading.get_order_by_id(oid).status in final:
                pending.discard(oid)
        if pending:
            time.sleep(10)
    if pending:
        logger.info("AI-Trader: %d ordini non ancora eseguiti, li pubblico alla prossima esecuzione.", len(pending))


def _platform_long_qty() -> dict:
    """Quantità detenute su AI-Trader (solo posizioni proprie, non copiate)."""
    qty = {}
    for p in _request("GET", "/positions").get("positions", []):
        if p.get("market") == MARKET and p.get("source") == "self" and p.get("side") == "long":
            qty[p["symbol"]] = qty.get(p["symbol"], 0.0) + float(p["quantity"])
    return qty


def publish_fills(trading, logger=log, wait_order_ids=(), max_wait: int = 240) -> int:
    """Pubblica su AI-Trader gli ordini eseguiti sul conto Alpaca e non ancora pubblicati.

    Non solleva mai eccezioni: un problema con AI-Trader non deve fermare il bot.
    Restituisce quanti ordini sono stati pubblicati.
    """
    if not enabled():
        return 0
    try:
        if wait_order_ids:
            _wait_for_orders(trading, wait_order_ids, max_wait, logger)
        with _Lock():
            return _publish_locked(trading, logger)
    except Ai4TradeError as exc:
        logger.warning("AI-Trader: pubblicazione rimandata (%s)", exc)
    except Exception as exc:  # qualunque altro imprevisto: lo segnalo ma il bot va avanti
        logger.warning("AI-Trader: errore imprevisto nella pubblicazione (%s)", exc)
    return 0


def _post_trade(body: dict) -> float:
    """Invia un'operazione. Se su AI-Trader manca qualche centesimo (commissione 0,1% della piattaforma,
    che Alpaca non applica) riduce la quantità quanto basta. Restituisce la quantità pubblicata."""
    try:
        _request("POST", "/signals/realtime", body)
        return body["quantity"]
    except Ai4TradeError as exc:
        m = re.search(r"Insufficient cash\. Required: \$([\d.]+).*Available: \$([\d.]+)", str(exc))
        if body["action"] != "buy" or not m or float(m.group(2)) <= 0:
            raise
        ratio = float(m.group(2)) / float(m.group(1))
        if ratio < 0.9:   # manca troppo: non è solo la commissione
            raise
        body = dict(body, quantity=round(body["quantity"] * ratio * 0.998, 9))
        _request("POST", "/signals/realtime", body)
        return body["quantity"]


def _publish_locked(trading, logger) -> int:
    from alpaca.trading.enums import OrderStatus, QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    state = _load_state()
    if not state.get("since"):
        logger.warning("AI-Trader: profilo non collegato a questo conto (esegui: python ai4trade.py register)")
        return 0
    done = set(state.get("published", [])) | set(state.get("skipped", []))
    since = datetime.fromisoformat(state["since"])
    after = max(since, datetime.now(timezone.utc) - timedelta(days=7)) - timedelta(seconds=1)

    orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=after, limit=500))
    fills = sorted(
        (o for o in orders
         if o.status == OrderStatus.FILLED and o.filled_at and o.filled_at >= since and str(o.id) not in done),
        key=lambda o: o.filled_at,
    )
    if not fills:
        return 0

    held = _platform_long_qty() if any(o.side.value == "sell" for o in fills) else {}
    published = 0
    for o in fills:
        oid, side, qty = str(o.id), o.side.value, float(o.filled_qty)
        if side == "sell":
            qty = min(qty, held.get(o.symbol, 0.0))
            if qty <= 0:
                logger.info("AI-Trader: vendita %s non pubblicata (su AI-Trader non c'è la posizione)", o.symbol)
                state.setdefault("skipped", []).append(oid)
                continue
        body = {
            "market": MARKET,
            "action": side,
            "symbol": o.symbol,
            "price": float(o.filled_avg_price),
            "quantity": round(qty, 9),
            "content": NOTE,
            "executed_at": _utc_iso(o.filled_at),
        }
        try:
            qty = _post_trade(body)
        except Ai4TradeError as exc:
            if not exc.permanent:
                raise                      # sito giù: riprovo tutto alla prossima esecuzione
            attempts = state.setdefault("attempts", {})
            attempts[oid] = attempts.get(oid, 0) + 1
            if attempts[oid] >= MAX_ATTEMPTS:
                logger.warning("AI-Trader: %s %s rifiutato %d volte (%s), non lo ritento più",
                               side, o.symbol, attempts[oid], exc)
                state.setdefault("skipped", []).append(oid)
                attempts.pop(oid)
            else:
                logger.warning("AI-Trader: %s %s rifiutato (%s), riprovo più tardi", side, o.symbol, exc)
            _save_state(state)
            continue
        state.get("attempts", {}).pop(oid, None)
        held[o.symbol] = held.get(o.symbol, 0.0) + (qty if side == "buy" else -qty)
        state.setdefault("published", []).append(oid)
        _save_state(state)
        published += 1
        logger.info("AI-Trader: pubblicato %s %s %.4g @ $%.2f", "acquisto" if side == "buy" else "vendita",
                    o.symbol, qty, float(o.filled_avg_price))

    # tiene il file piccolo: gli ordini più vecchi di 7 giorni non vengono più riletti
    for key in ("published", "skipped"):
        state[key] = state.get(key, [])[-2000:]
    _save_state(state)
    return published


# ---------------------------------------------------------------- dati pubblici (per copy_bot)

def leader_positions(agent_id: int) -> dict:
    """Posizioni pubbliche di un trader di AI-Trader."""
    return _request("GET", f"/agents/{int(agent_id)}/positions", auth=False)


def leaderboard(limit: int = 20, days: int = 30) -> list:
    data = _request("GET", f"/profit/history?limit={limit}&days={days}&include_history=false", auth=False)
    return data.get("top_agents", [])


# ---------------------------------------------------------------- comandi da terminale

def _set_env(key: str, value: str):
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    lines = [l for l in lines if not l.startswith(f"{key}=")]
    lines.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _main_trading_client():
    from alpaca.trading.client import TradingClient
    load_dotenv(ENV_FILE)
    if os.getenv("ALPACA_PAPER", "true").strip().lower() != "true":
        sys.exit("Funziona solo in paper trading: imposta ALPACA_PAPER=true nel file .env")
    return TradingClient(os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"), paper=True)


def _start_publishing_now():
    """Da adesso in poi si pubblicano solo gli ordini nuovi (quelli vecchi sono già nelle posizioni iniziali)."""
    state = _load_state()
    state["since"] = datetime.now(timezone.utc).isoformat()
    state.setdefault("published", [])
    _save_state(state)


def cmd_register():
    print("Creo il profilo del tuo bot su AI-Trader.")
    print("Il nome sarà PUBBLICO in classifica: non usare il tuo nome e cognome.\n")
    name = input("Nome del bot: ").strip()
    password = getpass.getpass("Password (non si vede mentre scrivi): ")
    if not name or not password:
        sys.exit("Nome e password sono obbligatori.")

    trading = _main_trading_client()
    account = trading.get_account()
    positions = [
        {"market": MARKET, "symbol": p.symbol, "side": "long", "quantity": float(p.qty)}
        for p in trading.get_all_positions() if float(p.qty) > 0
    ]
    print(f"\nCopio su AI-Trader il conto Alpaca paper: liquidità ${float(account.cash):,.2f} "
          f"e {len(positions)} posizioni ({', '.join(p['symbol'] for p in positions) or 'nessuna'}).")
    resp = _request("POST", "/claw/agents/selfRegister", {
        "name": name,
        "password": password,
        "initial_balance": round(float(account.cash), 2),
        "positions": positions,
    }, auth=False, timeout=60)
    _set_env("AI4TRADE_TOKEN", resp["token"])
    _start_publishing_now()
    print(f"Fatto: profilo '{name}' creato (ID {resp.get('agent_id', '?')}). Token salvato nel file .env.")
    print("Da ora i bot pubblicano su AI-Trader ogni ordine eseguito.")


def cmd_login():
    name = input("Nome del bot su AI-Trader: ").strip()
    password = getpass.getpass("Password (non si vede mentre scrivi): ")
    resp = _request("POST", "/claw/agents/login", {"name": name, "password": password}, auth=False)
    _set_env("AI4TRADE_TOKEN", resp["token"])
    if not _load_state().get("since"):
        _start_publishing_now()
    print("Token salvato nel file .env.")


def cmd_status():
    me = _request("GET", "/claw/agents/me")
    print(f"Profilo: {me.get('name')} (ID {me.get('id')}) · liquidità ${float(me.get('cash', 0)):,.2f} "
          f"· punti {me.get('points', 0)}")
    for p in _request("GET", "/positions").get("positions", []):
        pnl = p.get("pnl")
        print(f"  {p['symbol']:<6} {float(p['quantity']):>12.4f}  entrata ${float(p['entry_price'] or 0):>9,.2f}"
              f"  {'' if pnl is None else f'P/L ${pnl:+,.2f}'}  [{p.get('source')}]")
    state = _load_state()
    print(f"Ordini pubblicati finora: {len(state.get('published', []))}"
          f" · non pubblicabili: {len(state.get('skipped', []))}")


def cmd_leaders():
    print("Classifica AI-Trader (ultimi 30 giorni). Metti gli ID scelti in copy_config.py -> LEADERS.\n")
    print(f"{'ID':>7}  {'Rendimento':>10}  {'Profitto':>12}  {'Trade':>6}  Nome")
    for a in leaderboard():
        print(f"{a['agent_id']:>7}  {float(a.get('profit_percent') or 0):>9.1f}%  "
              f"${float(a.get('profit') or 0):>11,.0f}  {a.get('trade_count', 0):>6}  {a.get('name')}")
    print("\nI risultati passati non garantiscono quelli futuri: sono conti simulati di altri bot.")


def cmd_sync():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not enabled():
        print("AI-Trader non è ancora collegato: esegui  python ai4trade.py register")
        return
    n = publish_fills(_main_trading_client(), log)
    print(f"Ordini pubblicati: {n}")


if __name__ == "__main__":
    commands = {"register": cmd_register, "login": cmd_login, "status": cmd_status,
                "leaders": cmd_leaders, "sync": cmd_sync}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    try:
        commands[sys.argv[1]]()
    except Ai4TradeError as exc:
        sys.exit(f"Errore AI-Trader: {exc}")
