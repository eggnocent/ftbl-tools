"""
Fase 2 (kalibrasi Player Module v3) — forward eval per varian, PAIRED.

Sumber: pm_corpus.json source_a (snapshot produksi: base_lambda post-DC pre-module +
shadow_variants per sisi). Untuk tiap match, hitung ensemble p1x2/OU2.5/BTTS di 5 kondisi:
  shadow(1.0) | team_only | missing_only | lineup_delta | full
Multiplier di-apply PRODUCTION-FAITHFUL: hanya sisi ber-status ACTIVE (aturan 8f),
cap ±PLAYER_MODULE_CAP (0.05). Metrik gate-independent (murni kualitas λ):
3-way log-loss + Brier (1x2), binary log-loss OU 2.5 & BTTS.
Inferensi: paired bootstrap CI95 pada Δ per match (Δ = varian − shadow; Δ<0 = varian
lebih baik). Helper logloss/bootstrap mengikuti ablation_pit.py.

── DECISION RULE (PRE-REGISTERED — ditulis sebelum melihat hasil) ──────────────
Headline: Δ ll_1x2 (full vs shadow), korpus pit_clean.
  CI95 seluruhnya < 0  → modul membantu → lanjut kalibrasi GLM (Fase 3) & keep mode full.
  CI95 menyilang 0     → inconclusive → PLAYER_MODULE_MODE tetap full (capped; harm belum
                         terbukti), akumulasi terus, re-test di n≥500 team-obs.
  CI95 seluruhnya > 0  → modul merugikan → set PLAYER_MODULE_MODE=shadow (rollback).
Sekunder: bila missing_only mengalahkan full (Δ CI lebih rendah & <0), missing_only jadi
kandidat mode produksi. n kecil → laporan WAJIB menyertakan n; jangan over-claim.

Run: PYTHONPATH=. venv/bin/python -u pm_forward_eval.py
"""
import json
import math
import random
from collections import defaultdict

from backend.core.math.ensemble import _compute_ensemble_markets

_EPS = 1e-6
_CAP = 0.05
_VARIANTS = ("team_only", "missing_only", "lineup_delta", "full_player_module")
_NT_HINTS = ("world cup", "friendl", "nations league", "qualifiers", "euro", "copa",
             "cup of nations", "asian cup")


def _logloss_binary(p, y):
    p = min(1 - _EPS, max(_EPS, p))
    return -(math.log(p) if y else math.log(1 - p))


def paired_bootstrap(deltas, n_boot=4000, seed=42):
    if not deltas:
        return (None, None, None)
    rng = random.Random(seed)
    n = len(deltas)
    means = sorted(sum(deltas[rng.randrange(n)] for _ in range(n)) / n
                   for _ in range(n_boot))
    return (round(sum(deltas) / n, 4),
            round(means[int(0.025 * n_boot)], 4),
            round(means[int(0.975 * n_boot)], 4))


def _metrics(lam_h, lam_a, league, hs, as_):
    is_nt = any(h in (league or "").lower() for h in _NT_HINTS)
    r = _compute_ensemble_markets(lam_h, lam_a, is_nt=is_nt, match_league=league)
    p1 = r["p1x2"]
    ph, pd, pa = (max(_EPS, p1[k] / 100.0) for k in ("home", "draw", "away"))
    s = ph + pd + pa
    pv = [ph / s, pd / s, pa / s]
    act = 0 if hs > as_ else (1 if hs == as_ else 2)
    return {
        "ll_1x2": -math.log(min(1 - _EPS, max(_EPS, pv[act]))),
        "brier": sum((pv[i] - (1 if i == act else 0)) ** 2 for i in range(3)),
        "ll_ou": _logloss_binary(r["ou_table"]["2.5"] / 100.0, 1 if hs + as_ > 2.5 else 0),
        "ll_btts": _logloss_binary(r["p_btts"]["yes"] / 100.0, 1 if hs > 0 and as_ > 0 else 0),
    }


