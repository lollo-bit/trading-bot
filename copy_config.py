"""Impostazioni del bot che copia i trader di AI-Trader (copy_bot.py)."""

# ID dei trader da copiare. Li trovi con:  python ai4trade.py leaders
# Esempio: LEADERS = [123, 456]
LEADERS = []

MAX_POSITIONS = 10      # al massimo 10 azioni in portafoglio
POSITION_PCT = 0.09     # 9% del conto di copia per ogni azione
MIN_LEADER_WEIGHT = 0.02  # ignora le posizioni che pesano meno del 2% nel portafoglio del trader
