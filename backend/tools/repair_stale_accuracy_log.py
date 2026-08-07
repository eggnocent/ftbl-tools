"""Perbaiki baris `accuracy_log` yang verdict-nya dihitung terhadap skor BASI.

LATAR
─────
Ditemukan 2026-08-07 saat audit BTTS: **83 baris di 33 laga (semuanya Maret 2026)**
menyimpan `was_correct` yang bertentangan dengan skor laga sekarang — dan **100%
di antaranya konsisten dengan skor 0-0**. Itu residu bug "laga ditunda tersimpan
sebagai `finished` 0-0" (ESPN `state=="post"` → finished + skor 0, diperbaiki
2026-08-05): laga di-evaluasi saat masih 0-0 palsu, hasil aslinya masuk belakangan,
dan `check_accuracy` MELEWATI prediksi yang sudah punya baris log sehingga verdict
basi itu jadi permanen.

Fix 2026-08-05 membersihkan tabel `matches`; korpus akurasinya tidak ikut.

Arah biasnya sistematis, bukan acak: skor 0-0 palsu membuat `BTTS No`, `Under`,
dan `Draw` tampak BENAR. Jadi ia menggelembungkan akurasi tersimpan justru di
sisi yang sudah over-dipilih model.

KENAPA KRITERIANYA "verdict ≠ evaluasi-ulang", BUKAN "checked_at < match_date"
──────────────────────────────────────────────────────────────────────────────
Kriteria timestamp DICOBA DULU dan TERBUKTI TIDAK LENGKAP + TIDAK AMAN:

  * tidak LENGKAP — 42 dari 83 baris basi justru punya `checked_at` SESUDAH
    `match_date` (laga 19 Mar di-check 25 Mar, saat itu masih tercatat 0-0);
  * tidak AMAN — `checked_at` UTC sementara `match_date` WIB-naive (beda 7 jam),
    sehingga 65 baris yang SAH tampak "pra-kickoff". Terukur: sebarannya bimodal,
    65 baris <7 jam (artefak zona waktu, NOL mismatch) dan 105 baris >3 hari
    (mismatch nyata), tanpa apa pun di antaranya.

Jadi tool ini memakai definisi langsung: baris basi = `was_correct` tersimpan
berbeda dari hasil `_evaluate_prediction` terhadap skor SEKARANG.

GUARD ANTI-SALAH-SASARAN
────────────────────────
Kriteria itu sendiri tak bisa membedakan "skor berubah" dari "aturan evaluator
berubah" — dan menerapkan aturan hari ini secara surut ke korpus lama adalah
persis yang TIDAK boleh terjadi. Karena itu tool ini menolak menulis kecuali
proporsi baris yang konsisten-dengan-0-0 mencapai `--min-zero-zero-ratio`
(default 1.0 = seluruhnya). Rasio tinggi = penyebabnya memang skor 0-0 palsu;
rasio rendah = ada sebab lain dan tool ini bukan alatnya.

CARA KERJA
──────────
Baris basi DIHAPUS, bukan di-update: `check_accuracy` akan menulis ulang dari
skor asli lengkap dengan `home/away_score_at_check` yang baru, sehingga baris
hasil perbaikan ikut terlindungi mekanisme deteksi ke depan. Penghapusan
dilakukan PER-LAGA (semua baris `accuracy_log` laga terdampak), bukan hanya baris
yang mismatch: baris yang kebetulan cocok pun dihitung dari skor palsu, dan
`checked_at`-nya merekam evaluasi yang tak pernah sahih.

Usage:
    venv/bin/python -m backend.tools.repair_stale_accuracy_log            # dry-run
    venv/bin/python -m backend.tools.repair_stale_accuracy_log --apply
"""

from __future__ import annotations

import argparse
import collections
import os
import sys

sys.path.insert(0, os.getcwd())

from dotenv import load_dotenv

load_dotenv()

from backend.models.database import SessionLocal, AccuracyLog, Match, Prediction  # noqa: E402
from backend.services.prediction_service import PredictionService  # noqa: E402


