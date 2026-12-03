# Sviluppare ARGUS con Claude Code (al posto di Emergent)

Guida per 86BIT. Obiettivo: una sola fonte del codice, **GitHub `santiM86/86NOCConnectorCenter`**.
Si sviluppa con Claude Code su rami separati, si verifica con una Pull Request e, quando la PR viene unita su `main`,
il server di produzione si aggiorna da solo.

```
Claude Code ──► ramo claude/xxx ──► Pull Request ──► controlli automatici (CI)
                                                         │
                                         Marco approva e unisce su main
                                                         │
                                 GitHub Actions (deploy.yml) ──► argus.86bit.it si aggiorna
```

---

## 1. Dove usare Claude Code

Ci sono tre modi, e si possono usare insieme.

| Modo | Quando conviene | Cosa serve |
|---|---|---|
| **Claude Code sul web** (claude.ai/code, anche da telefono) | Modifiche normali: Claude lavora nel cloud su una copia del repo e apre la PR | Account Claude con Claude Code, GitHub collegato con permesso di scrittura sul repo |
| **App desktop Claude** (scheda Code) | Come sopra, ma con i file in locale sul PC | App desktop installata, repo clonato sul PC |
| **Terminale** (`claude`) | Lavoro tecnico, test in locale, build | Installazione qui sotto |

### Installazione da terminale (PC Windows, es. SantiM86)

1. Installa **Git for Windows**: https://git-scm.com/downloads/win (serve a Claude Code per usare Bash).
2. Apri **PowerShell** (non serve come amministratore) e lancia:
   ```powershell
   irm https://claude.ai/install.ps1 | iex
   ```
3. Chiudi e riapri PowerShell, poi controlla:
   ```powershell
   claude --version
   claude doctor
   ```
4. Clona il repository (una volta sola):
   ```powershell
   cd C:\
   mkdir Sviluppo; cd Sviluppo
   git clone https://github.com/santiM86/86NOCConnectorCenter.git
   cd 86NOCConnectorCenter
   ```
5. Avvia Claude Code nella cartella del progetto e fai il login col browser:
   ```powershell
   claude
   ```

Su Linux/macOS il comando di installazione è `curl -fsSL https://claude.ai/install.sh | bash`.
Documentazione ufficiale: https://code.claude.com/docs/en/setup

### Cosa trova già pronto Claude Code nel repo

- **`CLAUDE.md`**: struttura del progetto, comandi, regole di deploy e sicurezza. Claude lo legge a ogni sessione.
- **`.claude/settings.json`**: permessi condivisi. Claude **non può** leggere i file `.env` né
  `memory/test_credentials.md`, né fare push su `main`, force push o collegarsi in SSH. Prima di ogni `git push`
  chiede conferma.
- **`.github/workflows/ci.yml`**: a ogni PR verifica che le dipendenze Python si installino (lo stesso passaggio che
  era rotto in produzione), che non ci siano errori gravi nel backend e che il frontend compili.

---

## 2. Configurazione di GitHub (una volta sola, la fa Marco)

1. **Accesso in scrittura per Claude**: su claude.ai → Impostazioni → Connettori → GitHub, autorizza l'app Claude sul
   repository `santiM86/86NOCConnectorCenter` con permesso di scrittura (serve per creare rami e PR).
2. **Proteggi `main`**: GitHub → repo → Settings → Branches → *Add branch ruleset* su `main`:
   - richiedi una Pull Request prima di unire;
   - richiedi che i controlli **"Backend - dipendenze e controlli"** e **"Frontend - build"** siano verdi;
   - blocca i force push.

   Così nessuno, Claude compreso, può mandare in produzione codice che non compila o che rompe il deploy.
3. **Emergent**: se lo usi ancora per qualche bozza, ricordati che la sua copia del codice può essere diversa da
   GitHub. Prima di ogni "Save to GitHub" fagli allineare il lavoro all'ultima versione di `main`, e falla passare da
   una PR, non direttamente su `main`.

---

## 3. Server di produzione (una volta sola)

### 3.1 Chiave per le funzioni AI

Le analisi AI (incidenti, porte switch, log iLO) ora usano direttamente Claude o OpenAI, senza Emergent.
In `/home/arslan/86NOCConnectorCenter/backend/.env` aggiungi **una** delle due chiavi:

```
ANTHROPIC_API_KEY=...        # consigliata (Claude). Chiave da https://console.anthropic.com
# oppure
OPENAI_API_KEY=...
# facoltative
LLM_PROVIDER=anthropic       # se sono presenti entrambe le chiavi
LLM_MODEL=claude-sonnet-5-5  # modello da usare
```

