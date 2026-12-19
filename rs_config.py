"""Impostazioni del bot a forza relativa (rs_bot.py). Modifica qui le regole."""

# Quante azioni tenere in portafoglio al massimo
MAX_POSITIONS = 10

# Quota del valore del conto da investire in ogni azione (0.09 = 9%)
POSITION_PCT = 0.09

# Come dividere i soldi tra le azioni:
#   "equal"      = POSITION_PCT del conto per ognuna
#   "volatility" = più soldi alle azioni tranquille, meno a quelle che oscillano tanto:
#                  quota = VOL_TARGET / oscillazione media giornaliera (20 giorni), al massimo MAX_POSITION_PCT
POSITION_SIZING = "equal"
VOL_TARGET = 0.003
MAX_POSITION_PCT = 0.15

# Un'azione già in portafoglio viene venduta se esce dalle prime EXIT_RANK
# della classifica (o se non rispetta più i filtri). Il margine tra 10 e 30
# evita di comprare e vendere ogni giorno per piccoli cambi di posizione.
EXIT_RANK = 30

# Filtri di qualità
MIN_PRICE = 10.0                 # prezzo minimo in dollari
MIN_DOLLAR_VOLUME = 20_000_000   # scambi medi giornalieri (ultimi 20 giorni) in dollari
MAX_FROM_HIGH = 0.25             # al massimo 25% sotto il massimo delle ultime 52 settimane

# Solo le N azioni più scambiate in dollari (media ultimi 60 giorni): in pratica le grandi aziende.
# Senza questo filtro il bot sceglieva soprattutto piccole biotech "tutto o niente" (backtest 2020-2023:
# -4,9% l'anno con un calo massimo del 76%; con il filtro: +26,6% l'anno, calo massimo 32%).
UNIVERSE_TOP = 500

# Esclude i titoli che negli ultimi 90 giorni si sono mossi più del 25% in un solo giorno
# (notizie improvvise, scalate, risultati di sperimentazioni cliniche...).
MAX_DAILY_MOVE = 0.25
GAP_LOOKBACK = 90

# Filtro di mercato: se SPY chiude sotto la sua media a 200 giorni il bot vende tutto e resta
# in liquidità finché il mercato non torna sopra la media.
MARKET_FILTER = True
MARKET_SYMBOL = "SPY"
MARKET_SMA = 200

# Peso dei rendimenti nel punteggio di forza relativa (giorni di borsa: peso)
RS_WEIGHTS = {63: 0.4, 126: 0.2, 189: 0.2, 252: 0.2}   # 3, 6, 9 e 12 mesi

# Titoli che il bot non tocca mai: NVDA è gestita dal bot delle medie (bot.py);
# AAPL era del bot delle medie fino al 2026-12-19 e le eventuali azioni rimaste non vanno vendute da qui
EXCLUDE = ["NVDA", "AAPL"]

# Borse considerate (NYSE Arca, BATS e OTC sono escluse: quasi solo ETF e titoli poco liquidi)
EXCHANGES = ["NYSE", "NASDAQ", "AMEX", "TXSE"]
