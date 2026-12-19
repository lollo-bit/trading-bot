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

### 2026-12-19 – Il bot medie segue AAPL e NVDA (richiesta dell'utente)
- **Prima:** il bot medie mobili 20/50 (`bot.py`) operava solo su AAPL, 1 azione per ordine.
- **Dopo:** stesse regole, separatamente, su AAPL e NVDA (`SYMBOLS = ["AAPL", "NVDA"]`), 1 azione per
  ordine per ciascun titolo. Un errore su un titolo non ferma gli altri. Il bot forza relativa
  esclude entrambi (`EXCLUDE = ["NVDA", "AAPL"]`).
- **Nota:** modifica chiesta dall'utente, non dalla regola del backtest; nessun backtest fatto.

## Candidati in osservazione

Varianti che hanno superato la regola ma richiedono codice nuovo nel bot (vanno confermate
in due controlli settimanali consecutivi prima di essere implementate).

- (nessuno)
