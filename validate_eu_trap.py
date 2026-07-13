"""
Validate EU±1 push-trap hypothesis on historical AccuracyLog.

Method: pull all evaluated EU±1 picks, parse their reasoning to extract λ_home/λ_away
(stored in 1x2 prediction reasoning), compute P(margin=1 against) via Poisson, bucket
by trap probability, compare accuracy.

Hypothesis: EU+1 picks with high P(margin=1) have lower accuracy AND a meaningful
fraction of losses are exact-margin-1 (which would PUSH in AH+1).
"""
import sqlite3
import re
import math
from collections import defaultdict


def poisson_pmf(k, lam):
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def p_margin_1(lam_h, lam_a):
    """Returns (p_home_by_1, p_away_by_1)."""
    p_h = sum(poisson_pmf(j + 1, lam_h) * poisson_pmf(j, lam_a) for j in range(7))
    p_a = sum(poisson_pmf(j, lam_h) * poisson_pmf(j + 1, lam_a) for j in range(7))
    return p_h, p_a


def main():
    conn = sqlite3.connect("football.db")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # Get EU±1 picks + 1x2 reasoning (which contains lambdas) + outcome
    cur.execute("""
        SELECT
            p_eu.id           AS pid,
            p_eu.match_id     AS mid,
            p_eu.prediction_value AS sel,
            p_eu.confidence   AS conf,
            p_eu.reasoning    AS eu_reason,
            a.was_correct     AS correct,
            m.home_score      AS hs,
            m.away_score      AS as_,
            m.league          AS league,
            (SELECT reasoning FROM predictions
             WHERE match_id = p_eu.match_id AND prediction_type='1x2'
             ORDER BY id DESC LIMIT 1) AS reason_1x2,
            (SELECT reasoning FROM predictions
             WHERE match_id = p_eu.match_id AND prediction_type='over_under'
             ORDER BY id DESC LIMIT 1) AS reason_ou
        FROM predictions p_eu
        JOIN accuracy_log a ON a.prediction_id = p_eu.id
        JOIN matches      m ON m.id = p_eu.match_id
        WHERE p_eu.prediction_type = 'eu_handicap'
          AND (p_eu.prediction_value = 'Home +1' OR p_eu.prediction_value = 'Away +1')
          AND a.was_correct IS NOT NULL
          AND m.status = 'finished'
    """)
    rows = [dict(r) for r in cur.fetchall()]
    print(f"[load] {len(rows)} EU±1 evaluated picks")
    conn.close()

    # Extract lambdas from 1x2 reasoning (looks for "λ_h=X.XX λ_a=Y.YY" or similar)
    # Patterns vary; try multiple. EU reason has format
    # "EU line +1 model=XX.X% vs implied=YY.Y% → edge=±Z.Z%". Lambdas come from 1x2 reason.
    # Actually the lambdas usually appear in format different per market. Let's try:
    lam_sum_re = re.compile(r"λ_sum\s*=\s*(\d+\.\d+)")
    lam_gap_re = re.compile(r"λ_gap\s*=\s*(\d+\.\d+)")

    parsed = []
    skipped = 0
    for r in rows:
        ou_text = r.get("reason_ou") or ""
        x_text = r.get("reason_1x2") or ""
        m_sum = lam_sum_re.search(ou_text)
        m_gap = lam_gap_re.search(x_text)
        if not m_sum or not m_gap:
            skipped += 1
            continue
        lam_sum = float(m_sum.group(1))
        lam_gap = float(m_gap.group(1))
        # Recover individual lambdas: lam_sum = h+a, lam_gap = |h-a|
        # Use 1x2 probabilities to determine which side is higher
        # If Poisson Home% > Away% → home is stronger → lam_h > lam_a
        ph_match = re.search(r"Home=(\d+\.\d+)%.*?Away=(\d+\.\d+)%", x_text)
        if ph_match and float(ph_match.group(1)) >= float(ph_match.group(2)):
            lam_h = (lam_sum + lam_gap) / 2
            lam_a = (lam_sum - lam_gap) / 2
        else:
            lam_h = (lam_sum - lam_gap) / 2
            lam_a = (lam_sum + lam_gap) / 2
        if lam_h <= 0 or lam_a <= 0 or lam_h > 5 or lam_a > 5:
            skipped += 1
            continue
        p_h_by_1, p_a_by_1 = p_margin_1(lam_h, lam_a)
        side = "Home" if r["sel"] == "Home +1" else "Away"
        trap_prob = p_a_by_1 if side == "Home" else p_h_by_1
        # Identify if loss was exact margin 1
        actual_margin = (r["hs"] or 0) - (r["as_"] or 0)
        is_push_loss = (
            (not r["correct"]) and
            ((side == "Home" and actual_margin == -1) or
             (side == "Away" and actual_margin == 1))
        )
        parsed.append({
            "side": side,
            "trap_prob": trap_prob,
            "correct": bool(r["correct"]),
            "is_push_loss": is_push_loss,
            "league": r["league"],
            "actual": f"{r['hs']}-{r['as_']}",
        })

    print(f"[parse] {len(parsed)} parsed, {skipped} skipped (no lambda)")
    print()

    # Bucket by trap probability
    def bucket(p):
        if p < 0.18: return "<18%"
        if p < 0.22: return "18-22%"
        if p < 0.26: return "22-26%"
        if p < 0.30: return "26-30%"
        return "30%+"

    by_bucket = defaultdict(lambda: [0, 0, 0])  # [n, wins, push_losses]
    for p in parsed:
        b = bucket(p["trap_prob"])
        by_bucket[b][0] += 1
        if p["correct"]:
            by_bucket[b][1] += 1
        if p["is_push_loss"]:
            by_bucket[b][2] += 1

    print("=== EU±1 accuracy by trap probability bucket ===")
    print(f"{'Bucket':<10} {'n':>6} {'wins':>6} {'acc%':>7} {'push_losses':>12} {'%_of_losses':>13}")
    for b in ["<18%", "18-22%", "22-26%", "26-30%", "30%+"]:
        n, w, pl = by_bucket[b]
        if n == 0: continue
        losses = n - w
        push_pct = 100 * pl / losses if losses > 0 else 0
        print(f"{b:<10} {n:>6} {w:>6} {100*w/n:>6.1f}% {pl:>12} {push_pct:>12.1f}%")

    # Overall
    total = len(parsed)
    wins = sum(1 for p in parsed if p["correct"])
    losses = total - wins
    push_losses = sum(1 for p in parsed if p["is_push_loss"])
    print()
    print(f"=== Overall ===")
    print(f"Total: {total}, Wins: {wins} ({100*wins/total:.1f}%), Losses: {losses}")
    print(f"Push-margin-1 losses: {push_losses} ({100*push_losses/losses:.1f}% of losses)")
    print(f"If EU+1 → AH+1 redirect on push, recovered EV:")
    print(f"  PUSH (refund full stake instead of full loss) on {push_losses}/{losses} losses")
    print(f"  → {push_losses} unit recovered = +{push_losses} units of stake")

    # Threshold cutoff analysis
    print()
    print("=== Threshold cutoff analysis (penalize trap_prob ≥ T) ===")
    for T in [0.18, 0.20, 0.22, 0.24, 0.26]:
        triggered = [p for p in parsed if p["trap_prob"] >= T]
        if not triggered: continue
        t_wins = sum(1 for p in triggered if p["correct"])
        t_pushes = sum(1 for p in triggered if p["is_push_loss"])
        n_below = total - len(triggered)
        below_acc = sum(1 for p in parsed if p["trap_prob"] < T and p["correct"]) / max(n_below, 1)
        print(f"T={T:.2f}: trigger n={len(triggered):>4} acc={100*t_wins/len(triggered):.1f}% "
              f"push-losses={t_pushes:>3} | below n={n_below:>4} acc={100*below_acc:.1f}%")


if __name__ == "__main__":
    main()
