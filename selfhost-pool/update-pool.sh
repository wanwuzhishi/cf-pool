#!/usr/bin/env bash
# update-pool.sh — 测速 + 更新自建 Cloudflare 优选 IP 池（Linux / OpenWrt / Git Bash）
# 用法：CF_API_TOKEN=xxx CF_ZONE_ID=<REDACTED_ZONE_ID_B> ./update-pool.sh
set -euo pipefail
cd "$(dirname "$0")"

CFST="${CFST:-./CloudflareSpeedTest}"
[ -x "$CFST" ] || CFST="./CloudflareSpeedTest.exe"

OUT4="result4.csv"
OUT6="result6.csv"

echo "[$(date '+%F %T')] IPv4 测速..."
"$CFST" -n 200 -t 4 -tl 250 -dn 10 -o "$OUT4"

if [ -f ipv6.txt ]; then
  echo "[$(date '+%F %T')] IPv6 测速..."
  "$CFST" -f ipv6.txt -n 200 -t 4 -tl 250 -dn 10 -o "$OUT6" || true
fi

ARGS=(--csv4 "$OUT4" --name pool.example.com)
[ -f "$OUT6" ] && ARGS+=(--csv6 "$OUT6")
ARGS+=("$@")

PY=python3
command -v "$PY" >/dev/null 2>&1 || PY=python
"$PY" cf-pool-update.py "${ARGS[@]}"
