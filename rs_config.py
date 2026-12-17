"""Impostazioni del bot a forza relativa (rs_bot.py). Modifica qui le regole."""

# Quante azioni tenere in portafoglio al massimo
MAX_POSITIONS = 10

# Quota del valore del conto da investire in ogni azione (0.09 = 9%)
POSITION_PCT = 0.09

# Un'azione già in portafoglio viene venduta se esce dalle prime EXIT_RANK
# della classifica (o se non rispetta più i filtri). Il margine tra 10 e 30
# evita di comprare e vendere ogni giorno per piccoli cambi di posizione.
EXIT_RANK = 30

# Filtri di qualità
MIN_PRICE = 10.0                 # prezzo minimo in dollari
MIN_DOLLAR_VOLUME = 20_000_000   # scambi medi giornalieri (ultimi 20 giorni) in dollari
MAX_FROM_HIGH = 0.25             # al massimo 25% sotto il massimo delle ultime 52 settimane

# Peso dei rendimenti nel punteggio di forza relativa (giorni di borsa: peso)
RS_WEIGHTS = {63: 0.4, 126: 0.2, 189: 0.2, 252: 0.2}   # 3, 6, 9 e 12 mesi

# Titoli che il bot non tocca mai (AAPL è gestita dal bot delle medie, bot.py)
EXCLUDE = ["AAPL"]

# Borse considerate (NYSE Arca, BATS e OTC sono escluse: quasi solo ETF e titoli poco liquidi)
EXCHANGES = ["NYSE", "NASDAQ", "AMEX", "TXSE"]
