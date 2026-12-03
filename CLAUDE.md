# ARGUS — 86NOCConnectorCenter

NOC di 86BIT srl (Scanzorosciate). Monitora le reti dei clienti tramite agent e connector installati presso di loro,
genera alert, incidenti e analisi AI. Produzione: https://argus.86bit.it

Rispondi e scrivi commenti, messaggi di commit e descrizioni delle PR **in italiano**.

## Struttura

| Cartella | Cosa contiene |
|---|---|
| `backend/` | API FastAPI + MongoDB (motor). Entry point `server.py` (`app`), rotte in `routes/`, motori in file `*_engine.py` |
| `backend/tests/` | Test pytest. Molti sono test d'integrazione contro un backend in esecuzione (`REACT_APP_BACKEND_URL`) |
| `frontend/` | React (craco), Tailwind, componenti shadcn in `src/components/ui/`. Pagine in `src/pages/` |
| `noc-agent/` | Agent Go installato sui PC/server dei clienti |
| `noc-connector/` | Connector Windows (script) |
| `mobile-app/` | App mobile (Expo) |
| `scripts/`, `deploy.sh` | Script di deploy del server di produzione |
| `memory/PRD.md`, `memory/CHANGELOG.md` | Storico funzionale e delle modifiche (scritto finora da Emergent): leggerli prima di toccare un'area |

## Comandi

```bash
# Backend (dalla cartella backend/, con venv attivo)
pip install -r requirements.txt
uvicorn server:app --reload --port 8001
ruff check --select E9,F63,F7,F82 .        # errori gravi (nomi non definiti, sintassi)
pytest tests/<file>.py -q                 # i test d'integrazione richiedono il backend avviato

# Frontend (dalla cartella frontend/, Node 20)
yarn install
yarn start                                # sviluppo
CI=false yarn build                       # build di produzione
```

Configurazione in `backend/.env` (mai committato). Variabili principali: `MONGO_URL`, `DB_NAME`, `CORS_ORIGINS`,
`WEBHOOK_SECRET`, chiavi AI (`ANTHROPIC_API_KEY` oppure `OPENAI_API_KEY`, facoltative `LLM_PROVIDER`, `LLM_MODEL`).

## Deploy (importante)

- Ogni push su `main` fa partire `.github/workflows/deploy.yml`, che chiama il webhook di produzione:
  il server esegue `deploy.sh` (git reset su `origin/main`, build frontend, `pip install`, riavvio `noc-backend`).
- **Quindi `main` = produzione.** Non fare mai push diretti su `main`: lavora su un ramo `claude/<descrizione>`
  e apri una PR. Marco la approva e la unisce.
- Se aggiungi una dipendenza Python deve esistere su PyPI pubblico, altrimenti `pip install` fallisce e il backend
  non viene riavviato. Niente pacchetti privati (es. `emergentintegrations`, rimosso).
- Server: Ubuntu, utente `arslan`, cartella `/home/arslan/86NOCConnectorCenter`, venv `backend/venv`,
  servizio systemd `noc-backend`, Node via nvm (v20).

## AI

Tutte le chiamate ai modelli passano da `backend/llm_client.py` (`llm_configured`, `llm_complete`, `llm_model_label`).
Non importare direttamente SDK di provider nelle rotte.

## Regole

- Non leggere né stampare il contenuto di `.env`, chiavi, token o password (anche in `memory/test_credentials.md`).
- Multi-tenant: ogni query su dati cliente deve filtrare per `client_id` (vedi `routes/tenant_scope.py`).
- Le rotte admin usano `require_admin(current_user)`; non esporre endpoint senza autenticazione salvo health check.
- Modifiche piccole e mirate: niente refactoring non richiesti in file grandi come `server.py` o `routes/agent_ws.py`.
- Prima di chiudere un lavoro: `ruff check --select E9,F63,F7,F82` pulito, frontend che compila, e in PR spiega
  cosa cambia per l'utente e come è stato verificato.
- Aggiorna `memory/CHANGELOG.md` con una riga per ogni modifica funzionale.
