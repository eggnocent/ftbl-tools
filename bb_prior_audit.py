"""
Phase 1: BB Priors Re-calibration Audit.
Queries DB for all finished matches with best_bet, evaluates correctness,
computes per-selection accuracy with Wilson CI.

Usage: venv/bin/python -u bb_prior_audit.py

⚠ POPULASI — BACA SEBELUM MEMAKAI ANGKANYA UNTUK MENYETEL APA PUN ⚠
Skrip ini mengukur **BB-only**: hanya prediksi yang JADI `Match.best_bet`, yaitu
subset yang sudah MEMENANGKAN argmax `_bb_scores`. Itu populasi yang benar untuk
pertanyaan "seberapa bagus best-bet yang KITA KELUARKAN?" — dan itu memang tujuan
skrip ini.

Ia BUKAN populasi yang benar untuk menyetel `_AH_PRIOR` atau gate hard-exclusion
di `market_service`. Keduanya berjalan atas KANDIDAT, sebelum argmax; memakai
angka BB-only untuk itu berarti mengkondisikan pada hasil dari keputusan yang
justru mau diinformasikan — bias seleksi, dan arahnya SELALU optimistis.

Terukur 2026-08-07, dan kesalahan ini benar-benar sempat ter-commit:
    Away -0.25   BB-only 63,8% (n=135)   vs   populasi penuh 53,1% (n=736)
Selisih 10,7pp itu cukup untuk membalik keputusan exclusion di ambang 55%.

Untuk menyetel prior/gate, ukur SEMUA prediksi AH ber-`accuracy_log` (basis yang
dirujuk komentar `_AH_PRIOR`: "full AccuracyLog audit"), pakai
`backend.core.ah_settlement` untuk settlement granularnya.
"""
import json
import math
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(__file__))
from dotenv import load_dotenv
load_dotenv()

from sqlalchemy import exists

from backend.models.database import SessionLocal, Match, Prediction
from backend.core.ah_settlement import settle_ah, parse_selection, effective_rate


# ── Evaluation (mirrors prediction_service._evaluate_prediction) ──

def eval_ou(selection: str, hs: int, as_: int) -> bool | None:
    parts = selection.split()
    if len(parts) != 2:
        return None
    direction, line = parts[0], float(parts[1])
    total = hs + as_
    if direction == "Over":
        return total > line
    elif direction == "Under":
        return total < line
    return None


def eval_ah(selection: str, hs: int, as_: int) -> bool | None:
    """Verdict KASAR AH (kontrak `bool | None`, sama dengan AccuracyLog).

    Dulu fungsi ini adalah SALINAN VERBATIM cabang AH di
    `PredictionService._evaluate_prediction` — dua sumber kebenaran untuk satu
    aturan settlement, bebas menyimpang diam-diam. Sekarang keduanya diturunkan
    dari `backend.core.ah_settlement`, yang test-nya menuntut hasil kasarnya
    identik dengan evaluator produksi di seluruh sweep (side × garis × skor).

    Untuk FITTING PRIOR jangan pakai fungsi ini — pakai `settle_ah()` langsung
    dan hitung stake-weighted rate; memanggil yang ini membuang informasi
    half-win/half-loss yang justru jadi alasan modul itu ada.
    """
    parsed = parse_selection(selection)
    if not parsed:
        return None
    side, line = parsed
    s = settle_ah(side, line, hs, as_)
    return s.as_bool() if s else None


def eval_btts(selection: str, hs: int, as_: int) -> bool | None:
    btts_actual = hs > 0 and as_ > 0
    if selection == "Yes":
        return btts_actual
    elif selection == "No":
        return not btts_actual
    return None


def eval_eu(selection: str, hs: int, as_: int) -> bool | None:
    parts = selection.split()
    if len(parts) != 2:
        return None
    side, line = parts[0], float(parts[1])
    if side not in ("Home", "Away"):
        return None
    adj_diff = (hs + line) - as_ if side == "Home" else (as_ + line) - hs
    return adj_diff > 0


def eval_1x2(selection: str, hs: int, as_: int) -> bool | None:
    actual = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
    return selection == actual


EVALUATORS = {
    "over_under": eval_ou,
    "asian_handicap": eval_ah,
    "btts": eval_btts,
    "eu_handicap": eval_eu,
    "1x2": eval_1x2,
}


