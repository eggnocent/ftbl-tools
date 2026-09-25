"""
DCI validation (as-of) — does DCI add information ABOVE lambda_sum?

Fixes vs the previous version of this script:

1. As-of team_stats / standings:
   - season-matched to the predicted match (a 2024-2025 prediction must not
     read 2025-2026 aggregates), AND
   - snapshot-deduped: when a (league, team, season) has several upserted rows,
     pick the latest with updated_at <= match_date; if none exists, fall back
     to the earliest row and flag it as post-scrape (still leaky, but reported).
2. As-of H2H: only meetings with match_date strictly before the predicted
   match date (the old version claimed to filter but never did).
3. True model lambda_sum: parsed from predictions.reasoning ("λ_sum=2.91"),
   i.e. the exact value the model used at prediction time — not a proxy.
4. Marginal test: DCI is evaluated against lambda_sum, not standalone:
   - logistic regression P(correct) ~ lambda_sum + DCI with likelihood-ratio
     p-value for the DCI term (primary test), and
   - lambda_sum-stratified (tertile) comparisons of DCI<0.55 vs DCI>=0.55.
5. Both directions (Over and Under), plus production thresholds (0.55/0.65/0.75).
6. Survivorship reconstruction: production flips Over->Under at DCI>=0.65.
   Those matches are absent from the "Over" corpus (they became Under picks).
   The flip marker "[FLIP Over→Under]" is preserved in reasoning, so the
   pre-flip Over pick is reconstructed (same line, opposite direction) and
   included as a virtual row — the DCI>=0.65 region is measured, not skipped.

KNOWN LIMITATIONS (reported, not hidden):
- team_stats / standings are seasonal aggregates upserted in place. Even the
  as-of snapshot contains matches played after the prediction within the same
  season. True intra-season as-of reconstruction would need per-match-day
  snapshots, which the DB does not keep. The post-scrape fallback count is
  printed per analysis.
- Only DCI flips are reconstructed. Other direction-changing rules
  (PL redirect, cross-market, direction-probability-consistency) leave no
  marker in reasoning and are not addressed.

Run: venv/bin/python validate_dci.py
"""
import math
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from backend.core.math.dci import compute_dci  # noqa: E402

DB = str(Path(__file__).parent / "football.db")

_LAM_RE = re.compile(r"λ_sum=([0-9.]+)")
_FLIP_RE = re.compile(r"FLIP\s+Over\s*→\s*Under")


# ── helpers ──────────────────────────────────────────────────────────────────

def _ts(value):
    """Normalize a SQLite datetime string to 'YYYY-MM-DD HH:MM:SS' for compare."""
    if not value:
        return ""
    return str(value).strip().replace("T", " ")[:19]


def _line(value):
    try:
        return float(str(value).split()[1])
    except (IndexError, ValueError, AttributeError):
        return None


def _chi2_sf(x):
    """Survival function of chi-square(1) via erfc."""
    return math.erfc(math.sqrt(max(0.0, x) / 2.0))


def _logistic_fit(X, y):
    """IRLS logistic fit. Returns (beta, loglik, cov)."""
    d = X.shape[1]
    beta = np.zeros(d)
    for _ in range(100):
        p = np.clip(1.0 / (1.0 + np.exp(-(X @ beta))), 1e-9, 1 - 1e-9)
        W = p * (1 - p)
        H = (X.T * W) @ X
        grad = X.T @ (y - p)
        step = np.linalg.solve(H + 1e-8 * np.eye(d), grad)
        beta = beta + step
        if float(np.max(np.abs(step))) < 1e-9:
            break
    p = np.clip(1.0 / (1.0 + np.exp(-(X @ beta))), 1e-9, 1 - 1e-9)
    ll = float(np.sum(y * np.log(p) + (1 - y) * np.log(1 - p)))
    W = p * (1 - p)
    H = (X.T * W) @ X
    cov = np.linalg.inv(H + 1e-8 * np.eye(d))
    return beta, ll, cov