def _mult(row, variant):
    """Multiplier production-faithful: hanya ACTIVE yang inject; cap ±_CAP."""
    if row["status"] != "ACTIVE":
        return 1.0
    v = (row.get("variants") or {}).get(variant)
    if v is None:
        return 1.0
    return max(1 - _CAP, min(1 + _CAP, float(v)))


def main():
    corpus = json.load(open("pm_corpus.json"))
    by_match = defaultdict(dict)
    for r in corpus["source_a"]:
        by_match[r["match_id"]][r["side"]] = r

    # per match × kondisi → metrik
    results = {}   # cond → list[(match_id, pit_clean, metrics)]
    n_used = 0
    for mid, sides in by_match.items():
        if "home" not in sides or "away" not in sides:
            continue
        h, a = sides["home"], sides["away"]
        if h["base_lambda"] is None or a["base_lambda"] is None:
            continue
        # gol aktual: goals row home = skor home, dst.
        hs, as_ = h["goals"], a["goals"]
        n_used += 1
        conds = {"shadow": (1.0, 1.0)}
        for v in _VARIANTS:
            conds[v] = (_mult(h, v), _mult(a, v))
        for cond, (mh, ma) in conds.items():
            m = _metrics(h["base_lambda"] * mh, a["base_lambda"] * ma,
                         h["league"], hs, as_)
            results.setdefault(cond, []).append((mid, h["pit_clean"], m))

    # paired Δ vs shadow
    report = {"n_matches": n_used, "decision_rule": "lihat docstring (pre-registered)",
              "conditions": {}}
    shadow = {mid: m for mid, _, m in results["shadow"]}
    strata = {"all": lambda pc: True, "pit_clean": lambda pc: pc}
    print(f"n_matches = {n_used} "
          f"(pit_clean = {sum(1 for _, pc, _ in results['shadow'] if pc)})\n")
    header = f"{'kondisi':22s} {'stratum':10s} {'metric':8s} {'Δmean':>8s} {'CI95':>20s}  sig"
    print(header); print("-" * len(header))
    for cond in _VARIANTS:
        report["conditions"][cond] = {}
        for stname, want in strata.items():
            rows = [(mid, pc, m) for mid, pc, m in results[cond] if want(pc)]
            entry = {}
            for met in ("ll_1x2", "brier", "ll_ou", "ll_btts"):
                deltas = [m[met] - shadow[mid][met] for mid, _, m in rows]
                mean, lo, hi = paired_bootstrap(deltas)
                sig = "-" if mean is None else \
                    ("BAIK" if hi < 0 else ("BURUK" if lo > 0 else "inconclusive"))
                entry[met] = {"n": len(deltas), "delta_mean": mean,
                              "ci95": [lo, hi], "verdict": sig}
                print(f"{cond:22s} {stname:10s} {met:8s} "
                      f"{mean if mean is not None else float('nan'):>8.4f} "
                      f"[{lo:>8.4f},{hi:>8.4f}]  {sig}")
            report["conditions"][cond][stname] = entry
        print()

    # keputusan headline
    head = report["conditions"]["full_player_module"]["pit_clean"]["ll_1x2"]
    verdict = head["verdict"]
    decision = {"BAIK": "KEEP mode=full → lanjut Fase 3 (kalibrasi GLM)",
                "BURUK": "ROLLBACK → set PLAYER_MODULE_MODE=shadow",
                "inconclusive": "INCONCLUSIVE → mode full tetap (capped), akumulasi, "
                                "re-test n≥500 team-obs",
                "-": "n=0 — tidak bisa memutuskan"}[verdict]
    report["headline"] = {"metric": "ll_1x2 full vs shadow (pit_clean)", **head,
                          "decision": decision}
    print(f"HEADLINE (pre-registered): Δll_1x2 full vs shadow, pit_clean, "
          f"n={head['n']}: {head['delta_mean']} CI{head['ci95']} → {verdict}")
    print(f"KEPUTUSAN: {decision}")

    with open("pm_forward_eval_results.json", "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print("\n→ pm_forward_eval_results.json")


if __name__ == "__main__":
    main()
