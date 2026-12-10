#!/usr/bin/env bash
# Fetch football-data.co.uk snapshots into research/data/raw/football-data and
# record checksums. Fails loudly on any download error: no file is substituted.
# Usage: research/scripts/fd_fetch.sh new/AUT.csv [mmz4281/2627/E2.csv ...]
set -euo pipefail
cd "$(dirname "$0")/../data"
for rel in "$@"; do
  out="raw/football-data/$(echo "$rel" | tr '/' '_')"
  curl -fsSL --max-time 60 -o "$out" "https://www.football-data.co.uk/$rel"
  test -s "$out"
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) https://www.football-data.co.uk/$rel -> $out" >> FETCHLOG
done
find raw -type f | sort | xargs sha256sum > SHA256SUMS