def _ztest(n1, p1, n2, p2):
    """Two-proportion z-test, returns (z, p_value)."""
    if n1 == 0 or n2 == 0:
        return None, None
    p_pool = (p1 * n1 + p2 * n2) / (n1 + n2)
    se = math.sqrt(p_pool * (1 - p_pool) * (1 / n1 + 1 / n2))
    if se <= 0:
        return None, None
    z = (p1 - p2) / se
    return z, _chi2_sf(z * z)


# ── data loading ─────────────────────────────────────────────────────────────

def fetch_data():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("""
        SELECT p.id AS pid, p.match_id AS mid, p.prediction_value AS sel,
               p.reasoning AS reasoning,
               a.was_correct AS correct,
               m.home_team AS h, m.away_team AS a,
               m.home_score AS hs, m.away_score AS away_s,
               m.league AS league, m.season AS season, m.match_date AS match_date
        FROM predictions p
        JOIN accuracy_log a ON a.prediction_id = p.id
        JOIN matches m      ON m.id = p.match_id
        WHERE p.prediction_type = 'over_under'
          AND (p.prediction_value LIKE 'Over%' OR p.prediction_value LIKE 'Under%')
          AND a.was_correct IS NOT NULL
          AND m.status = 'finished'
    """)
    rows = [dict(r) for r in cur.fetchall()]
    print(f"[load] {len(rows)} O/U predictions evaluated")

    cur.execute("""
        SELECT league, team_name, season, updated_at, ppda,
               xg_home_pm, xg_away_pm, gf_home_pm, gf_away_pm, avg_goals_for
        FROM team_stats
    """)
    ts_index = defaultdict(list)
    for r in cur.fetchall():
        ts_index[(r["league"], r["team_name"], r["season"])].append(dict(r))
    print(f"[load] {sum(len(v) for v in ts_index.values())} team_stats rows "
          f"({len(ts_index)} identity keys)")

    cur.execute("""
        SELECT league, team_name, season, updated_at, position
        FROM standings
    """)
    st_index = defaultdict(list)
    for r in cur.fetchall():
        st_index[(r["league"], r["team_name"], r["season"])].append(dict(r))
    print(f"[load] {sum(len(v) for v in st_index.values())} standings rows "
          f"({len(st_index)} identity keys)")

    cur.execute("""
        SELECT home_team, away_team, match_date, home_score, away_score
        FROM head_to_head
        WHERE home_score IS NOT NULL AND away_score IS NOT NULL
    """)
    h2h_index = defaultdict(list)
    for r in cur.fetchall():
        h2h_index[tuple(sorted((r["home_team"], r["away_team"])))].append(dict(r))
    print(f"[load] {sum(len(v) for v in h2h_index.values())} h2h entries "
          f"({len(h2h_index)} pairs)")

    cur.execute("""
        SELECT league, season, COUNT(DISTINCT team_name) AS n
        FROM team_stats GROUP BY league, season
    """)
    ls_by_season = {(r["league"], r["season"]): r["n"] for r in cur.fetchall()}
    cur.execute("""
        SELECT league, COUNT(DISTINCT team_name) AS n
        FROM team_stats GROUP BY league
    """)
    ls_any = {r["league"]: r["n"] for r in cur.fetchall()}

    conn.close()
    return rows, ts_index, st_index, h2h_index, ls_by_season, ls_any


def _pick_asof(candidates, match_date):
    """Latest snapshot with updated_at <= match_date, else earliest (post-scrape)."""
    md = _ts(match_date)
    before = [c for c in candidates if _ts(c["updated_at"]) <= md]
    if before:
        return max(before, key=lambda c: _ts(c["updated_at"])), True
    if candidates:
        return min(candidates, key=lambda c: _ts(c["updated_at"])), False
    return None, None


