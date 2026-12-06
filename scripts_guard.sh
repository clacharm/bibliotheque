#!/bin/zsh
# Pause the copy streams when the internal disk is nearly full; resume when space returns.
# "available" is what the Finder shows (free + purgeable, bin/freespace); "raw" is df, the safety floor.
here=${0:A:h}
paused=0
while pgrep -f copy_books >/dev/null; do
  avail=$("$here/bin/freespace")
  raw=$(( $(df -k / | awk 'NR==2{print $4}') / 1048576 ))
  if (( (avail < 20 || raw < 8) && paused == 0 )); then pkill -STOP -f copy_books; paused=1; echo "$(date +%T) PAUSE available=${avail}G raw=${raw}G"; fi
  if (( avail > 30 && raw >= 12 && paused == 1 )); then pkill -CONT -f copy_books; paused=0; echo "$(date +%T) RESUME available=${avail}G raw=${raw}G"; fi
  sleep 20
done
