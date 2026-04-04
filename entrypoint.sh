#!/usr/bin/env sh
set -e

# Forward signals so the container stops cleanly
trap 'echo "[runner] $(date -Iseconds) SIGTERM received, exiting"; exit 0' TERM INT

# Run forever: execute the sync, then sleep ~1 hour
while true; do
  echo "[runner] $(date -Iseconds) starting sync..."
  # -u: unbuffered so logs hit stdout immediately
  if ! python -u /app/main.py; then
    code=$?
    echo "[runner] $(date -Iseconds) main.py exited with code $code" >&2
    # continue loop; container stays up and will try again next hour
  fi
  echo "[runner] $(date -Iseconds) sleeping 3600s..."
  sleep 3600 &
  wait $!
done

