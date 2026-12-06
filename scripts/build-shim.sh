#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
out="${1:-$root/bin/tg-fast}"
mkdir -p "$(dirname "$out")"
"${CC:-cc}" -O2 -std=c11 -Wall -Wextra -Werror "$root/shim/tg_fast.c" -o "$out" -lm
echo "built $out"