class _FakeMatch:
    """Match minimal untuk memanggil evaluator produksi dengan skor hipotetis."""

    def __init__(self, hs, a_s):
        self.home_score = hs
        self.away_score = a_s


def _verdict(svc, hs, a_s, pred):
    return svc._evaluate_prediction(_FakeMatch(hs, a_s), pred)


def scan(db):
    """→ (stale_rows, match_ids, zero_zero_consistent, total_evaluable)."""
    svc = PredictionService.__new__(PredictionService)  # tanpa __init__ (butuh DB)
    rows = (
        db.query(AccuracyLog, Prediction, Match)
        .join(Prediction, Prediction.id == AccuracyLog.prediction_id)
        .join(Match, Match.id == Prediction.match_id)
        .filter(Match.home_score.isnot(None), Match.away_score.isnot(None))
        .all()
    )
    stale, zz, total = [], 0, 0
    for log, pred, match in rows:
        now = _verdict(svc, match.home_score, match.away_score, pred)
        if now is None or log.was_correct is None:
            continue
        total += 1
        if now == bool(log.was_correct):
            continue
        stale.append((log, pred, match))
        z = _verdict(svc, 0, 0, pred)
        if z is not None and z == bool(log.was_correct):
            zz += 1
    return stale, {m.id for _, _, m in stale}, zz, total


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="tulis ke DB (default: dry-run)")
    ap.add_argument("--min-zero-zero-ratio", type=float, default=1.0,
                    help="tolak menulis bila proporsi baris konsisten-0-0 di bawah ini")
    args = ap.parse_args()

    db = SessionLocal()
    try:
        stale, match_ids, zz, total = scan(db)
        n = len(stale)
        print(f"baris accuracy_log dapat dievaluasi : {total}")
        print(f"baris BASI (verdict ≠ skor sekarang): {n}")
        if not n:
            print("→ tak ada yang perlu diperbaiki.")
            return 0
        ratio = zz / n
        print(f"  konsisten dengan skor 0-0         : {zz}/{n} = {ratio:.1%}")
        print(f"  laga unik terdampak               : {len(match_ids)}")

        per_market = collections.Counter(p.prediction_type for _, p, _ in stale)
        per_month = collections.Counter(str(m.match_date)[:7] for _, _, m in stale)
        print("  per market  :", dict(per_market.most_common()))
        print("  per bulan   :", dict(sorted(per_month.items())))

        # semua baris pada laga terdampak (bukan cuma yang mismatch)
        victims = (
            db.query(AccuracyLog)
            .join(Prediction, Prediction.id == AccuracyLog.prediction_id)
            .filter(Prediction.match_id.in_(match_ids))
            .all()
        )
        print(f"\nakan DIHAPUS (semua baris pada laga terdampak): {len(victims)}")
        print("  → check_accuracy menulis ulang dari skor asli + merekam skornya")

        if ratio < args.min_zero_zero_ratio:
            print(f"\n✗ DITOLAK: rasio konsisten-0-0 {ratio:.1%} < "
                  f"{args.min_zero_zero_ratio:.1%}.")
            print("  Penyebabnya mungkin BUKAN skor 0-0 palsu (bisa jadi aturan")
            print("  evaluator yang berubah). Tool ini bukan alatnya — selidiki dulu.")
            return 2

        if not args.apply:
            print("\n(dry-run — tak ada yang ditulis. Tambahkan --apply untuk menerapkan)")
            print("BACKUP DULU (WAL — `cp` TIDAK cukup):")
            print("  sqlite3 football.db \".backup 'backups/football-$(date +%F-%H%M).db'\"")
            return 0

        for v in victims:
            db.delete(v)
        db.commit()
        print(f"\n✓ {len(victims)} baris dihapus.")

        svc = PredictionService(db)
        res = svc.check_accuracy()
        print(f"✓ check_accuracy: {res}")

        stale2, _, _, _ = scan(db)
        print(f"✓ verifikasi: baris basi tersisa = {len(stale2)}")
        return 0 if not stale2 else 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
