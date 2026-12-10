"""Which closing-odds columns does a football-data.co.uk file carry, per season?

Reads a local snapshot (never the network) so the output is reproducible:
    python research/scripts/fd_closing_coverage.py research/data/raw/football-data/AUT.csv

Snapshots are fetched with research/scripts/fd_fetch.sh, which also records
sha256 checksums in research/data/SHA256SUMS.
"""

from __future__ import annotations

import csv
import sys
from collections import defaultdict

COLUMNS = {"pinnacle_close": "PSCH", "bet365_close": "B365CH", "betfair_ex_close": "BFECH", "max_close": "MaxCH"}


def main(path: str) -> int:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    by_season: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        season = r.get("Season") or "n/a"
        by_season[season]["matches"] += 1
        for label, col in COLUMNS.items():
            by_season[season][label] += 1 if (r.get(col) or "").strip() else 0
    header = ["season", "matches", *COLUMNS]
    print(" | ".join(header))
    for season in sorted(by_season):
        print(" | ".join(str(x) for x in [season, *(by_season[season][h] for h in header[1:])]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