Senza chiave il NOC funziona lo stesso: solo i pulsanti di analisi AI rispondono "chiave AI non configurata".

### 3.2 Anteprime Emergent

Il backend non accetta più di default chiamate dai domini Emergent (`*.emergentagent.com`), ma solo da
`*.86bit.it` e `localhost`. Se ti serve ancora l'anteprima Emergent collegata al backend, aggiungi al `.env`:

```
CORS_ORIGIN_REGEX=https://([a-z0-9-]+\.)*(86bit\.it|emergentagent\.com)
EXTRA_ALLOWED_ORIGIN_REGEX=.*\.emergentagent\.com|.*\.emergentcf\.cloud
```

### 3.3 Ambiente di prova (consigliato)

Per provare le modifiche prima della produzione, una seconda copia sullo stesso server:

| | Produzione | Prova |
|---|---|---|
| Cartella | `/home/arslan/86NOCConnectorCenter` | `/home/arslan/86NOC-staging` |
| Ramo | `main` | il ramo della PR da provare |
| Servizio | `noc-backend` (porta 8001) | `noc-backend-staging` (porta 8101) |
| Database | `DB_NAME` di produzione | un database separato, es. `argus_staging` |
| Indirizzo | argus.86bit.it | staging.argus.86bit.it |

Passi indicativi (da far eseguire a chi gestisce il server, es. Arslan):

```bash
git clone https://github.com/santiM86/86NOCConnectorCenter.git /home/arslan/86NOC-staging
cd /home/arslan/86NOC-staging/backend
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp ../../86NOCConnectorCenter/backend/.env .env
#   in questo .env cambia: DB_NAME=argus_staging  e niente token Telegram reali
# servizio systemd: copia /etc/systemd/system/noc-backend.service in noc-backend-staging.service
#   cambiando WorkingDirectory e porta (8101)
# nginx: nuovo server block staging.argus.86bit.it -> 127.0.0.1:8101 e build del frontend di staging
```

Attenzione: l'ambiente di prova **non deve** avere un connector/agent cliente che gli parla, altrimenti
genera alert doppi. Usarlo per interfaccia e logica, non per il monitoraggio reale.

---

## 4. Come si lavora ogni giorno

1. Apri Claude Code (web, desktop o terminale) sul repo e descrivi cosa vuoi, come facevi con Emergent.
   Esempio: *"Nella pagina Riparazione IP aggiungi un filtro per cliente. Lavora su un ramo nuovo e apri una PR."*
2. Claude crea il ramo `claude/...`, fa le modifiche, lancia i controlli e apre la **Pull Request**.
3. Su GitHub guardi la PR: descrizione in italiano, file cambiati, controlli verdi o rossi.
4. Se va bene clicchi **Merge**. Il deploy parte da solo: entro qualche minuto argus.86bit.it è aggiornato.
5. Se qualcosa non va dopo il merge: su GitHub, nella PR, pulsante **Revert**. Si apre una PR che annulla la modifica;
   uniscila e il server torna alla versione precedente.

### Cose da chiedere sempre a Claude

- "Lavora su un ramo e apri una PR" (non su `main`).
- "Dimmi cosa cambia per l'utente e come l'hai verificato."
- Per modifiche al monitoraggio (alert, agent, ping): "Dimmi se può generare alert nuovi o in più in produzione".

---

## 5. Cosa è stato tolto di Emergent (PR iniziale)

| Prima | Dopo |
|---|---|
| `emergentintegrations==0.2.0` in `requirements.txt` (pacchetto privato, bloccava il deploy dall'11/09/2026) | Rimosso. AI tramite `backend/llm_client.py` (SDK ufficiali `anthropic` / `openai`) |
| `EMERGENT_LLM_KEY` | `ANTHROPIC_API_KEY` o `OPENAI_API_KEY` |
| Script `assets.emergent.sh/scripts/emergent-main.js` caricato in produzione | Rimosso da `frontend/public/index.html` |
| Plugin `@emergentbase/visual-edits` | Rimosso da `frontend/package.json` (era attivo solo in sviluppo) |
| Backend che accetta chiamate da qualsiasi `*.emergentagent.com` | Solo `*.86bit.it` e `localhost`, configurabile da `.env` |

Restano riferimenti a Emergent solo in test d'integrazione vecchi e in commenti: non hanno effetto sulla produzione.
