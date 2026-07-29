"""
Harness #9 — evaluasi 4 shadow-variant player-module × 6 metrik (follow-up #6).

Dibangun SEKARANG (sebelum snapshot numpuk) supaya data forward yg terkumpul LANGSUNG
siap dievaluasi. Tiap PlayerModuleSnapshot menyimpan base_lambda (post-DC, PRE player
module) + shadow_variants → harness terapkan multiplier tiap varian ke base λ, bandingkan
prediksi gol vs hasil aktual.

Varian: team_only (mult=1.0), missing_only, lineup_delta, lineup_delta_no_form,
full_player_module. `lineup_delta_no_form` (2026-07-29) = lineup_delta TANPA
komponen form match-log → selisihnya vs `lineup_delta` MENGISOLASI efek form.
Varian ini hanya ada di snapshot pasca-2026-07-29; tiap varian dievaluasi pada
subset yang benar-benar MEMUATNYA (n per varian dilaporkan), bukan di-default
1.0 — kalau di-default, snapshot lama akan menyamar sebagai team_only dan
metrik varian baru jadi omong kosong.
Metrik (lower-better kecuali corr & acc): MAE_goals, RMSE_goals, Poisson_logloss, bias,
corr(pred,actual), 1x2_accuracy.

LEAK-GUARD harness: hanya snapshot dgn computed_at <= kickoff (Match.match_date) dipakai —
player_stats_as_of harus <= kickoff_time (snapshot dibuat pra-kickoff saat produksi).

Run:  PYTHONPATH=. venv/bin/python harness_player_module.py
"""
import json
import math
import logging
import numpy as np

logging.disable(logging.INFO)

from backend.models.database import SessionLocal, Match, PlayerModuleSnapshot

_VARIANTS = ["team_only", "missing_only", "lineup_delta", "lineup_delta_no_form",
             "full_player_module"]
_MIN_N = 50          # ambang n layak (di bawah ini: indikatif, jangan dipakai produksi)


def _poisson_1x2(lh, la, kmax=10):
    """P(home win), P(draw), P(away win) dari dua λ Poisson independen."""
    ph = [math.exp(-lh) * lh**k / math.factorial(k) for k in range(kmax + 1)]
    pa = [math.exp(-la) * la**k / math.factorial(k) for k in range(kmax + 1)]
    pH = pD = pA = 0.0
    for i in range(kmax + 1):
        for j in range(kmax + 1):
            p = ph[i] * pa[j]
            if i > j:
                pH += p
            elif i == j:
                pD += p
            else:
                pA += p
    return pH, pD, pA


def _poisson_logloss(lam, k):
    lam = max(lam, 1e-6)
    return lam - k * math.log(lam) + math.lgamma(k + 1)


def collect():
    db = SessionLocal()
    rows = (db.query(PlayerModuleSnapshot, Match)
            .join(Match, Match.id == PlayerModuleSnapshot.match_id)
            .filter(Match.status == "finished",
                    Match.home_score.isnot(None), Match.away_score.isnot(None))
            .all())
    recs = []
    n_no_base = n_leak = 0
    for snap, m in rows:
        try:
            pm = json.loads(snap.report_json)
        except Exception:
            continue
        base = pm.get("base_lambda") or {}
        bh, ba = base.get("home"), base.get("away")
        if bh is None or ba is None:
            n_no_base += 1          # snapshot pra-perubahan (tak ada base λ) — skip
            continue
        # leak-guard: snapshot harus dibuat <= kickoff
        if snap.computed_at and m.match_date and snap.computed_at > m.match_date:
            n_leak += 1
            continue
        sv = pm.get("shadow_variants") or {}
        if "home" not in sv or "away" not in sv:
            continue
        recs.append({
            "base_h": float(bh), "base_a": float(ba),
            "gh": float(m.home_score), "ga": float(m.away_score),
            "mult_h": sv["home"], "mult_a": sv["away"],
        })
    return recs, n_no_base, n_leak


def _rows_with(recs, v):
    """Hanya snapshot yang BENAR-BENAR memuat varian ini di kedua sisi.

    Jangan pakai `.get(v, 1.0)`: varian yang baru ada sejak 2026-07-29 akan
    dinilai 1.0 di seluruh snapshot lama → menyamar jadi team_only.
    """
    return [r for r in recs if v in (r["mult_h"] or {}) and v in (r["mult_a"] or {})]


