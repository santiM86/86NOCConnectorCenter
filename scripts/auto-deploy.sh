#!/usr/bin/env bash
# ==============================================================================
# auto-deploy.sh <deploy_id> — deploy del Center su argus.86bit.it
# ==============================================================================
# Lanciato da routes/github_deploy.py tramite l'unit systemd noc-deploy@<id>.service
# (cgroup separato: sopravvive al restart di noc-backend).
#
# Stato step-by-step in $STATE_DIR/<id>.json, log completo in $STATE_DIR/<id>.log.
# A fine corsa notifica il backend (POST /api/deploy/github/report): in caso di
# errore il backend apre un alert HIGH al NOC (Telegram).
#
# Ordine: git → dipendenze backend → build frontend → restart → healthcheck.
# Se pip fallisce ci si ferma PRIMA di toccare frontend e servizi (niente stato misto).
#
# Exit codes:
#   0 ok · 1 git · 2 pip/dipendenze backend · 3 frontend · 4 restart · 5 healthcheck
# ==============================================================================
set -uo pipefail

DEPLOY_ID="${1:-$(python3 -c 'import uuid;print(uuid.uuid4().hex)')}"
REPO_DIR="${NOC_REPO_DIR:-/home/arslan/86NOCConnectorCenter}"
BRANCH="${NOC_DEPLOY_BRANCH:-main}"
STATE_DIR="${NOC_DEPLOY_STATE_DIR:-$REPO_DIR/.deploy}"
PIP="${NOC_BACKEND_PIP:-$REPO_DIR/backend/venv/bin/pip}"
PY="$(dirname "$PIP")/python"
HEALTH_URL="${NOC_HEALTH_URL:-http://127.0.0.1:8001/api/health}"
REPORT_URL="${NOC_REPORT_URL:-http://127.0.0.1:8001/api/deploy/github/report}"
STATUS="$STATE_DIR/$DEPLOY_ID.json"
LOG="$STATE_DIR/$DEPLOY_ID.log"

mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
exec > >(tee -a "$LOG") 2>&1
ts() { date -u +'%Y-%m-%dT%H:%M:%SZ'; }
[ -s "$HOME/.nvm/nvm.sh" ] && . "$HOME/.nvm/nvm.sh" >/dev/null 2>&1

# set_status chiave=valore ... (aggiorna il JSON di stato in modo atomico)
set_status() {
    python3 - "$STATUS" "$@" <<'PYEOF'
import json, os, sys, datetime
path, pairs = sys.argv[1], sys.argv[2:]
try:
    st = json.load(open(path))
except Exception:
    st = {"deploy_id": os.path.basename(path)[:-5]}
for p in pairs:
    k, v = p.split("=", 1)
    st[k] = None if v == "null" else (int(v) if v.lstrip("-").isdigit() and k == "exit_code" else (v == "true") if v in ("true", "false") else v)
st["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(st, f)
os.replace(tmp, path)
PYEOF
}

report() {
    local token
    token=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('report_token',''))" "$STATUS" 2>/dev/null)
    curl -fsS -m 15 -X POST "$REPORT_URL" -H 'Content-Type: application/json' \
        -d "{\"deploy_id\":\"$DEPLOY_ID\",\"token\":\"$token\"}" >/dev/null 2>&1 \
        || echo "[$(ts)] [WARN] report al backend non riuscito: verra' inviato al prossimo avvio del backend"
}

fail() {  # fail <exit_code> <step> <messaggio>
    echo "[$(ts)] [ERR] step=$2 exit=$1: $3"
    set_status status=failed exit_code="$1" step="$2" error="$3" finished_at="$(ts)"
    report
    exit "$1"
}

echo "[$(ts)] === auto-deploy START id=$DEPLOY_ID repo=$REPO_DIR branch=$BRANCH ==="
set_status status=running step=git
cd "$REPO_DIR" || fail 1 git "repo non trovato: $REPO_DIR"

