#!/bin/bash
# Copy the library to iCloud Drive one top-level folder at a time, only when the Mac has room for it.
# Copy only (the SSD is never touched). iCloud uploads in the background; `brctl evict` frees the local copy of
# files that are already uploaded, so the disk never has to hold the whole library.
SRC="/Volumes/Extreme SSD/Bibliotheque_Cedric"
DEST="$HOME/Library/Mobile Documents/com~apple~CloudDocs/Bibliotheque_Cedric"
MARGIN_GB=12
free_gb() { df -g "$HOME" | tail -1 | awk '{print $4}'; }
EXCLUDES=(--exclude="Doublons/" --exclude="._*" --exclude=".DS_Store" --exclude=".Spotlight-V100" --exclude=".fseventsd" --exclude=".Trashes")
mkdir -p "$DEST"
for dir in $(ls "$SRC" | grep -v '^Doublons$'); do
  need=$(rsync -rtn --stats "${EXCLUDES[@]}" "$SRC/$dir/" "$DEST/$dir/" 2>/dev/null | awk -F': ' '/Total transferred file size/{gsub(/[^0-9]/,"",$2); printf "%d", $2/1073741824+1}')
  need=${need:-1}
  while [ "$(free_gb)" -lt $((need + MARGIN_GB)) ]; do
    echo "$(date +%T) $dir: besoin de ${need} Go, libre $(free_gb) Go : j'attends que iCloud libère de la place"
    brctl evict "$DEST" >/dev/null 2>&1
    sleep 300
  done
  echo "$(date +%T) copie de $dir (${need} Go à copier)"
  rsync -rt --delete "${EXCLUDES[@]}" "$SRC/$dir/" "$DEST/$dir/" || echo "ERREUR rsync sur $dir"
done
echo "$(date +%T) terminé"
