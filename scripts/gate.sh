#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

static_only=false
case "${1:-}" in
  "") ;;
  --static) static_only=true ;;
  *) echo "usage: scripts/gate.sh [--static]" >&2; exit 2 ;;
esac

run() {
  echo "==> $*"
  "$@"
}

run env -u UV_FROZEN UV_CONFIG_FILE=/dev/null uv lock --check
run uv run --frozen ruff check .
run uv run --frozen ruff format --check .
run uv run --frozen python scripts/check-bans.py
run uv run --frozen python scripts/check-comments.py
run uv run --frozen ty check
if $static_only; then
  echo "gate: static checks passed"
  exit 0
fi
run env TGCLI_READONLY=1 TGCLI_ACCOUNT=gate-isolation uv run --frozen pytest -q -n auto --dist worksteal --ignore=tests/live
run uv run --frozen pytest -q tests/live

echo "gate: all checks passed"