def build_inputs(row, ts_index, st_index, h2h_index, ls_by_season, ls_any, cov):
    league, season, md = row["league"], row["season"], row["match_date"]

    h_ts, h_before = _pick_asof(ts_index.get((league, row["h"], season), []), md)
    a_ts, a_before = _pick_asof(ts_index.get((league, row["a"], season), []), md)
    cov["ts_rows"] += (1 if h_ts else 0) + (1 if a_ts else 0)
    cov["ts_before"] += (1 if h_before else 0) + (1 if a_before else 0)
    cov["ts_after"] += (1 if (h_ts and not h_before) else 0) + (1 if (a_ts and not a_before) else 0)

    h_st, h_st_before = _pick_asof(st_index.get((league, row["h"], season), []), md)
    a_st, a_st_before = _pick_asof(st_index.get((league, row["a"], season), []), md)
    cov["st_rows"] += (1 if h_st else 0) + (1 if a_st else 0)
    cov["st_before"] += (1 if h_st_before else 0) + (1 if a_st_before else 0)

    h2h = [
        m for m in h2h_index.get(tuple(sorted((row["h"], row["a"]))), [])
        if _ts(m["match_date"]) < md
    ]
    cov["h2h_rows"] += len(h2h)

    h_ts, a_ts = h_ts or {}, a_ts or {}
    return dict(
        home_ppda=h_ts.get("ppda"),
        away_ppda=a_ts.get("ppda"),
        home_xg_home_pm=h_ts.get("xg_home_pm"),
        away_xg_away_pm=a_ts.get("xg_away_pm"),
        home_gf_pm=h_ts.get("gf_home_pm") or h_ts.get("avg_goals_for"),
        away_gf_pm=a_ts.get("gf_away_pm") or a_ts.get("avg_goals_for"),
        home_position=h_st.get("position") if h_st else None,
        away_position=a_st.get("position") if a_st else None,
        league_size=ls_by_season.get((league, season)) or ls_any.get(league),
        h2h=h2h,
    )


# ── analysis ─────────────────────────────────────────────────────────────────

def _acc(rows):
    return (sum(1 for r in rows if r["correct"]) / len(rows) * 100.0) if rows else None


def _bucket_table(title, rows):
    def bucket(d):
        if d < 0.30:
            return "0.0-0.3"
        if d < 0.45:
            return "0.3-0.45"
        if d < 0.60:
            return "0.45-0.6"
        if d < 0.75:
            return "0.6-0.75"
        return "0.75+"
    by = defaultdict(list)
    for r in rows:
        by[bucket(r["dci"])].append(r)
    print(f"\n{title}")
    print(f"{'bucket':<12} {'n':>6} {'acc%':>8}")
    for b in ["0.0-0.3", "0.3-0.45", "0.45-0.6", "0.6-0.75", "0.75+"]:
        if by[b]:
            print(f"{b:<12} {len(by[b]):>6} {_acc(by[b]):>7.1f}%")


def _threshold_table(title, rows):
    by = defaultdict(list)
    for r in rows:
        d = r["dci"]
        if d < 0.55:
            by["<0.55"].append(r)
        elif d < 0.65:
            by["0.55-0.65"].append(r)
        elif d < 0.75:
            by["0.65-0.75"].append(r)
        else:
            by[">=0.75"].append(r)
    print(f"\n{title}")
    print(f"{'dci':<12} {'n':>6} {'acc%':>8}")
    for b in ["<0.55", "0.55-0.65", "0.65-0.75", ">=0.75"]:
        if by[b]:
            print(f"{b:<12} {len(by[b]):>6} {_acc(by[b]):>7.1f}%")


def _binary_split(title, rows):
    lo = [r for r in rows if r["dci"] < 0.55]
    hi = [r for r in rows if r["dci"] >= 0.55]
    if not lo or not hi:
        print(f"\n{title}: insufficient rows on one side (lo={len(lo)}, hi={len(hi)})")
        return
    lo_acc, hi_acc = _acc(lo), _acc(hi)
    z, p = _ztest(len(lo), lo_acc / 100.0, len(hi), hi_acc / 100.0)
    print(f"\n{title}")
    print(f"DCI <  0.55: n={len(lo):>4}  acc={lo_acc:.1f}%")
    print(f"DCI >= 0.55: n={len(hi):>4}  acc={hi_acc:.1f}%")
    print(f"Δ accuracy: {lo_acc - hi_acc:+.1f}pp")
    if z is not None:
        print(f"z={z:.2f}  p={p:.3g}")


