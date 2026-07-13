"""
Validasi Platt calibration out-of-sample SEBELUM wiring ke produksi.

Fit coeffs di TRAIN (match_date < cutoff), ukur reliability (Murphy decomposition)
di TEST (>= cutoff): raw conf vs calibrated. Reliability TURUN = lebih terkalibrasi.
Kalibrasi cuma layak di-wire kalau generalisasi (test reliability membaik).
"""
from datetime import timedelta

from backend.models.database import SessionLocal, AccuracyLog, Prediction, Match
from backend.core.eval.calibration import fit_platt_scaling, compute_brier_score, _sigmoid
from sqlalchemy import func


def main():
    db = SessionLocal()
    max_date = db.query(func.max(Match.match_date)).scalar()
    cutoff = max_date - timedelta(days=180)
    print(f"max_date={str(max_date)[:10]} | cutoff={str(cutoff)[:10]} (train < cutoff <= test)\n")

    # 1. Fit di TRAIN only
    coeffs = fit_platt_scaling(db, cutoff_date=cutoff)
    if "error" in coeffs:
        print("FIT ERROR:", coeffs); return

    # 2. Ambil TEST rows
    rows = (db.query(Prediction.prediction_type, Prediction.confidence, AccuracyLog.was_correct)
            .join(AccuracyLog, AccuracyLog.prediction_id == Prediction.id)
            .join(Match, Prediction.match_id == Match.id)
            .filter(AccuracyLog.was_correct.isnot(None), Prediction.confidence.isnot(None),
                    Match.match_date >= cutoff)
            .all())
    test = {}
    for t, c, w in rows:
        test.setdefault(t, []).append((float(c), int(w)))

    print(f"\n{'market':16s} {'n_test':7s} {'a':>8s} {'b':>8s} | {'rel_raw':>8s} {'rel_cal':>8s} {'Δrel':>8s} | {'brier_raw':>9s} {'brier_cal':>9s}")
    print("-" * 100)
    improved = []
    for mkt in sorted(test):
        samples = test[mkt]
        if mkt not in coeffs:
            print(f"{mkt:16s} {len(samples):<7d} (no train coeffs — skipped)")
            continue
        a, b = coeffs[mkt]["a"], coeffs[mkt]["b"]
        raw = samples
        cal = [(round(_sigmoid(a * c + b), 3), w) for c, w in samples]
        br_raw = compute_brier_score(raw)
        br_cal = compute_brier_score(cal)
        d_rel = br_cal["reliability"] - br_raw["reliability"]
        flag = "✓" if d_rel < 0 else "✗"
        improved.append(d_rel < 0)
        print(f"{mkt:16s} {len(samples):<7d} {a:8.3f} {b:8.3f} | "
              f"{br_raw['reliability']:8.4f} {br_cal['reliability']:8.4f} {d_rel:+8.4f}{flag} | "
              f"{br_raw['brier']:9.4f} {br_cal['brier']:9.4f}")

    print("-" * 100)
    print(f"\nReliability (lebih RENDAH = confidence makin sesuai actual). ✓ = membaik OOS.")
    print(f"Markets membaik: {sum(improved)}/{len(improved)}")
    # tampilkan contoh remap
    print("\nContoh remap conf (1x2):")
    if "1x2" in coeffs:
        a, b = coeffs["1x2"]["a"], coeffs["1x2"]["b"]
        for c in [0.52, 0.57, 0.62, 0.67, 0.73]:
            print(f"  raw {c:.2f} → cal {round(_sigmoid(a*c+b),3):.3f}")


if __name__ == "__main__":
    main()
