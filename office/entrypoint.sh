#!/bin/sh
set -e
MEDIA_DIR="${VACATION__MEDIA_PATH:-/app/media}"
mkdir -p "$MEDIA_DIR/vacation_leave_requests"

if [ "$(id -u)" = "0" ]; then
  chown -R 10001:0 "$MEDIA_DIR" 2>/dev/null || true
  chmod -R u+rwX,g+rwX "$MEDIA_DIR" 2>/dev/null || true
  if command -v setpriv >/dev/null 2>&1; then
    HOME="$(getent passwd appuser | cut -d: -f6)"
    export HOME
    exec setpriv --reuid=10001 --regid=0 --clear-groups -- "$@"
  fi
  if command -v runuser >/dev/null 2>&1; then
    exec runuser -u appuser -- "$@"
  fi
  echo "office entrypoint: no runuser/setpriv; refusing to stay root" >&2
  exit 1
fi
exec "$@"