def _stratified(title, rows):
    """lambda_sum tertiles; within each, DCI<0.55 vs DCI>=0.55 accuracy."""
    lams = np.array([r["lam"] for r in rows])
    q33, q66 = np.percentile(lams, [33.33, 66.67])
    strata = [
        ("low  lambda", [r for r in rows if r["lam"] <= q33]),
        ("mid  lambda", [r for r in rows if q33 < r["lam"] <= q66]),
        ("high lambda", [r for r in rows if r["lam"] > q66]),
    ]
    print(f"\n{title}  (lambda_sum tertiles: <= {q33:.2f} | <= {q66:.2f} | > {q66:.2f})")
    print(f"{'stratum':<14} {'n_lo':>5} {'acc_lo%':>8} {'n_hi':>5} {'acc_hi%':>8} {'Δpp':>8}")
    weights, diffs = [], []
    for label, s in strata:
        lo = [r for r in s if r["dci"] < 0.55]
        hi = [r for r in s if r["dci"] >= 0.55]
        if not lo or not hi:
            print(f"{label:<14} {len(lo):>5} {(_acc(lo) or 0):>7.1f}% "
                  f"{len(hi):>5} {(_acc(hi) or 0):>7.1f}% {'n/a':>8}")
            continue
        diff = _acc(lo) - _acc(hi)
        w = (len(lo) * len(hi)) / (len(lo) + len(hi))
        weights.append(w)
        diffs.append(diff)
        print(f"{label:<14} {len(lo):>5} {_acc(lo):>7.1f}% "
              f"{len(hi):>5} {_acc(hi):>7.1f}% {diff:>+7.1f}")
    if diffs:
        pooled = sum(w * d for w, d in zip(weights, diffs)) / sum(weights)
        print(f"pooled (precision-weighted) Δpp: {pooled:+.1f}  "
              f"(>0 means DCI helps in this direction)")


def _logistic(title, rows):
    """P(correct) ~ lambda_sum + DCI. Reports DCI LRT p-value."""
    X = np.column_stack([
        np.ones(len(rows)),
        np.array([r["lam"] for r in rows]),
        np.array([r["dci"] for r in rows]),
    ])
    y = np.array([1 if r["correct"] else 0 for r in rows], dtype=float)

    beta_full, ll_full, cov = _logistic_fit(X, y)
    beta_red, ll_red, _ = _logistic_fit(X[:, :2], y)

    chi2 = 2.0 * (ll_full - ll_red)
    p_lrt = _chi2_sf(max(0.0, chi2))
    se = math.sqrt(cov[2, 2])
    z = beta_full[2] / se
    p_wald = _chi2_sf(z * z)

    print(f"\n{title}")
    print(f"logit(correct) = b0 + b1*lambda_sum + b2*DCI   (n={len(rows)})")
    print(f"  b0 (intercept)  = {beta_full[0]:+.3f}")
    print(f"  b1 (lambda_sum) = {beta_full[1]:+.3f}")
    print(f"  b2 (DCI)        = {beta_full[2]:+.3f}  se={se:.3f}")
    print(f"  LRT chi2(1) = {chi2:.2f}  p = {p_lrt:.3g}     (DCI adds info above lambda_sum?)")
    print(f"  Wald p      = {p_wald:.3g}")
    direction = "higher" if beta_full[2] > 0 else "lower"
    print(f"  interpretation: higher DCI -> {direction} P(correct)")
    return p_lrt


def _correlation(title, rows):
    if len(rows) < 3:
        return
    d = np.array([r["dci"] for r in rows])
    l = np.array([r["lam"] for r in rows])
    r = float(np.corrcoef(d, l)[0, 1])
    print(f"\n{title}: corr(DCI, lambda_sum) = {r:+.3f}  "
          f"(high |r| = DCI partly restates lambda_sum)")


# ── main ─────────────────────────────────────────────────────────────────────

