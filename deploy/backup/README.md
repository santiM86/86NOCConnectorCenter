# Backup MongoDB di ARGUS – istruzioni per il server

Il backup gira **ogni notte alle 02:30** (ora italiana) e usa `mongodump --gzip --archive`.
- **Rotazione:** tiene 7 backup giornalieri e 4 settimanali (quelli della domenica).
- **Copia esterna:** copia ogni backup fuori dal server con **rclone**.
- **Esito:** arriva su Telegram ed è visibile in **Impostazioni → Stato sistema**.
- **Backup mancato:** se il timer si ferma e alle 9 l'ultimo backup riuscito ha più di 26 ore, arriva un avviso Telegram.

Percorsi usati sotto: `/home/arslan/86NOCConnectorCenter/backend` e il venv `backend/venv`.

## 1. Installazione degli strumenti

```bash
# mongodump / mongorestore (MongoDB Database Tools)
sudo apt-get install -y mongodb-database-tools      # oppure il pacchetto .deb da mongodb.com/try/download/database-tools
mongodump --version

# rclone (copia esterna)
sudo apt-get install -y rclone                       # oppure: curl https://rclone.org/install.sh | sudo bash
rclone version

# cartella dei backup (deve avere spazio libero per circa 7+4 backup)
sudo mkdir -p /var/backups/argus && sudo chown arslan:arslan /var/backups/argus && chmod 700 /var/backups/argus
df -h /var/backups
```

## 2. Configurazione di rclone (le credenziali restano in rclone.conf, MAI nel codice né nel .env)

```bash
sudo -u arslan rclone config
#  n) New remote -> nome: argusbk
#  Backblaze B2: tipo "b2", account = keyID, key = applicationKey (chiave limitata al solo bucket)
#  S3 (AWS/Wasabi/...): tipo "s3"
#  SFTP: tipo "sftp" (host, utente, chiave SSH)
#  OneDrive: tipo "onedrive" (rclone apre il login Microsoft; su server senza browser usa "rclone authorize" da un PC)
chmod 600 /home/arslan/.config/rclone/rclone.conf
sudo -u arslan rclone mkdir argusbk:argus-backup/prod
sudo -u arslan rclone lsd argusbk:argus-backup
```

Consiglio per Backblaze B2: crea un bucket **privato** con Object Lock o "keep all versions" e una
application key valida **solo** per quel bucket. Così un attacco al server non può cancellare i backup già copiati.

## 3. Variabili nel backend/.env (solo nomi e percorsi, nessuna credenziale)

```
BACKUP_DIR=/var/backups/argus
BACKUP_RCLONE_REMOTE=argusbk:argus-backup/prod
BACKUP_KEEP_DAILY=7
BACKUP_KEEP_WEEKLY=4
```
Facoltative:
- `BACKUP_RCLONE_CONFIG=/home/arslan/.config/rclone/rclone.conf`, se rclone.conf non è nel percorso standard.
- `BACKUP_EXCLUDE=...`, per sostituire l'elenco delle collezioni escluse.

**Se `BACKUP_RCLONE_REMOTE` manca**, il backup viene fatto solo sul server e arriva un avviso su Telegram
("copia fuori dal server NON configurata"). Lo stesso avviso compare in Stato sistema.

**Collezioni escluse di default** (ricostruibili o temporanee): ai_cache, ai_alerts, leader_locks, task_locks,
rate_limit_counters, login_attempts, connector_nonces, webauthn_challenges, fingerbank_cache, osint_ip_cache,
wan_geoip_cache, datto_sites_cache, omada_sites_cache, zyxel_orgs_cache, arp_cache, agent_log_buffer,
engine_heartbeats, telegram_flood, telegram_outbox, sessions, refresh_tokens, console_sessions, rmt_sessions,
web_proxy_sessions. Dopo un ripristino gli utenti devono rifare il login.

## 4. Primo test a mano

```bash
cd /home/arslan/86NOCConnectorCenter/backend
sudo -u arslan venv/bin/python scripts/backup_mongo.py
ls -lh /var/backups/argus/daily/
sudo -u arslan rclone ls argusbk:argus-backup/prod
```
Deve arrivare il messaggio Telegram "Backup ARGUS riuscito" con dimensione e durata.

## 5. Attivazione del timer notturno (systemd)

```bash
cd /home/arslan/86NOCConnectorCenter
sudo cp deploy/backup/argus-backup.service deploy/backup/argus-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now argus-backup.timer
systemctl list-timers argus-backup.timer        # prossima esecuzione
journalctl -u argus-backup.service -n 50        # log dell'ultima esecuzione
```
In alternativa con cron (`crontab -e` dell'utente arslan, server in ora italiana):
```
30 2 * * * cd /home/arslan/86NOCConnectorCenter/backend && venv/bin/python scripts/backup_mongo.py >> /var/backups/argus/backup.log 2>&1
```

## 6. Prova di ripristino (una volta al mese, a mano)

```bash
cd /home/arslan/86NOCConnectorCenter/backend
sudo -u arslan venv/bin/python scripts/backup_restore_test.py
```
Cosa fa:
1. Ripristina l'ultimo backup nel database temporaneo `argus_restore_test`, solo le collezioni principali.
2. Confronta i conteggi con la produzione.
3. Cancella `argus_restore_test`.

La produzione non viene toccata. L'esito arriva su Telegram e in Stato sistema.

Opzioni:
- `--tutto`: ripristina tutte le collezioni. Serve spazio disco quanto il database.
- `--file PERCORSO`: prova un backup specifico. Esempio da quello esterno:
  ```bash
  rclone copy argusbk:argus-backup/prod/daily/argus-AAAAMMGG-0230.archive.gz /tmp/
  venv/bin/python scripts/backup_restore_test.py --file /tmp/argus-AAAAMMGG-0230.archive.gz
  ```

## 7. Ripristino vero (emergenza)

```bash
sudo systemctl stop noc-backend
mongorestore --uri "$MONGO_URL" --archive=/var/backups/argus/daily/argus-AAAAMMGG-0230.archive.gz --gzip --drop
sudo systemctl start noc-backend
```
`--drop` sostituisce le collezioni presenti nel backup. Prima di usarlo, fai sempre una prova con `backup_restore_test.py`.
