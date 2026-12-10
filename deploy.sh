#!/bin/bash
# Tutto lo script e' dentro main(): bash lo legge per intero PRIMA di eseguirlo, quindi il
# "git reset --hard" (che riscrive questo stesso file) non puo' alterarne l'esecuzione.
main() {
set -eE # Stop the script immediately if any command fails (-E: trap ERR anche nelle funzioni)

# Restore standard Linux PATH because systemd limits it to just the python python venv
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH

# Load Node Version Manager (NVM) so 'nvm' and 'yarn' commands become available
export NVM_DIR="$HOME/.nvm"
[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"


# Log all output to a deployment log file
REPO="${NOC_REPO_DIR:-/home/arslan/86NOCConnectorCenter}"
exec > "$REPO/deploy.log" 2>&1

STATUS_FILE="$REPO/deploy_status.json"
STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
COMMIT=""
STEP="start"

# deploy_status.json: commit, ora, step, esito (letto dal backend e da GitHub Actions)
write_status() {  # write_status <result> [errore]
    python3 -c 'import json,sys,datetime; k=["commit","started_at","step","result","error"]; d=dict(zip(k,sys.argv[1:])); d["error"]=d.get("error") or None; d["updated_at"]=datetime.datetime.now(datetime.timezone.utc).isoformat(); open(sys.argv[6],"w").write(json.dumps(d))' \
        "$COMMIT" "$STARTED_AT" "$STEP" "$1" "${2:-}" "$STATUS_FILE" || true
}

# Su qualunque errore: messaggio chiaro nel log, stato "failed" e alert al NOC (Telegram) tramite il backend ancora attivo
on_error() {
    local msg="step '$STEP' fallito (riga $1, exit $2)"
    [ "$STEP" = "pip" ] && msg="pip install fallito: dipendenze backend NON installate, il backend resta sul codice precedente"
    echo "========================================"
    echo "[ERRORE] $msg"
    echo "Deployment FAILED at $(date)"
    echo "========================================"
    write_status failed "$msg"
    TOKEN=$(grep -E '^WEBHOOK_SECRET=' "$REPO/backend/.env" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")
    curl -sS -m 15 -X POST "${NOC_DEPLOY_REPORT_URL:-http://127.0.0.1:8001/api/webhooks/github-deploy/report}" -H "X-Deploy-Token: $TOKEN" \
        || echo "[WARN] alert al NOC non inviato (backend non raggiungibile)"
    exit "$2"
}
trap 'on_error $LINENO $?' ERR

echo "========================================"
echo "Deployment started at $(date)"
echo "========================================"

# 1. Go to project directory
cd "$REPO"

# 2. Pull latest changes (hard reset to match remote)
STEP="git"
write_status running
echo "Pulling latest code from main branch..."
git fetch origin main
git reset --hard origin/main
COMMIT=$(git rev-parse HEAD)
echo "Commit: $COMMIT"

# 3. Update Backend (prima del frontend: se pip fallisce non resta un frontend nuovo con un backend vecchio)
STEP="pip"
write_status running
echo "Installing backend dependencies..."
cd backend
# Use the existing virtual environment pip
venv/bin/pip install -r requirements.txt
# BLOCCO 0-bis: mongodump/rclone in backend/bin (checksum ufficiali, senza sudo, mai fatale)
bash scripts/install_tools.sh || echo "strumenti backup non installati (non blocca il deploy)"
cd ..

# 4. Build Frontend
STEP="frontend"
write_status running
echo "Building frontend..."
cd frontend
nvm use v20
yarn install
yarn run build
cd ..

# 5. Restart Backend Server
STEP="restart"
write_status running
echo "========================================"
echo "Deployment Complete at $(date)!"
echo "========================================"
echo "Restarting backend service..."


# IMPORTANT: This script is a CHILD of noc-backend (spawned by the webhook).
# When systemd restarts noc-backend it kills this entire cgroup, including us.
# So we background the restart, disown it, and exit immediately.
# The D-Bus message reaches systemd PID 1 before the cgroup is killed.
# Il nuovo backend, all'avvio, segna deploy_status.json come "success" se gira sul commit $COMMIT.
trap - ERR
sudo -n /bin/systemctl restart noc-backend &
disown
exit 0
}

main "$@"
exit $?
