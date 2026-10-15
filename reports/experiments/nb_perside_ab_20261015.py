"""A/B fix 'komponen NB per sisi' pada korpus PIT-safe (281/301).

Arm: legacy (NB hanya bila KEDUA sisi overdispersed) vs fixed (per sisi).
Varians & λ dibekukan dari payload; yang berubah hanya jalur komponen NB.
Kontrol: recompute-legacy harus mereproduksi distribusi beku (snapshot dibuat
oleh kode lama) — kalau tidak, angka A/B dilaporkan dengan catatan itu.
"""
import importlib.util
import math
import sys
from pathlib import Path

# reuse builder + kohort dari runner saya
spec = importlib.util.spec_from_file_location(
    "runner", "reports/experiments/nb_dispersion_candidate_20261015.py")
runner = importlib.util.module_from_spec(spec)
sys.modules["runner"] = runner
spec.loader.exec_module(runner)

import backend.core.math.ensemble as ens  # noqa: E402
from backend.core.math.ensemble import _compute_ensemble_markets  # noqa: E402

raw, eligible, primary = runner.build_rows()
secondary = eligible


def dist_metrics(dist, total, btts):
    d = {int(k): float(v) for k, v in dist.items()}
    tot = sum(d.values())
    d = {k: v / tot for k, v in d.items()}
    mean = sum(g * p for g, p in d.items())
    var = sum((g - mean) ** 2 * p for g, p in d.items())
    ll = -math.log(max(1e-12, d.get(total, 0.0)))
    br = sum((p - (1.0 if g == total else 0.0)) ** 2 for g, p in d.items())
    return ll, br, mean, var


def run(rows, legacy):
    ens.NB_COMPONENT_ALL_OR_NOTHING = legacy
    out = []
    for r in rows:
        m = _compute_ensemble_markets(r["lh"], r["la"], r["vh"], r["va"], is_cup=r["is_cup"],
                                      is_nt=r["is_nt"], n_matches=r["n"], match_league=r["league"])
        ll, br, mean, var = dist_metrics(m["total_distribution"], r["total"], r["btts"])
        out.append({"ll": ll, "br": br, "mean": mean, "var": var, "model": m["model_used"],
                    "dist": m["total_distribution"], "btts": float(m["p_btts"]["yes"]) / 100.0})
    ens.NB_COMPONENT_ALL_OR_NOTHING = False
    return out


def compare(rows, label):
    legacy = run(rows, True)
    fixed = run(rows, False)
    n = len(rows)
    dll = sum(f["ll"] - l["ll"] for f, l in zip(fixed, legacy)) / n
    dbr = sum(f["br"] - l["br"] for f, l in zip(fixed, legacy)) / n
    dbt = sum((f["btts"] - rows[i]["btts"]) ** 2 - (l["btts"] - rows[i]["btts"]) ** 2
              for i, (f, l) in enumerate(zip(fixed, legacy))) / n
    changed = sum(1 for f, l in zip(fixed, legacy) if abs(f["ll"] - l["ll"]) > 1e-12)
    hybrid = sum(1 for f in fixed if "hybrid" in f["model"])
    # kontrol: recompute-legacy vs distribusi beku
    drift = 0.0
    for i, r in enumerate(rows):
        frozen = {int(k): float(v) for k, v in r["frozen_distribution"].items()}
        recomputed = {int(k): float(v) for k, v in legacy[i]["dist"].items()}
        keys = set(frozen) | set(recomputed)
        drift += max(abs(frozen.get(k, 0.0) - recomputed.get(k, 0.0)) for k in keys)
    print(f"\n{label}: n={n}")
    print(f"  baris yang berubah (fix vs legacy): {changed}  | jadi hybrid: {hybrid}")
    print(f"  Δlogloss = {dll:+.5f}   ΔBrier = {dbr:+.5f}   ΔBTTS-Brier = {dbt:+.5f}")
    mv_l = sum(l["var"] for l in legacy) / n
    mv_f = sum(f["var"] for f in fixed) / n
    print(f"  var(distribusi) rata2: legacy={mv_l:.4f} → fixed={mv_f:.4f} "
          f"({(mv_f / mv_l - 1) * 100:+.2f}%)")
    print(f"  kontrol drift legacy-vs-frozen (max abs per baris, rata2) = {drift / n:.6f}")
    # maunya: seberapa sering fix MENANG
    wins = sum(1 for f, l in zip(fixed, legacy) if f["ll"] < l["ll"] - 1e-12)
    loses = sum(1 for f, l in zip(fixed, legacy) if f["ll"] > l["ll"] + 1e-12)
    print(f"  baris menang/kalah (log-loss): {wins} menang / {loses} kalah")


compare(primary, "PRIMER")
compare(secondary, "SEKUNDER")
