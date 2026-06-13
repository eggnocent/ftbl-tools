"""
Prior Double Chance — empiris dari history 1x2 (DC baru, belum ada history sendiri).

DC coherent = fungsi DETERMINISTIK dari pick 1x2 (Home→1X, Away→X2, Draw→sisi
non-draw terkuat). Jadi "performa DC" bisa di-replay dari setiap prediksi 1x2
finished yang sudah ada: saat pipeline pick Home, seberapa sering 1X (Home∪Draw)
benar-benar menang? Wilson CI LB → prior konservatif (sama pola bb_prior_audit).

Bonus: ukur juga distribusi EDGE (DC coherent sering edge rendah/negatif karena
versi-aman favorit dihargai mahal) → menentukan apakah DC layak masuk best-bet
HANYA saat ada edge, bukan sekadar hit-rate tinggi (jebakan low-odds).

Run: venv/bin/python -u bb_prior_dc.py
"""
import math
import re
from collections import defaultdict

from backend.models.database import SessionLocal, Prediction, Match


def wilson_ci(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / d
    return (max(0, centre - spread), min(1, centre + spread))


_HA = re.compile(r"H=([\d.]+)%\s*D=([\d.]+)%\s*A=([\d.]+)%")


def coherent_dc(pick_1x2: str, reasoning: str) -> str | None:
    """DC pick coherent dari pick 1x2 (sama logika market_service)."""
    if pick_1x2 == "Home":
        return "1X"
    if pick_1x2 == "Away":
        return "X2"
    if pick_1x2 == "Draw":
        m = _HA.search(reasoning or "")
        if m:
            ph, pa = float(m.group(1)), float(m.group(3))
            return "1X" if ph >= pa else "X2"
        return None  # tak bisa tentukan sisi
    return None


def dc_win(sel: str, hs: int, as_: int) -> bool:
    actual = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
    return actual in {"1X": {"Home", "Draw"}, "X2": {"Draw", "Away"},
                      "12": {"Home", "Away"}}[sel]


def main():
    db = SessionLocal()
    rows = (db.query(Prediction, Match)
            .join(Match, Prediction.match_id == Match.id)
            .filter(Prediction.prediction_type == "1x2",
                    Match.home_score.isnot(None), Match.away_score.isnot(None))
            .all())
    # dedup: prediksi 1x2 terbaru per match
    latest = {}
    for p, m in rows:
        latest[m.id] = (p, m)
    print(f"Match finished dgn prediksi 1x2: {len(latest)}")

    per_sel = defaultdict(lambda: {"wins": 0, "n": 0})
    edge_buckets = defaultdict(lambda: {"wins": 0, "n": 0})  # by edge sign/magnitude
    overall = {"wins": 0, "n": 0}
    skipped = 0
    for p, m in latest.values():
        sel = coherent_dc((p.prediction_value or "").strip(), p.reasoning or "")
        if sel is None:
            skipped += 1
            continue
        w = dc_win(sel, m.home_score, m.away_score)
        per_sel[sel]["n"] += 1
        per_sel[sel]["wins"] += int(w)
        overall["n"] += 1
        overall["wins"] += int(w)
        # edge proxy: pakai value_bet_edge bila prediksi DC tersimpan? Tidak ada.
        # Sebagai gantinya kita lapor hit-rate murni; edge dianalisis terpisah.

    print(f"Skipped (Draw tanpa H/A% parse): {skipped}\n")
    print("=== Hit-rate Double Chance coherent (replay dari 1x2) ===")
    print(f"  {'sel':6s} {'wins/n':>12s} {'hit%':>7s} {'Wilson 95% CI':>18s} {'prior_LB':>9s}")
    for sel in ("1X", "X2", "12"):
        d = per_sel[sel]
        if d["n"] == 0:
            continue
        pct = d["wins"] / d["n"] * 100
        lo, hi = wilson_ci(d["wins"], d["n"])
        print(f"  {sel:6s} {d['wins']:5d}/{d['n']:<6d} {pct:6.1f}% "
              f"   [{100*lo:.1f}-{100*hi:.1f}%]  {lo:.3f}")
    o = overall
    olo, ohi = wilson_ci(o["wins"], o["n"])
    print(f"\n  OVERALL {o['wins']}/{o['n']} = {o['wins']/o['n']*100:.1f}% "
          f"[{100*olo:.1f}-{100*ohi:.1f}%]  prior_LB={olo:.3f}")
    print("\nCatatan: hit-rate tinggi (DC cover 2/3 outcome) TAPI odds rendah →")
    print("prior tinggi BUKAN sinyal +EV. Wiring best-bet harus gate on EDGE.")


if __name__ == "__main__":
    main()
