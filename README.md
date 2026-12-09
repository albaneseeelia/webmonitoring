# 👀 Web Monitoring

Tiene d'occhio delle pagine web e manda un messaggio su **Telegram** quando cambiano.
Gratis, senza database e senza password: servono solo GitHub e Telegram.

- Il controllo gira su **GitHub Actions**: pagine ogni 30 minuti, comandi del bot ogni minuto.
- Il testo delle sezioni a scomparsa ("apri/chiudi") è incluso, e un nuovo PDF allegato conta come cambiamento.
- Un **pannello web pubblico** (GitHub Pages) mostra le pagine e lo storico dei cambiamenti.
- Chiunque scriva **/start** al bot riceve le notifiche, anche in un gruppo.

## Installazione (una volta sola)

1. **Bot Telegram** – su Telegram apri `@BotFather`, scrivi `/newbot`, scegli nome e username.
   Copia il *token* che ti dà (tipo `123456:ABC...`).
2. **Repository** – crea su GitHub un repository **pubblico** e caricaci questi file.
3. **Token** – nel repository: *Settings → Secrets and variables → Actions → New repository secret*.
   Nome `TELEGRAM_TOKEN`, valore il token del punto 1.
4. **Pannello** – *Settings → Pages → Source: GitHub Actions*. Poi *Actions → Pubblica pannello → Run workflow*.
   Il pannello sarà su `https://TUO-UTENTE.github.io/NOME-REPO/`.
5. **Attiva** – apri il tuo bot su Telegram e premi *Avvia* (`/start`).

## Uso quotidiano (dal bot Telegram)

| Comando | Cosa fa |
|---|---|
| `/add https://... Nome` | aggiunge una pagina |
| `/list` | elenco numerato |
| `/remove 2` | toglie la pagina n. 2 |
| `/start` / `/stop` | attiva / disattiva le notifiche in quella chat |

I comandi vengono letti al controllo successivo, quindi la risposta arriva entro qualche minuto.

**Condividere:** manda il link del pannello o del bot (`t.me/nome_bot`); chi preme *Avvia* riceve gli avvisi.
Per un gruppo: aggiungi il bot al gruppo e scrivi `/start` nel gruppo.

## Opzioni avanzate (in `sites.yml`)

```yaml
sites:
  - url: https://esempio.it/bandi
    name: Bandi
    selector: "#content"          # controlla solo questa parte della pagina
    ignore: ["visite", "Aggiornato il"]   # righe che cambiano sempre e non interessano
    js: true                       # solo se la pagina si costruisce con JavaScript
```

Troppi falsi allarmi su un sito? Di solito basta un `ignore` o un `selector`.