def main():
    rows, ts_index, st_index, h2h_index, ls_by_season, ls_any = fetch_data()
    cov = defaultdict(int)

    built = []
    for r in rows:
        lam = _LAM_RE.search(r["reasoning"] or "")
        if lam is None:
            cov["no_lam"] += 1
            continue
        if not r["season"]:
            cov["no_season"] += 1
            continue
        inputs = build_inputs(r, ts_index, st_index, h2h_index, ls_by_season, ls_any, cov)
        dci = compute_dci(**inputs)
        line = _line(r["sel"])
        direction = "Over" if r["sel"].startswith("Over") else "Under"
        flipped = bool(_FLIP_RE.search(r["reasoning"] or ""))
        built.append({
            "dci": dci.score,
            "n_comp": dci.n_components,
            "lam": float(lam.group(1)),
            "correct": bool(r["correct"]),
            "league": r["league"],
            "direction": direction,
            "virtual": False,
            "flipped": flipped,
        })

        # Reconstruct pre-flip Over picks (DCI hard flip Over->Under at >=0.65).
        if direction == "Under" and flipped and line is not None:
            total = (r["hs"] or 0) + (r["away_s"] or 0)
            built.append({
                "dci": dci.score,
                "n_comp": dci.n_components,
                "lam": float(lam.group(1)),
                "correct": total > line,
                "league": r["league"],
                "direction": "Over",
                "virtual": True,
                "flipped": True,
            })

    print(f"[build] {len(built)} rows; coverage: no_lam={cov['no_lam']} "
          f"no_season={cov['no_season']} ts_rows={cov['ts_rows']} "
          f"ts_before={cov['ts_before']} ts_after={cov['ts_after']} "
          f"st_rows={cov['st_rows']} st_before={cov['st_before']} "
          f"h2h_rows={cov['h2h_rows']}")

    active = [r for r in built if r["n_comp"] >= 2]
    print(f"[filter] n_components >= 2 (production `_dci_active`): "
          f"{len(active)}/{len(built)} kept; dropped {len(built) - len(active)}")

    over_surv = [r for r in active if r["direction"] == "Over" and not r["virtual"]]
    over_full = [r for r in active if r["direction"] == "Over"]
    under_all = [r for r in active if r["direction"] == "Under"]
    n_flip = len(over_full) - len(over_surv)

    print(f"[sets] over_survivors={len(over_surv)}  over_full(incl {n_flip} DCI-flips)="
          f"{len(over_full)}  under_all={len(under_all)}")

    # Continuity tables (as-of corrected versions of the old script output)
    _bucket_table("=== Over: DCI bucket (as-of, survivors only) ===", over_surv)
    _bucket_table(f"=== Over: DCI bucket (as-of, incl. {n_flip} DCI-flips) ===", over_full)
    _bucket_table("=== Under: DCI bucket (as-of) ===", under_all)

    # Production thresholds
    _threshold_table("=== Over: production thresholds (survivors) ===", over_surv)
    _threshold_table(f"=== Over: production thresholds (incl. {n_flip} DCI-flips) ===", over_full)
    _threshold_table("=== Under: production thresholds ===", under_all)

    # Binary split at 0.55 (old script's headline metric, now as-of)
    _binary_split("=== Over: split at DCI=0.55 (as-of, survivors) ===", over_surv)
    _binary_split(f"=== Over: split at DCI=0.55 (as-of, incl. {n_flip} DCI-flips) ===", over_full)
    _binary_split("=== Under: split at DCI=0.55 (as-of) ===", under_all)

    # Confound check
    _correlation("confound (Over, full)", over_full)
    _correlation("confound (Under, all)", under_all)

    # Marginal tests: DCI vs lambda_sum
    _stratified("=== Over: marginal — DCI within lambda_sum strata (full) ===", over_full)
    _stratified("=== Under: marginal — DCI within lambda_sum strata ===", under_all)
    _logistic("=== Over: logistic P(correct) ~ lambda_sum + DCI (full) ===", over_full)
    _logistic("=== Over: logistic P(correct) ~ lambda_sum + DCI (survivors) ===", over_surv)
    _logistic("=== Under: logistic P(correct) ~ lambda_sum + DCI ===", under_all)

    # Verdict
    print("\n=== VERDICT ===")
    print("Production claims to check:")
    print("  - 'Over 40.9% at DCI>=0.55, 28.6% at DCI>=0.75' (flip rationale)")
    print("  - 'Under 72.7% at DCI>=0.55, 78.3% at DCI>=0.75' (UnderBoost rationale)")
    print("Marginal test above tells whether these hold AFTER controlling for lambda_sum")


if __name__ == "__main__":
    main()
