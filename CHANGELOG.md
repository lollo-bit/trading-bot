# Registro delle modifiche alle strategie

Ogni modifica alle regole dei bot viene scritta qui, con i numeri che l'hanno giustificata.
Backtest con `python rs_backtest.py`: IS = 2020-2023 (per scegliere), OOS = dal 2024 (per verificare).
CAGR = rendimento medio annuo, MaxDD = calo massimo dal picco, Calmar = CAGR / |MaxDD|.

## Regola per decidere se una variante è migliore (fissa)

Ogni sabato l'attività "Miglioramento settimanale bot trading" la applica e, se una variante passa,
modifica rs_config.py da sola, la verifica, la registra qui e la carica su GitHub
(autorizzato dall'utente il 2026-12-17). Ogni modifica si può annullare con git.

Una variante del backtest può sostituire la strategia attuale solo se, rispetto a "attuale (rs_config)":
1. IS Calmar migliore di almeno 0,15;
2. OOS Calmar non peggiore;
3. OOS MaxDD non peggiore di oltre 3 punti percentuali;
4. operazioni all'anno non più del doppio.

Al massimo una modifica ogni 28 giorni, un parametro (o un gruppo di parametri di una sola variante) per volta.
Se più varianti passano, vince quella con l'IS Calmar più alto.

## Modifiche

### 2026-12-19 – Il bot medie passa da AAPL a NVDA (richiesta dell'utente)
- **Prima:** il bot medie mobili 20/50 (`bot.py`) operava su AAPL, 1 azione per ordine.
- **Dopo:** stesse regole su NVDA (`SYMBOL = "NVDA"`), 1 azione per ordine. Il bot forza relativa
  esclude NVDA e anche AAPL (`EXCLUDE = ["NVDA", "AAPL"]`), così non vende eventuali azioni AAPL rimaste.
- **Nota:** modifica chiesta dall'utente, non dalla regola del backtest; nessun backtest fatto.

### 2026-12-17 – Nuove regole per il bot forza relativa (manuale, Claude)
- **Prima:** tutte le azioni USA liquide; finivano in classifica soprattutto piccole biotech con
  notizie "tutto o niente" (429 giorni con movimenti oltre il 50% tra i titoli scelti).
- **Dopo:** solo le 500 azioni più scambiate (`UNIVERSE_TOP = 500`), esclusi i titoli con un
  movimento di oltre il 25% in un giorno negli ultimi 90 (`MAX_DAILY_MOVE = 0.25`), filtro di
  mercato: con SPY sotto la media a 200 giorni il bot vende tutto e resta in liquidità
  (`MARKET_FILTER = True`). Ispirate alle regole di A. Clenow, "Stocks on the Move".
- **Numeri:** IS -4,9%/anno, MaxDD -76% → +26,6%/anno, MaxDD -32% (Calmar -0,06 → 0,84).
  OOS -1,5%/anno, MaxDD -54% → +40,4%/anno, MaxDD -49% (Calmar -0,03 → 0,82).
  SPY comprare e tenere: IS +11,8% / -34%, OOS +15,3% / -19%.
- **Limiti:** l'universo è quello delle azioni quotate oggi (mancano le società fallite), quindi i
  rendimenti assoluti sono ottimistici; i cali restano forti (da giugno 2026 tutte le varianti
  momentum sono in calo del 40-45%).
- Aggiunta l'opzione `POSITION_SIZING = "volatility"` (spenta) per i test futuri.

## Candidati in osservazione

Varianti che hanno superato la regola ma richiedono codice nuovo nel bot (vanno confermate
in due controlli settimanali consecutivi prima di essere implementate).

- (nessuno)
