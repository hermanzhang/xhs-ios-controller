#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -d "frontend/dist" ]; then
  echo ">>> 首次运行，正在构建前端界面..."
  (cd frontend && npm run build)
fi

HOST="${XHS_HOST:-127.0.0.1}"
PORT="${XHS_PORT:-8765}"
URL="http://${HOST}:${PORT}"

echo ">>> 启动小红书 iOS 群控中控台: $URL"
(sleep 1.5 && open "$URL") &

exec "$ROOT_DIR/.venv/bin/uvicorn" backend.main:app --host "$HOST" --port "$PORT"
