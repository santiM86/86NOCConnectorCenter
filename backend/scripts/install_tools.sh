#!/usr/bin/env bash
# BLOCCO 0-bis: installa mongodump/mongorestore e rclone in backend/bin (fuori da git), senza sudo.
# Lanciato da deploy.sh a ogni deploy: se le versioni giuste ci sono gia' non scarica nulla.
# Binari ufficiali con verifica SHA-256 (release.json di MongoDB, SHA256SUMS di rclone). Mai fatale per il deploy.
set -uo pipefail
MONGO_TOOLS_VERSION="100.20.1"
RCLONE_VERSION="v1.76.1"
BIN="$(cd "$(dirname "$0")/.." && pwd)/bin"
mkdir -p "$BIN"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
log() { echo "[install_tools] $*"; }

case "$(uname -m)" in
  x86_64|amd64) M_ARCH="x86_64"; R_ARCH="amd64" ;;
  aarch64|arm64) M_ARCH="arm64"; R_ARCH="arm64" ;;
  *) log "architettura $(uname -m) non supportata"; exit 0 ;;
esac
. /etc/os-release 2>/dev/null || true
case "${ID:-}${VERSION_ID:-}" in
  ubuntu24*) M_OS="ubuntu2404" ;; ubuntu22*) M_OS="ubuntu2204" ;; ubuntu20*) M_OS="ubuntu2004" ;;
  debian12*) M_OS="debian12" ;; debian11*) M_OS="debian11" ;; *) M_OS="ubuntu2204" ;;
esac

# --- MongoDB Database Tools ---
if "$BIN/mongodump" --version 2>/dev/null | grep -q "$MONGO_TOOLS_VERSION"; then
  log "mongodump $MONGO_TOOLS_VERSION gia' presente"
else
  INFO=$(curl -fsSL https://downloads.mongodb.org/tools/db/release.json | python3 -c "
import sys, json
d = json.load(sys.stdin)
v = next(x for x in d['versions'] if x['version'] == '$MONGO_TOOLS_VERSION')
dls = [x for x in v['downloads'] if x['arch'] in ('$M_ARCH', 'aarch64' if '$M_ARCH' == 'arm64' else '$M_ARCH')]
dl = next((x for x in dls if x['name'] == '$M_OS'), None) or next(x for x in dls if x['name'] == 'ubuntu2204')  # binari Go: vanno anche su Debian
print(dl['archive']['url'], dl['archive']['sha256'])") || { log "release.json MongoDB non leggibile"; INFO=""; }
  if [ -n "$INFO" ]; then
    URL="${INFO% *}"; SUM="${INFO#* }"
    if curl -fsSL "$URL" -o "$TMP/mt.tgz" && echo "$SUM  $TMP/mt.tgz" | sha256sum -c --quiet -; then
      tar -xzf "$TMP/mt.tgz" -C "$TMP" && cp "$TMP"/mongodb-database-tools-*/bin/mongodump "$TMP"/mongodb-database-tools-*/bin/mongorestore "$BIN/" \
        && chmod 755 "$BIN/mongodump" "$BIN/mongorestore" && log "installato mongodump $MONGO_TOOLS_VERSION ($M_OS $M_ARCH)"
    else
      log "download o checksum MongoDB Tools NON valido: non installato"
    fi
  fi
fi

# --- rclone ---
if "$BIN/rclone" version 2>/dev/null | head -1 | grep -q "$RCLONE_VERSION"; then
  log "rclone $RCLONE_VERSION gia' presente"
else
  F="rclone-$RCLONE_VERSION-linux-$R_ARCH.zip"
  if curl -fsSL "https://downloads.rclone.org/$RCLONE_VERSION/$F" -o "$TMP/$F" \
     && curl -fsSL "https://downloads.rclone.org/$RCLONE_VERSION/SHA256SUMS" -o "$TMP/SUMS" \
     && (cd "$TMP" && grep " $F\$" SUMS | sha256sum -c --quiet -); then
    python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$TMP/$F" "$TMP" \
      && cp "$TMP"/rclone-*/rclone "$BIN/" && chmod 755 "$BIN/rclone" && log "installato rclone $RCLONE_VERSION"
  else
    log "download o checksum rclone NON valido: non installato"
  fi
fi
exit 0
