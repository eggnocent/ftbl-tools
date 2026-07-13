"""
DCI validation: does Defensive Convergence Index discriminate Over/Under accuracy?

Method: For every finished prediction where market='over_under' and selection
starts with 'Over', compute DCI from current team_stats + standings + h2h, then
bucket by DCI level and compare empirical correctness.

Hypothesis: high DCI matches have systematically LOWER Over-pick accuracy →
suggesting our mean-Poisson + GAP blend over-predicts goals when tactical
equilibrium dominates.
"""
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from backend.core.math.dci import compute_dci

DB = "football.db"


def fetch_data():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # Get league sizes (used for standing_mid)
    cur.execute("""
        SELECT league, COUNT(DISTINCT team_name) AS n
        FROM team_stats
        GROUP BY league
    """)
    league_size = {r["league"]: r["n"] for r in cur.fetchall()}

    # All Over predictions evaluated
    cur.execute("""
        SELECT
            p.id              AS pid,
            p.match_id        AS mid,
            p.prediction_value AS sel,
            p.confidence      AS conf,
            a.was_correct     AS correct,
            m.home_team       AS h,
            m.away_team       AS a,
            m.home_score      AS hs,
            m.away_score      AS as_,
            m.league          AS league,
            m.season          AS season
        FROM predictions p
        JOIN accuracy_log a ON a.prediction_id = p.id
        JOIN matches      m ON m.id = p.match_id
        WHERE p.prediction_type = 'over_under'
          AND p.prediction_value LIKE 'Over%'
          AND a.was_correct IS NOT NULL
          AND m.status = 'finished'
    """)
    rows = [dict(r) for r in cur.fetchall()]
    print(f"[load] {len(rows)} Over predictions evaluated")

    # Index team_stats by (league, team_name) for fast lookup
    cur.execute("""
        SELECT league, team_name, ppda,
               xg_home_pm, xg_away_pm, gf_home_pm, gf_away_pm,
               avg_goals_for
        FROM team_stats
    """)
    ts = {}
    for r in cur.fetchall():
        ts[(r["league"], r["team_name"])] = dict(r)
    print(f"[load] {len(ts)} team_stats rows")

    # Standings
    cur.execute("SELECT league, team_name, position FROM standings")
    st = {(r["league"], r["team_name"]): r["position"] for r in cur.fetchall()}
    print(f"[load] {len(st)} standings rows")

    # Pre-fetch H2H per (home, away) — we'll filter to matches before pred date
    cur.execute("""
        SELECT home_team, away_team, home_score, away_score, match_date
        FROM head_to_head
        WHERE home_score IS NOT NULL
    """)
    h2h_raw = defaultdict(list)
    for r in cur.fetchall():
        key = tuple(sorted((r["home_team"], r["away_team"])))
        h2h_raw[key].append({
            "home_score": r["home_score"],
            "away_score": r["away_score"],
        })
    print(f"[load] {sum(len(v) for v in h2h_raw.values())} h2h entries across {len(h2h_raw)} pairs")

    conn.close()
    return rows, ts, st, h2h_raw, league_size


def build_inputs(row, ts, st, h2h_raw, league_size):
    league = row["league"]
    h_ts = ts.get((league, row["h"])) or {}
    a_ts = ts.get((league, row["a"])) or {}
    h_pos = st.get((league, row["h"]))
    a_pos = st.get((league, row["a"]))
    h2h_key = tuple(sorted((row["h"], row["a"])))
    h2h = h2h_raw.get(h2h_key, [])
    return dict(
        home_ppda=h_ts.get("ppda"),
        away_ppda=a_ts.get("ppda"),
        home_xg_home_pm=h_ts.get("xg_home_pm"),
        away_xg_away_pm=a_ts.get("xg_away_pm"),
        home_gf_pm=h_ts.get("gf_home_pm") or h_ts.get("avg_goals_for"),
        away_gf_pm=a_ts.get("gf_away_pm") or a_ts.get("avg_goals_for"),
        home_position=h_pos,
        away_position=a_pos,
        league_size=league_size.get(league),
        h2h=h2h,
    )


