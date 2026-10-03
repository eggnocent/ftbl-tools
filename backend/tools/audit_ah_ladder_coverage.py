"""Read satu-saja: cakupan ladder AH per match (quarter vs ±0.5).

1xBet TIDAK menawarkan ±0.5 (terverifikasi live: ladder G2/G2854 tanpa ±0.5) dan
lini quarter (G2854) tersedia per-fixture. Karena itu cakupan ladder menentukan
apakah target AH bisa dieksekusi sama sekali — dipantau agar selisih itu terukur.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from typing import Any


def summarise_ladder(lines: list[float]) -> dict[str, Any]:
    """Ringkas satu ladder; garis diberikan sebagai float home-perspective."""
    normalized = sorted({round(float(x), 2) for x in lines if x is not None})
    return {
        "n_lines": len(normalized),
        "quarter_lines": sum(
            1 for x in normalized
            if abs(abs(x) % 1 - 0.25) < 1e-9 or abs(abs(x) % 1 - 0.75) < 1e-9
        ),
        "half_ball_0p5_lines": sum(1 for x in normalized if abs(abs(x) - 0.5) < 1e-9),
        "whole_lines": sum(
            1 for x in normalized if abs(x) > 1e-9 and abs(abs(x) % 1) < 1e-9
        ),
        "lines": normalized,
    }


def build_report(rows: list[tuple[Any, list[float]]]) -> dict[str, Any]:
    """`rows` = [(match_id, [line, ...])]."""
    ladders = [(mid, summarise_ladder(lines)) for mid, lines in rows]
    with_quarter = [mid for mid, s in ladders if s["quarter_lines"] > 0]
    with_half = [mid for mid, s in ladders if s["half_ball_0p5_lines"] > 0]
    executable_only_0_75 = sum(
        1 for _, s in ladders
        if s["quarter_lines"] == 0 and s["half_ball_0p5_lines"] > 0
    )
    sizes = Counter(s["n_lines"] for _, s in ladders)
    return {
        "n_matches": len(ladders),
        "with_quarter": len(with_quarter),
        "without_quarter": len(ladders) - len(with_quarter),
        "with_0p5_line": len(with_half),
        "ladders_without_quarter_and_without_0p5": len(ladders) - len(with_half) - (
            len(with_quarter) - executable_only_0_75
        ),
        "size_distribution": dict(sorted(sizes.items())),
        "avg_lines": round(sum(s["n_lines"] for _, s in ladders) / len(ladders), 2) if ladders else None,
        "note": (
            "1xBet tidak menawarkan ±0.5; quarter tersedia per-fixture (G2854). "
            "Ladder tanpa quarter membuat target ±0.5/±0.75 tidak dapat dieksekusi."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    from backend.models.database import SessionLocal, MatchOdds

    parser = argparse.ArgumentParser(description="Audit cakupan ladder AH per match")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    db = SessionLocal()
    try:
        rows_db = db.query(MatchOdds.match_id, MatchOdds.handicap_line).filter(
            MatchOdds.market == "spreads", MatchOdds.handicap_line.isnot(None)
        ).all()
    finally:
        db.close()
    gathered: dict[Any, list[float]] = {}
    for mid, line in rows_db:
        gathered.setdefault(mid, []).append(float(line))
    report = build_report(list(gathered.items()))
    print(json.dumps(report, indent=2))
    if args.output:
        with open(args.output, "w") as fh:
            json.dump(report, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
