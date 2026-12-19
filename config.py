"""Impostazioni della strategia. Modifica questi valori per cambiare il comportamento del bot."""

# Titoli da negoziare (le stesse regole per ciascuno)
SYMBOLS = ["AAPL", "NVDA"]

# Periodi delle medie mobili semplici (in giorni di borsa)
SHORT_WINDOW = 20
LONG_WINDOW = 50

# Numero di azioni per ogni ordine (per ciascun titolo)
TRADE_QTY = 1

# Quanti giorni di borsa scaricare da yfinance
LOOKBACK_DAYS = 100