# 1) Git ----------------------------------------------------------------------
echo "[$(ts)] [1/5] git fetch + reset --hard origin/$BRANCH"
GIT_TERMINAL_PROMPT=0 git fetch --prune origin "$BRANCH" || fail 1 git "git fetch fallito"
git reset --hard "origin/$BRANCH" || fail 1 git "git reset fallito"
NEW_SHA=$(git rev-parse HEAD)
LAST_OK=$(cat "$STATE_DIR/last_success_sha" 2>/dev/null || echo "")
set_status deployed_sha="$NEW_SHA"
echo "[$(ts)]   ultimo deploy riuscito=${LAST_OK:-nessuno} → ora=$NEW_SHA"

# 2) Dipendenze backend: confronto con l'hash dell'ultimo install RIUSCITO ------
set_status step=pip
REQ_HASH=$(sha256sum backend/requirements.txt | cut -d' ' -f1)
if [ "$REQ_HASH" != "$(cat "$STATE_DIR/requirements.sha256" 2>/dev/null)" ]; then
    echo "[$(ts)] [2/5] requirements.txt diverso dall'ultimo install riuscito → pip install"
    [ -x "$PIP" ] || fail 2 pip "pip del venv non trovato: $PIP"
    if ! "$PIP" install -r backend/requirements.txt 2>&1 | tail -n 40; then
        fail 2 pip "pip install fallito (vedi log): il backend resta sul codice precedente, frontend e servizi NON toccati"
    fi
    "$PY" -c "import fastapi, motor" || fail 2 pip "import di verifica fallito dopo pip install"
    echo "$REQ_HASH" > "$STATE_DIR/requirements.sha256"
else
    echo "[$(ts)] [2/5] requirements invariati, skip pip"
fi

# 3) Frontend: build in cartella temporanea, poi swap atomico ------------------
set_status step=frontend
if [ -z "$LAST_OK" ] || [ ! -d frontend/build ] || git diff --name-only "$LAST_OK" "$NEW_SHA" 2>/dev/null | grep -qE "^frontend/"; then
    echo "[$(ts)] [3/5] frontend cambiato → yarn install + build"
    (cd frontend && yarn install --frozen-lockfile --silent) || fail 3 frontend "yarn install fallito"
    rm -rf frontend/build.new
    (cd frontend && CI=false BUILD_PATH=build.new yarn build) || fail 3 frontend "yarn build fallito: resta la build precedente"
    rm -rf frontend/build.prev
    [ -d frontend/build ] && mv frontend/build frontend/build.prev
    mv frontend/build.new frontend/build || fail 3 frontend "swap della build fallito"
else
    echo "[$(ts)] [3/5] frontend invariato, skip build"
fi

# 4) Restart backend ------------------------------------------------------------
set_status status=restarting step=restart
echo "[$(ts)] [4/5] systemctl restart noc-backend"
sudo -n /bin/systemctl restart noc-backend.service || fail 4 restart "restart noc-backend fallito (sudoers?)"

# 5) Healthcheck ------------------------------------------------------------------
set_status step=healthcheck
HEALTHY=0
for i in $(seq 1 60); do
    sleep 1
    if curl -fsS -o /dev/null --max-time 2 "$HEALTH_URL" 2>/dev/null; then
        echo "[$(ts)]   noc-backend healthy dopo ${i}s"; HEALTHY=1; break
    fi
done
[ "$HEALTHY" = 1 ] || fail 5 healthcheck "noc-backend non risponde dopo 60s dal restart"

if systemctl list-unit-files 2>/dev/null | grep -q '^noc-frontend\.service'; then
    sudo -n /bin/systemctl restart noc-frontend.service || echo "[$(ts)] [WARN] restart noc-frontend fallito (non bloccante)"
fi

echo "$NEW_SHA" > "$STATE_DIR/last_success_sha"
set_status status=success exit_code=0 step=done healthy=true finished_at="$(ts)"
report
echo "[$(ts)] === auto-deploy DONE (commit $NEW_SHA) ==="
exit 0
