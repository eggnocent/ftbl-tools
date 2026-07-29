"""
Hitung ulang kolom turunan `value_bet_edge` / `is_value_bet` / `market_implied_prob`
untuk prediksi lama yang terlanjur dihitung dengan `_parse_model_prob` versi buggy
(audit kelas-1 #2: pick BTTS "No" di-invert dua kali → edge meleset 2×|P(No)−50| pp,
sehingga value bet No yang kuat tak pernah ke-flag dan sebagian bet kalah ke-flag).

Kolom-kolom ini MURNI TURUNAN — pick, confidence, raw_confidence, dan AccuracyLog
tidak disentuh sama sekali.

Perhitungan didelegasikan ke `odds_service.detect_value_bets()` — definisi produksi
yang sama — supaya semantik ikut lengkap, termasuk suppression NT x-confed guard yang
bisa menahan `is_value_bet=False` walau edge di atas ambang. (Versi awal skrip ini
menghitung sendiri `edge >= threshold` dan akibatnya salah meng-“unsuppress” baris
ber-guard; jangan diulang.)

CAVEAT PENTING: `detect_value_bets` membaca odds SAAT INI dari `get_odds_summary`,
bukan odds pada saat prediksi dibuat. Untuk match yang odds-nya sudah bergerak
(atau sudah punya snapshot closing), implied hasil hitung ulang tidak identik dengan
implied historis. Karena itu default skrip ini hanya memproses match yang punya
TEPAT SATU generasi odds; pakai --all untuk memaksa semuanya.

DRY-RUN adalah default:
    venv/bin/python -u recompute_value_bets.py            # lihat dampak
    venv/bin/python -u recompute_value_bets.py --apply    # tulis
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.models.database import SessionLocal, Prediction, MatchOdds  # noqa: E402
from backend.services.odds_service import detect_value_bets  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="tulis perubahan (default: dry-run)")
    ap.add_argument("--all", action="store_true",
                    help="ikut proses match ber-generasi odds ganda (implied bisa bergeser)")
    ap.add_argument("--markets", default="btts",
                    help="prediction_type yang boleh ditulis, dipisah koma. Default 'btts' "
                         "= satu-satunya yang benar-benar rusak oleh bug parser. 'all' "
                         "membuka semuanya, TAPI market lain berubah karena odds/gate HARI "
                         "INI (bukan karena bug ini) → hasilnya tak reproducible lintas hari.")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()
    targets = None if args.markets.strip().lower() == "all" else {
        m.strip() for m in args.markets.split(",") if m.strip()
    }

    db = SessionLocal()
    try:
        match_ids = [
            r[0] for r in db.query(Prediction.match_id)
            .filter(Prediction.market_implied_prob.isnot(None))
            .distinct().all()
        ]
        if not args.all:
            keep = []
            for mid in match_ids:
                stamps = {r[0] for r in db.query(MatchOdds.fetched_at)
                          .filter(MatchOdds.match_id == mid).all() if r[0]}
                if not stamps:
                    continue
                if (max(stamps) - min(stamps)).total_seconds() <= 300:
                    keep.append(mid)
            skipped = len(match_ids) - len(keep)
            match_ids = keep
            if skipped:
                print(f"Dilewati {skipped} match ber-generasi odds ganda (pakai --all untuk memaksa)")
        if args.limit:
            match_ids = match_ids[: args.limit]

        before = {
            p.id: (p.value_bet_edge, p.is_value_bet, p.market_implied_prob)
            for p in db.query(Prediction).filter(Prediction.match_id.in_(match_ids)).all()
        }

        # `detect_value_bets` memanggil db.commit() sendiri, jadi dry-run harus menahan
        # commit itu — kalau tidak, "dry-run" tetap menulis ke DB.
        _real_commit = db.commit
        if not args.apply:
            db.commit = lambda: None  # type: ignore[method-assign]

        for mid in match_ids:
            try:
                detect_value_bets(mid, db)
            except Exception as exc:  # noqa: BLE001
                print(f"  match {mid}: gagal ({exc})")

        # `detect_value_bets` menulis SEMUA baris sebuah match; kembalikan yang di luar
        # target agar hanya market yang benar-benar rusak oleh bug parser yang tersentuh.
        reverted = 0
        for p in db.query(Prediction).filter(Prediction.match_id.in_(match_ids)).all():
            if targets is not None and p.prediction_type not in targets:
                old = before.get(p.id)
                if old is not None:
                    p.value_bet_edge, p.is_value_bet, p.market_implied_prob = old
                    reverted += 1
        if targets is not None:
            print(f"Baris di luar --markets dikembalikan: {reverted}")

        changed, flipped = [], []
        for p in db.query(Prediction).filter(Prediction.match_id.in_(match_ids)).all():
            old = before.get(p.id)
            if old is None:
                continue
            old_edge, old_vb, _ = old
            if old_edge is not None and p.value_bet_edge is not None \
                    and abs(p.value_bet_edge - old_edge) > 1e-9:
                changed.append(p)
            if bool(old_vb) != bool(p.is_value_bet):
                flipped.append((p, old_edge, old_vb))

        print(f"\nMatch diproses        : {len(match_ids)}")
        print(f"Baris edge berubah    : {len(changed)}")
        print(f"Klasifikasi VB berubah: {len(flipped)}")
        # `value_bet_edge` bisa NULL di dua sisi: baris lama yang belum pernah dihitung,
        # dan baris baru yang di-skip karena anchor non-real (mis. EU tanpa kuotasi →
        # edge TAK DIKETAHUI, bukan 0). Formatter dulu mengasumsikan float → TypeError
        # tepat saat laporan dicetak, sehingga dry-run mati setelah menghitung.
        def _fmt(v) -> str:
            return "  n/a  " if v is None else f"{v:+.4f}"

        for p, old_edge, old_vb in flipped:
            print(f"   id={p.id} {p.prediction_type:14s} {str(p.prediction_value):12s} "
                  f"edge {_fmt(old_edge)}→{_fmt(p.value_bet_edge)}  "
                  f"is_value_bet {int(bool(old_vb))}→{int(bool(p.is_value_bet))}")

        if args.apply:
            _real_commit()
            print("\nDITERAPKAN.")
        else:
            db.commit = _real_commit  # type: ignore[method-assign]
            db.rollback()
            print("\nDRY-RUN — semua perubahan di-rollback. Jalankan dengan --apply untuk menulis.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
