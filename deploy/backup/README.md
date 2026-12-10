# Backup MongoDB di ARGUS

Tutto si configura dall'interfaccia, solo admin. Sul server non serve nessun comando: gli strumenti
(mongodump/mongorestore e rclone) li installa il deploy automatico in `backend/bin`. Sono binari
ufficiali con verifica SHA-256 e non serve sudo.

## Impostazioni › Backup
- **Strumenti**: versione di mongodump, mongorestore e rclone e se sono presenti. Se ne manca uno lo installa il prossimo deploy.
- **Backup notturno**:
  - attiva/disattiva e orario (ora italiana);
  - quanti backup giornalieri e settimanali tenere (quelli settimanali sono quelli della domenica);
  - cartella sul server;
  - collezioni escluse (solo quelle ricostruibili o temporanee: cache, lock, contatori, sessioni). Le collezioni principali non si possono escludere.
  - Dopo un ripristino gli utenti rifanno il login.
- **Pianificazione**: la fa ARGUS stessa, con un solo processo alla volta e un lock su MongoDB. Non c'è nessun timer o cron.
  Se in passato è stato installato il timer systemd `argus-backup`, non dà fastidio: con il backup attivo dalla pagina non fa nulla.
- **Copia fuori dal server**: Backblaze B2, S3 compatibile (AWS, Wasabi, MinIO…), SFTP (con password) o WebDAV (Nextcloud, SharePoint…).
  - OneDrive e Google Drive non sono disponibili: richiedono un login dal browser che rclone non può fare senza riga di comando.
  - Le credenziali sono salvate **cifrate** nel database e non vengono mai mostrate di nuovo.
  - La configurazione di rclone esiste solo in memoria (variabili `RCLONE_CONFIG_*`), mai su disco.
  - **Prova destinazione** scrive, legge e cancella un piccolo file di prova.
  - Ogni backup viene copiato fuori dal server. In remoto si tiene la stessa rotazione e vengono cancellati solo i file di ARGUS.
  - Se la destinazione manca o la copia fallisce, il backup locale si fa comunque e arriva un **avviso** su Telegram e in Stato sistema.
- **Cifra i backup fuori sede (consigliato)**: usa rclone *crypt*. I file in remoto sono cifrati e hanno nomi illeggibili.
  La password si inserisce dalla pagina ed è salvata cifrata. **Conservala anche fuori da ARGUS** (password manager):
  senza di lei i backup esterni non si possono aprire.
- **Esegui backup ora**: parte in background, uno alla volta.
- **Prova ripristino ora** (una volta al mese):
  1. ripristina l'ultimo backup in un database temporaneo;
  2. confronta i conteggi delle collezioni principali con la produzione;
  3. cancella il database temporaneo.
  - La produzione non viene toccata.
- **Chiave del vault**: senza la chiave di cifratura del vault (`ENCRYPTION_KEY` più il salt) le credenziali contenute in un
  backup ripristinato sono **illeggibili**.
  - "Esporta chiave vault" (solo superadmin, con codice 2FA, registrato in audit) scarica un file cifrato con una
    passphrase scelta da te (AES-256-GCM, scrypt).
  - Conserva il file e la passphrase in un posto sicuro, **separato dal server e dai backup**.

## Impostazioni › Stato sistema
- Ultimo backup riuscito (dimensione, durata), copia esterna, ultima prova di ripristino e ultimi esiti.
- Avviso alle 9 su Telegram se l'ultimo backup riuscito ha più di 26 ore.
- **Controllo esterno**: stato di `/api/health` (per UptimeRobot) e URL heartbeat (healthchecks.io), salvato cifrato.
- **Verifiche (sola lettura)**: conteggi alert di un cliente, duplicati di `alerts.id`, stima della conservazione dati.
- **Applica conservazione dati** (solo superadmin, con conferma "APPLICA"):
  - corregge i TTL e cancella a lotti in background i dati oltre le durate decise;
  - gli alert attivi non vengono mai toccati;
  - esito in pagina e su Telegram.

## Emergenza: ripristino completo
Il ripristino vero sostituisce il database di produzione: va fatto con l'assistenza di chi gestisce ARGUS,
partendo dal backup più recente (locale o dalla copia esterna) e dal file della chiave del vault.