def evaluate(recs):
    out = {}
    for v in _VARIANTS:
        rows = _rows_with(recs, v)
        if not rows:
            out[v] = None               # belum ada snapshot yang memuat varian ini
            continue
        preds, actuals = [], []         # goal-level (2 sampel/match)
        ll = 0.0
        hit = 0                          # 1x2
        for r in rows:
            lh = r["base_h"] * r["mult_h"][v]
            la = r["base_a"] * r["mult_a"][v]
            preds += [lh, la]; actuals += [r["gh"], r["ga"]]
            ll += _poisson_logloss(lh, int(r["gh"])) + _poisson_logloss(la, int(r["ga"]))
            pH, pD, pA = _poisson_1x2(lh, la)
            pred_out = max((pH, "H"), (pD, "D"), (pA, "A"))[1]
            act_out = "H" if r["gh"] > r["ga"] else ("A" if r["ga"] > r["gh"] else "D")
            hit += (pred_out == act_out)
        p = np.array(preds); a = np.array(actuals)
        n_goal = len(p); n_match = len(rows)
        out[v] = {
            "n_match": n_match,
            "MAE_goals": round(float(np.mean(np.abs(p - a))), 4),
            "RMSE_goals": round(float(np.sqrt(np.mean((p - a) ** 2))), 4),
            "Poisson_logloss": round(ll / n_goal, 4),
            "bias": round(float(np.mean(p - a)), 4),
            "corr": round(float(np.corrcoef(p, a)[0, 1]), 4) if n_goal > 2 and p.std() > 0 else float("nan"),
            "acc_1x2": round(hit / n_match, 4),
        }
    return out


def main():
    recs, n_no_base, n_leak = collect()
    n = len(recs)
    print(f"Snapshot dipakai: n={n}  (skip: {n_no_base} tanpa base_λ pra-perubahan, "
          f"{n_leak} leak computed_at>kickoff)")
    if n == 0:
        print("\n⚠️  Belum ada snapshot ber-base_λ. Harness SIAP — jalankan prediksi "
              "(persist=true) di match upcoming; setelah selesai, harness ini langsung evaluasi.")
        return
    if n < _MIN_N:
        print(f"⚠️  n={n} < {_MIN_N} → indikatif saja, underpowered. JANGAN dipakai pilih varian produksi.")

    res = evaluate(recs)
    metrics = ["MAE_goals", "RMSE_goals", "Poisson_logloss", "bias", "corr", "acc_1x2"]
    print(f"\n{'varian':22}{'n':>6}" + "".join(f"{m:>16}" for m in metrics))
    for v in _VARIANTS:
        if res[v] is None:
            print(f"{v:22}{'-':>6}   (belum ada snapshot yang memuat varian ini)")
            continue
        print(f"{v:22}{res[v]['n_match']:>6}" + "".join(f"{res[v][m]:>16}" for m in metrics))

    def _compare(label, a_key, b_key):
        """Bandingkan dua varian HANYA di snapshot yang memuat KEDUANYA (berpasangan)."""
        paired = [r for r in recs
                  if a_key in r["mult_h"] and b_key in r["mult_h"]
                  and a_key in r["mult_a"] and b_key in r["mult_a"]]
        if not paired:
            print(f"\n>>> {label}: belum ada snapshot berpasangan.")
            return
        res_p = evaluate(paired)
        a_res, b_res = res_p[a_key], res_p[b_key]
        print(f"\n>>> {label} (n berpasangan={len(paired)}):")
        for m, better_low in (("MAE_goals", True), ("Poisson_logloss", True), ("acc_1x2", False)):
            d = a_res[m] - b_res[m]
            improved = (d < 0) if better_low else (d > 0)
            print(f"    {m:18} Δ={d:+.4f}  {'MEMBAIK' if improved else 'memburuk/sama'}")

    _compare("full_player_module vs team_only", "full_player_module", "team_only")
    # isolasi efek form match-log (2026-07-29): satu-satunya beda antar kedua varian ini
    _compare("lineup_delta vs lineup_delta_no_form  [= efek FORM]",
             "lineup_delta", "lineup_delta_no_form")
    print("\n(Catatan: butuh n≫50 + bucket edge utk klaim net-positif; ini infra eval, "
          "bukan keputusan. Varian terbaik dipilih saat korpus forward cukup.)")

    json.dump({"n": n, "results": res}, open("player_module_harness_results.json", "w"), indent=1)
    print("→ player_module_harness_results.json")


if __name__ == "__main__":
    main()
