#!/bin/zsh

set -u
unsetopt BG_NICE

SCRIPT_DIR="${0:A:h}"
APP_URL="http://127.0.0.1:8000/"

cd "$SCRIPT_DIR" || exit 1

if curl --silent --fail "${APP_URL}api/health" | grep -q '"version":"2.0.1"'; then
  open "$APP_URL"
  exit 0
fi

if curl --silent --fail "${APP_URL}api/bootstrap" >/dev/null 2>&1; then
  EXISTING_PID="$(lsof -tiTCP:8000 -sTCP:LISTEN 2>/dev/null | head -n 1)"
  if [[ -n "${EXISTING_PID}" ]]; then
    EXISTING_COMMAND="$(ps -p "${EXISTING_PID}" -o command= 2>/dev/null || true)"
    if [[ "${EXISTING_COMMAND}" == *server.py* ]]; then
      kill "${EXISTING_PID}" 2>/dev/null || true
      sleep 0.5
    fi
  fi
fi

python3 server.py &
SERVER_PID=$!

for attempt in {1..30}; do
  if curl --silent --fail "${APP_URL}api/bootstrap" >/dev/null 2>&1; then
    open "$APP_URL"
    wait "$SERVER_PID"
    exit $?
  fi
  sleep 0.2
done

echo "ArchiveOS could not start. Review the message above, then try again."
wait "$SERVER_PID"
