#!/bin/bash
set -euo pipefail

export DATA_DIR="${DATA_DIR:-/data}"
export HOME="${HOME:-/home/app}"
export DISPLAY="${DISPLAY:-:99}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "${DATA_DIR}"
    chown -R app:app "${DATA_DIR}" || true
    exec setpriv --reuid=1000 --regid=1000 --clear-groups "$0" "$@"
fi

mkdir -p "${DATA_DIR}"

echo "Starting Xvfb on ${DISPLAY}..."
Xvfb "${DISPLAY}" -screen 0 1280x900x24 -ac +extension GLX +render -noreset \
    >/tmp/xvfb.log 2>&1 &
XVFB_PID=$!

for _ in $(seq 1 40); do
    if xdpyinfo -display "${DISPLAY}" >/dev/null 2>&1; then
        break
    fi
    if ! kill -0 "${XVFB_PID}" 2>/dev/null; then
        echo "Xvfb failed to start:"
        cat /tmp/xvfb.log || true
        exit 1
    fi
    sleep 0.25
done

echo "Starting x11vnc on 127.0.0.1:${VNC_PORT:-5900}..."
x11vnc -display "${DISPLAY}" -forever -shared -nopw -localhost -rfbport "${VNC_PORT:-5900}" \
    >/tmp/x11vnc.log 2>&1 &

exec uvicorn app.main:app --host 0.0.0.0 --port "${APP_PORT:-8000}"
