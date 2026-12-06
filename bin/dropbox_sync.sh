#!/bin/bash
# Send the library to Dropbox shelf by shelf (rclone copy never deletes), then check every file's hash.
# Safe to stop and restart: rclone only sends what is missing. Log: data/logs/dropbox-sync.log
SRC="${1:-/Volumes/Extreme SSD/Bibliotheque_Cedric}"
DST="${2:-dropbox:Bibliotheque_Cedric}"
LOG="$(cd "$(dirname "$0")/.." && pwd)/data/logs/dropbox-sync.log"
EXCLUDES=(--exclude "._*" --exclude ".DS_Store" --exclude "Doublons/**")
log() { echo "$(date +%H:%M:%S) $*" | tee -a "$LOG"; }

for shelf in "$SRC"/*/; do
  name="$(basename "$shelf")"
  [ "$name" = "Doublons" ] && continue
  attempt=0
  while true; do
    attempt=$((attempt + 1))
    until rclone lsf "${DST%%:*}:" --max-depth 1 --dirs-only --timeout 8s --retries 1 >/dev/null 2>&1; do
      log "pas de réseau, nouvel essai dans 60 s"; sleep 60  # a change of network (home, IUT) just pauses the upload
    done
    log "envoi de $name (essai $attempt)"
    if rclone copy "$shelf" "$DST/$name" "${EXCLUDES[@]}" --transfers 4 --checkers 8 --retries 3 --stats 0 -q >>"$LOG" 2>&1 \
       && rclone check "$shelf" "$DST/$name" "${EXCLUDES[@]}" --one-way -q >>"$LOG" 2>&1; then
      log "OK $name"; break
    fi
    log "ECHEC $name"; sleep 60
  done
done
log "terminé"
