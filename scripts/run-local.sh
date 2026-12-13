#!/usr/bin/env bash
# Run the app on this machine, settings from .env: PostgreSQL and the DTS emulator in Docker, two workers and the
# API here. Stopping this script (Ctrl+C) stops the workers too.
#   scripts/run-local.sh          # build the frontend, serve everything on PORT (8306)
#   scripts/run-local.sh --dev    # Vite with hot reload on http://localhost:5173 (proxies /api to the backend)
# The whole thing as containers instead:  docker compose --profile app up --build
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib.sh
source scripts/lib.sh

dev=""
case "${1:-}" in
  "") ;;
  --dev) dev=1 ;;
  *) echo "usage: $0 [--dev]" >&2; exit 1 ;;
esac

need uv "https://docs.astral.sh/uv/getting-started/installation/"
[ -f .env ] || { cp .env.example .env; echo "Created .env from .env.example."; }
uv sync
# fail now, not after the build, when another app holds the port
port=$(uv run python -c "from report_writer.config import get_settings; print(get_settings().port)")
if (echo >"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
  holder=$(ss -ltnpH "sport = :$port" 2>/dev/null | grep -o 'users:(([^)]*' | head -1)
  echo "Port $port is in use${holder:+ ($holder)}: stop that, or set PORT in .env." >&2
  exit 1
fi
export PORT="$port"  # for Vite's proxy (--dev)
scripts/db.sh up
docker compose up -d dts  # Durable Task Scheduler emulator, dashboard on http://localhost:54633

need npm "https://nodejs.org"
[ -d frontend/node_modules ] || (cd frontend && npm ci)
pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT
if [ -n "$dev" ]; then
  (cd frontend && npm run dev) &
  pids+=($!)
else
  (cd frontend && npm run build)
fi
mkdir -p .local
for n in 1 2; do  # two workers: kill one (demo button, or kill <pid>) and the other carries on
  WORKER_NAME="local-$n" uv run report-writer-worker >".local/worker-$n.log" 2>&1 &
  pids+=($!)
  echo "worker local-$n: pid $!, log .local/worker-$n.log"
done
uv run report-writer