def wilson_ci(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / d
    return (max(0, centre - spread), min(1, centre + spread))


def _stake_rate(rows):
    """Σwon_stake / Σrisked_stake → (rate, won, risked).

    Ini ukuran yang layak jadi PRIOR: peluang satu unit stake BERISIKO berakhir
    menang. Untuk market biner ia identik dengan hit-rate (risked selalu 1), jadi
    memakainya tidak mengistimewakan AH — ia cuma berhenti menghitung separuh
    stake yang di-refund seolah taruhan penuh.

    CATATAN: Wilson CI di atas angka ini adalah APROKSIMASI — `risked` bisa
    pecahan (half = 0,5) sementara Wilson diturunkan untuk hitungan bulat. Untuk
    AH, `risked` selalu kelipatan 0,5 dan half hanya ~16% korpus, jadi
    penyimpangannya kecil; tetap jangan kutip CI-nya sebagai presisi.
    """
    won = sum(r["won_stake"] for r in rows)
    risked = sum(r["risked_stake"] for r in rows)
    return ((won / risked) if risked > 0 else None), won, risked


# ── Core leagues for AH audit ──
CORE_LEAGUES = {
    "Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1",
    "Eredivisie", "Primeira Liga", "Champions League", "Europa League",
}


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Audit prior BB per selection (Wilson CI).")
    parser.add_argument(
        "--include-orphans", action="store_true",
        help="IKUTKAN match ber-best_bet tanpa satu pun baris `predictions` "
             "(perilaku LAMA yang terkontaminasi — hanya untuk pembanding A/B)",
    )
    args = parser.parse_args()

    db = SessionLocal()
    q = db.query(Match).filter(
        Match.best_bet.isnot(None),
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    )
    # `Match.best_bet` bisa terisi TANPA baris `predictions` — itu artefak run
    # backtest no-persist SEBELUM fix isolasi (audit kelas-1 #1): blok penulis
    # `match.best_bet` dulu jalan unconditional sementara Prediction/AccuracyLog
    # sudah di-guard `persist`. Terukur 2026-07-29: 810 dari 3.886 match
    # ber-best_bet (21%) berbentuk begitu, SEMUANYA finished → semuanya lolos ke
    # audit ini dan ikut membentuk prior yang di-hardcode di `market_service`.
    # Prior produksi karena itu sebagian ter-fit di residu eksperimen, bukan
    # keputusan produksi. Jejaknya tak bisa dipulihkan (AccuracyLog match-match
    # itu sudah terhapus run pra-isolasi) — yang bisa dilakukan hanya
    # MENGECUALIKANNYA.
    _orphan_filter = ~exists().where(Prediction.match_id == Match.id)
    n_orphans = q.filter(_orphan_filter).count()
    if not args.include_orphans:
        q = q.filter(exists().where(Prediction.match_id == Match.id))
    matches = q.all()

    _mode = "LAMA/terkontaminasi" if args.include_orphans else "bersih (orphan di-exclude)"
    print(f"\n{'='*80}")
    print(f"  BB PRIORS RE-CALIBRATION AUDIT — {len(matches)} finished matches with best_bet")
    print(f"  mode: {_mode} | artefak best_bet-tanpa-prediksi terdeteksi: {n_orphans}")
    print(f"{'='*80}\n")

    # ── Collect BB data ──
    bb_data = []
    for m in matches:
        try:
            bb = json.loads(m.best_bet) if isinstance(m.best_bet, str) else m.best_bet
        except (json.JSONDecodeError, TypeError):
            continue
        if not bb or not bb.get("market") or not bb.get("selection"):
            continue

        market = bb["market"]
        selection = bb["selection"]
        conf = bb.get("confidence", 0)
        evaluator = EVALUATORS.get(market)
        if not evaluator:
            continue

        correct = evaluator(selection, m.home_score, m.away_score)
        if correct is None:
            continue

        # Stake granular. Untuk market BINER (O/U, BTTS, EU, 1x2) tak ada
        # half/refund → (1,1) saat benar, (0,1) saat salah, sehingga
        # stake-weighted rate-nya runtuh persis ke hit-rate biasa. Hanya AH yang
        # bisa mempertaruhkan separuh stake. Menyimpannya SERAGAM lintas market
        # itu yang bikin prior-nya tetap sebanding di `_bb_scores = conf × prior`.
        if market == "asian_handicap":
            parsed = parse_selection(selection)
            s = settle_ah(parsed[0], parsed[1], m.home_score, m.away_score) if parsed else None
            if s is None:
                continue
            won_stake, risked_stake, outcome = s.won_stake, s.risked_stake, s.outcome
        else:
            won_stake, risked_stake = (1.0, 1.0) if correct else (0.0, 1.0)
            outcome = "win" if correct else "loss"

        bb_data.append({
            "market": market,
            "selection": selection,
            "confidence": conf,
            "correct": correct,
            "won_stake": won_stake,
            "risked_stake": risked_stake,
            "outcome": outcome,
            "league": m.league,
            "match": f"{m.home_team} vs {m.away_team}",
            "score": f"{m.home_score}-{m.away_score}",
        })

    print(f"  Evaluable BB predictions: {len(bb_data)}\n")

    # ── 1. Overall BB accuracy ──
    total = len(bb_data)
    wins = sum(1 for r in bb_data if r["correct"])
    lo, hi = wilson_ci(wins, total)
    print(f"{'─'*80}")
    print(f"  1. OVERALL BB ACCURACY")
    print(f"{'─'*80}")
    print(f"  {wins}/{total} = {100*wins/total:.1f}% [{100*lo:.1f}-{100*hi:.1f}%]\n")

    # ── 2. BB accuracy by market ──
    print(f"{'─'*80}")
    print(f"  2. BB ACCURACY BY MARKET")
    print(f"{'─'*80}")
    by_market = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in bb_data:
        by_market[r["market"]]["n"] += 1
        by_market[r["market"]]["wins"] += 1 if r["correct"] else 0

    for mkt, d in sorted(by_market.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        print(f"  {mkt:20s}  {d['wins']:4d}/{d['n']:4d} = {100*d['wins']/d['n']:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]")
    print()

    # ── 3. O/U accuracy by selection ──
    print(f"{'─'*80}")
    print(f"  3. O/U BB ACCURACY BY SELECTION")
    print(f"{'─'*80}")
    ou_data = [r for r in bb_data if r["market"] == "over_under"]
    by_sel = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in ou_data:
        by_sel[r["selection"]]["n"] += 1
        by_sel[r["selection"]]["wins"] += 1 if r["correct"] else 0

    for sel, d in sorted(by_sel.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"  {sel:20s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]  prior_rec={lo:.2f}")
    print()

    # ── 4. AH accuracy by exact selection ──
    print(f"{'─'*80}")
    print(f"  4. AH BB ACCURACY BY SELECTION")
    print(f"{'─'*80}")
    ah_data = [r for r in bb_data if r["market"] == "asian_handicap"]
    by_sel_ah = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in ah_data:
        by_sel_ah[r["selection"]]["n"] += 1
        by_sel_ah[r["selection"]]["wins"] += 1 if r["correct"] else 0

    # Kolom KASAR (kiri) dipertahankan supaya bisa dibandingkan langsung dengan
    # angka historis di komentar `market_service`; kolom STAKE (kanan) adalah yang
    # layak dipakai sebagai prior. Selisihnya bertanda BERLAWANAN untuk garis
    # −0.25 vs +0.25 — lihat docstring `backend/core/ah_settlement.py`.
    print(f"  {'seleksi':<14} {'kasar (evaluator)':>22}   {'stake-weighted (PRIOR)':>30}")
    for sel, d in sorted(by_sel_ah.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        rows = [r for r in ah_data if r["selection"] == sel]
        rate, won, risked = _stake_rate(rows)
        s_lo, _ = wilson_ci(won, risked)
        halves = sum(1 for r in rows if r["outcome"] in ("half_win", "half_loss"))
        delta = (100 * rate - pct) if rate is not None else 0.0
        rate_s = f"{100*rate:5.1f}%" if rate is not None else "    —"
        print(f"  {sel:<14} {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}% [{100*lo:.2f}]"
              f"   {rate_s} [{100*s_lo:.2f}] prior_rec={s_lo:.2f}"
              f"  Δ{delta:+5.1f}pp  half={halves}")
    print()

    # ── 5. AH accuracy: core vs non-core leagues ──
    print(f"{'─'*80}")
    print(f"  5. AH BB ACCURACY: CORE vs NON-CORE LEAGUES")
    print(f"{'─'*80}")
    for label, filt in [("CORE", True), ("NON-CORE", False)]:
        subset = [r for r in ah_data if (r["league"] in CORE_LEAGUES) == filt]
        by_sel_sub = defaultdict(lambda: {"n": 0, "wins": 0})
        for r in subset:
            by_sel_sub[r["selection"]]["n"] += 1
            by_sel_sub[r["selection"]]["wins"] += 1 if r["correct"] else 0
        print(f"\n  {label} (n={len(subset)}):")
        for sel, d in sorted(by_sel_sub.items(), key=lambda x: -x[1]["n"]):
            lo, hi = wilson_ci(d["wins"], d["n"])
            pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
            tag = " ⚠" if pct < 55 and d["n"] >= 20 else ""
            print(f"    {sel:20s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]{tag}")
    print()

    # ── 6. BTTS accuracy ──
    print(f"{'─'*80}")
    print(f"  6. BTTS BB ACCURACY BY SELECTION")
    print(f"{'─'*80}")
    btts_data = [r for r in bb_data if r["market"] == "btts"]
    by_sel_btts = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in btts_data:
        by_sel_btts[r["selection"]]["n"] += 1
        by_sel_btts[r["selection"]]["wins"] += 1 if r["correct"] else 0
    for sel, d in sorted(by_sel_btts.items(), key=lambda x: -x[1]["n"]):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"  {sel:20s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]")
    print()

    # ── 7. BB accuracy by confidence bucket ──
    print(f"{'─'*80}")
    print(f"  7. BB ACCURACY BY CONFIDENCE BUCKET")
    print(f"{'─'*80}")
    conf_buckets = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in bb_data:
        bucket = round(r["confidence"], 2)
        conf_buckets[bucket]["n"] += 1
        conf_buckets[bucket]["wins"] += 1 if r["correct"] else 0

    for bucket, d in sorted(conf_buckets.items()):
        lo, hi = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        cal = "✓" if abs(pct/100 - bucket) < 0.08 else ("⚠ UNDER" if pct/100 > bucket else "⚠ OVER")
        print(f"  conf={bucket:.2f}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]  {cal}")
    print()

    # ── 8. O/U accuracy by league (top leagues) ──
    print(f"{'─'*80}")
    print(f"  8. O/U BB ACCURACY BY LEAGUE (top 10)")
    print(f"{'─'*80}")
    ou_by_league = defaultdict(lambda: {"n": 0, "wins": 0})
    for r in ou_data:
        ou_by_league[r["league"]]["n"] += 1
        ou_by_league[r["league"]]["wins"] += 1 if r["correct"] else 0
    for lg, d in sorted(ou_by_league.items(), key=lambda x: -x[1]["n"])[:10]:
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"  {lg:30s}  {d['wins']:4d}/{d['n']:4d} = {pct:5.1f}%")
    print()

    # ── 9. Summary: recommended priors ──
    print(f"{'='*80}")
    print(f"  RECOMMENDED PRIORS (Wilson CI lower bound)")
    print(f"{'='*80}")

    print("\n  O/U:")
    for sel, d in sorted(by_sel.items(), key=lambda x: -x[1]["n"]):
        lo, _ = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        action = "HARD EXCLUDE" if pct < 40 else f"prior={lo:.2f}"
        print(f"    {sel:20s}  {pct:5.1f}% (n={d['n']:4d})  → {action}")

    # AH memakai STAKE-WEIGHTED, bukan hit-rate kasar. Ambang HARD-EXCLUDE ikut
    # pindah ke ukuran yang sama — memakai ambang lama (yang dikalibrasi di angka
    # kasar) pada angka baru akan mengeksklusi garis yang salah.
    print("\n  AH (stake-weighted — half-win/half-loss dihitung separuh):")
    for sel, d in sorted(by_sel_ah.items(), key=lambda x: -x[1]["n"]):
        rows = [r for r in ah_data if r["selection"] == sel]
        rate, won, risked = _stake_rate(rows)
        lo, _ = wilson_ci(won, risked)
        pct_coarse = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        if rate is None:
            print(f"    {sel:20s}  (tak ada stake berisiko, n={d['n']})")
            continue
        action = "HARD EXCLUDE" if 100 * rate < 55 else f"prior={lo:.2f}"
        flip = ""
        if (100 * rate < 55) != (pct_coarse < 55):
            flip = "  ⚠ KEPUTUSAN BERBALIK vs ukuran kasar"
        print(f"    {sel:20s}  {100*rate:5.1f}% (n={d['n']:4d}, stake={risked:.1f})"
              f"  → {action}{flip}")

    print("\n  BTTS:")
    for sel, d in sorted(by_sel_btts.items(), key=lambda x: -x[1]["n"]):
        lo, _ = wilson_ci(d["wins"], d["n"])
        pct = 100 * d["wins"] / d["n"] if d["n"] > 0 else 0
        print(f"    {sel:20s}  {pct:5.1f}% (n={d['n']:4d})  → prior={lo:.2f}")

    print()
    db.close()


if __name__ == "__main__":
    main()