def main():
    rows, ts, st, h2h_raw, league_size = fetch_data()

    results = []
    skipped_no_components = 0
    for r in rows:
        inputs = build_inputs(r, ts, st, h2h_raw, league_size)
        dci = compute_dci(**inputs)
        if dci.n_components == 0:
            skipped_no_components += 1
            continue
        results.append({
            "dci": dci.score,
            "n_comp": dci.n_components,
            "correct": bool(r["correct"]),
            "league": r["league"],
            "comps": dci.components,
        })
    print(f"[compute] {len(results)} with DCI, {skipped_no_components} skipped (no inputs)")
    print()

    # Bucket analysis
    def bucket(d):
        if d < 0.30: return "0.0-0.3 (low)"
        if d < 0.45: return "0.3-0.45"
        if d < 0.60: return "0.45-0.60"
        if d < 0.75: return "0.60-0.75 (high)"
        return "0.75+ (very high)"

    by_bucket = defaultdict(lambda: [0, 0])
    for r in results:
        b = bucket(r["dci"])
        by_bucket[b][0] += 1
        if r["correct"]:
            by_bucket[b][1] += 1

    print("=== Over-pick accuracy by DCI bucket ===")
    print(f"{'Bucket':<24} {'n':>6} {'wins':>6} {'acc%':>8}")
    for b in ["0.0-0.3 (low)", "0.3-0.45", "0.45-0.60", "0.60-0.75 (high)", "0.75+ (very high)"]:
        n, w = by_bucket[b]
        if n == 0:
            continue
        print(f"{b:<24} {n:>6} {w:>6} {100*w/n:>7.1f}%")

    # Binary split at 0.55 for power
    lo = [r for r in results if r["dci"] < 0.55]
    hi = [r for r in results if r["dci"] >= 0.55]
    lo_acc = sum(1 for r in lo if r["correct"]) / len(lo) if lo else 0
    hi_acc = sum(1 for r in hi if r["correct"]) / len(hi) if hi else 0
    print()
    print("=== Binary split at DCI=0.55 ===")
    print(f"DCI <  0.55: n={len(lo):>4}  acc={100*lo_acc:.1f}%")
    print(f"DCI >= 0.55: n={len(hi):>4}  acc={100*hi_acc:.1f}%")
    print(f"Δ accuracy:  {100*(lo_acc - hi_acc):+.1f}pp (positive = DCI predictive)")

    # Two-proportion z-test
    if lo and hi:
        from math import sqrt
        p1 = lo_acc
        p2 = hi_acc
        n1 = len(lo)
        n2 = len(hi)
        p_pool = (p1 * n1 + p2 * n2) / (n1 + n2)
        se = sqrt(p_pool * (1 - p_pool) * (1 / n1 + 1 / n2))
        z = (p1 - p2) / se if se > 0 else 0
        print(f"z-stat: {z:.2f}  (|z|>1.96 ≈ p<0.05; |z|>2.58 ≈ p<0.01)")

    # League-specific: focus on lower-tier defensive leagues
    print()
    print("=== Per-league split (DCI≥0.55 only, top 12 by n) ===")
    by_league = defaultdict(lambda: [0, 0, 0, 0])  # [n_lo, w_lo, n_hi, w_hi]
    for r in results:
        idx = 0 if r["dci"] < 0.55 else 2
        by_league[r["league"]][idx] += 1
        if r["correct"]:
            by_league[r["league"]][idx + 1] += 1

    leagues_sorted = sorted(by_league.items(), key=lambda x: -(x[1][0] + x[1][2]))
    print(f"{'League':<28} {'n_lo':>5} {'acc_lo':>8} {'n_hi':>5} {'acc_hi':>8} {'Δpp':>7}")
    for league, (n_lo, w_lo, n_hi, w_hi) in leagues_sorted[:12]:
        if n_hi < 5: continue
        acc_lo = 100 * w_lo / n_lo if n_lo else 0
        acc_hi = 100 * w_hi / n_hi if n_hi else 0
        delta = acc_lo - acc_hi
        print(f"{league:<28} {n_lo:>5} {acc_lo:>7.1f}% {n_hi:>5} {acc_hi:>7.1f}% {delta:>+6.1f}")


if __name__ == "__main__":
    main()
