"""Laporan coverage context brief — bukti untuk keputusan promote shadow → on.

Menjawab tiga pertanyaan yang menentukan apakah `CONTEXT_BRIEF_MODE=on` layak:
  1. Berapa sering berita menghasilkan sinyal NYATA (coverage != none), per liga?
  2. Seberapa patuh LLM pada aturan sitasi (butir ter-drop karena tak ber-sitasi)?
  3. Apakah brief membawa informasi yang TIDAK dimiliki pipeline — yakni absensi
     pada match yang `MatchLineup.home_missing`-nya kosong (terisi cuma 5,6%)?

Pertanyaan (3) adalah alasan Opsi A ada. Coverage tinggi yang hanya mengulang apa
yang sudah diketahui pipeline bukan nilai tambah.

Read-only. Jalankan dari root repo:
    venv/bin/python -m backend.tools.report_context_brief_coverage [--output-json P]
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

_PROMOTE_MIN_N = 30            # ambang bukti (sejalan _MIN_N eval panel)
_PROMOTE_MIN_SIGNAL = 0.25     # ≥25% brief ber-sinyal → layak dipertimbangkan
# Gerbang KETIGA, ditambahkan setelah gerbang dua-syarat melaporkan "SIAP" pada
# korpus yang absensinya ternyata mayoritas karangan (12 dari 20 gagal uji
# grounding). signal_rate & jumlah absensi keduanya bisa tinggi tanpa satu pun
# fakta baru yang benar — yang harus dihitung adalah absensi ber-grounding pada
# match yang pipeline-nya TAK punya data missing.
_PROMOTE_MIN_ABSENCE_MATCHES = 10

from backend.services.context_brief_service import (          # noqa: E402
    _SANITIZER_VERSION as _CURRENT_SANITIZER)


def run(*, db) -> dict[str, Any]:
    from backend.models.database import Match, MatchContextBriefSnapshot as Snap
    from backend.models.database import MatchLineup

    rows = db.query(Snap).order_by(Snap.match_id, Snap.generated_at).all()
    if not rows:
        return {"n": 0, "leagues": {}, "overall": {}, "note": "belum ada snapshot"}

    # Hanya generasi TERBARU per match — regenerasi berulang tak boleh
    # menggelembungkan statistik coverage satu match jadi banyak.
    latest: dict[int, Any] = {}
    for r in rows:
        prev = latest.get(r.match_id)
        if prev is None or (r.generated_at or "") >= (prev.generated_at or ""):
            latest[r.match_id] = r
    uniq = list(latest.values())
    stale: list = []

    lineup_missing = {
        ml.match_id for ml in db.query(MatchLineup).all()
        if (ml.home_missing or "").strip() not in ("", "[]")
        or (ml.away_missing or "").strip() not in ("", "[]")
    }

    by_league: dict[str, dict] = defaultdict(
        lambda: {"n": 0, "coverage": Counter(), "signal": 0, "absences": 0,
                 "articles": 0, "dropped": 0, "errors": 0,
                 "absence_without_lineup": 0, "duped": 0})
    overall = {"n": 0, "signal": 0, "absences": 0, "dropped": 0, "errors": 0,
               "articles": 0, "absence_without_lineup": 0, "duped": 0,
               "coverage": Counter()}

    for r in uniq:
        lg = r.league or "(tanpa liga)"
        b = by_league[lg]
        try:
            brief = json.loads(r.brief_json or "{}")
        except Exception:
            brief = {}
        # Snapshot dari rezim aturan lama TIDAK dihitung sebagai bukti: korpus
        # pra-v3 memuat absensi yang aturan sekarang tolak (audit: 12 dari 20
        # gagal grounding), dan mencampurnya membuat laporan ini pernah
        # mengatakan "SIAP promote" atas dasar karangan.
        if int(brief.get("_sanitizer_version") or 1) < _CURRENT_SANITIZER:
            stale.append(r)
            continue
        n_abs = len(brief.get("home_absences") or []) + len(brief.get("away_absences") or [])
        dropped = int(brief.get("_dropped_uncited") or 0)
        duped = int(brief.get("_dropped_duplicate") or 0)
        has_signal = (r.coverage or "none") != "none"
        arts = (r.n_articles_home or 0) + (r.n_articles_away or 0)

        for tgt in (b, overall):
            tgt["n"] += 1
            tgt["coverage"][r.coverage or "none"] += 1
            tgt["signal"] += int(has_signal)
            tgt["absences"] += n_abs
            tgt["articles"] += arts
            tgt["dropped"] += dropped
            tgt["duped"] += duped
            tgt["errors"] += int(bool(r.error))
            # Nilai tambah nyata: brief menemukan absensi PADA match yang pipeline
            # tak punya data missing-player-nya sama sekali.
            if n_abs and r.match_id not in lineup_missing:
                tgt["absence_without_lineup"] += 1

    def _fin(d: dict) -> dict:
        n = d["n"] or 1
        return {
            "n": d["n"],
            "signal_rate": round(d["signal"] / n, 3),
            "coverage": dict(d["coverage"]),
            "absences_total": d["absences"],
            "absence_without_lineup": d["absence_without_lineup"],
            "avg_articles": round(d["articles"] / n, 1),
            "dropped_uncited": d["dropped"],
            "dropped_duplicate": d["duped"],
            "errors": d["errors"],
        }

    leagues = {k: _fin(v) for k, v in sorted(by_league.items(),
                                            key=lambda kv: -kv[1]["n"])}
    ov = _fin(overall)
    ov["promote_blockers"] = [
        b for b, bad in (
            (f"n<{_PROMOTE_MIN_N}", ov["n"] < _PROMOTE_MIN_N),
            (f"signal_rate<{_PROMOTE_MIN_SIGNAL}", ov["signal_rate"] < _PROMOTE_MIN_SIGNAL),
            (f"absence_without_lineup<{_PROMOTE_MIN_ABSENCE_MATCHES}",
             ov["absence_without_lineup"] < _PROMOTE_MIN_ABSENCE_MATCHES),
        ) if bad
    ]
    ov["promote_ready"] = not ov["promote_blockers"]
    ov["stale_sanitizer_skipped"] = len(stale)
    return {"n": ov["n"], "overall": ov, "leagues": leagues}


def _print(rep: dict) -> None:
    if not rep["n"]:
        stale = (rep.get("overall") or {}).get("stale_sanitizer_skipped") or 0
        if stale:
            # Bedakan "belum ada data" dari "ada data tapi dari rezim aturan lama" —
            # keduanya nol bukti, tapi tindak lanjutnya berbeda (tunggu vs regen).
            print(f"\nNol snapshot yang bisa dipakai: {stale} ada tapi ditulis dengan "
                  f"aturan sanitasi lama (<v{_CURRENT_SANITIZER}).\n"
                  "Regenerasi brief untuk mengisi korpus di aturan sekarang.")
        else:
            print("\nBelum ada snapshot context brief.")
        return
    ov = rep["overall"]
    print("\nCOVERAGE CONTEXT BRIEF (generasi terbaru per match)")
    print(f"  match ber-brief   : {ov['n']}")
    print(f"  ber-sinyal        : {ov['signal_rate']:.1%}  {dict(ov['coverage'])}")
    print(f"  absensi ditemukan : {ov['absences_total']} butir")
    print(f"    di antaranya pada match TANPA data missing pipeline: "
          f"{ov['absence_without_lineup']} match  ← nilai tambah nyata")
    print(f"  artikel rata-rata : {ov['avg_articles']}")
    print(f"  butir ter-drop (tak ber-sitasi/grounding): {ov['dropped_uncited']}")
    print(f"  duplikat nama pemain di-merge : {ov['dropped_duplicate']}")
    print(f"  error LLM         : {ov['errors']}")
    if ov.get("stale_sanitizer_skipped"):
        print(f"  DILEWATI (aturan sanitasi lama): "
              f"{ov['stale_sanitizer_skipped']} snapshot — bukan bukti valid")

    head = f"\n{'liga':34}{'n':>4}{'sinyal':>8}{'absen':>7}{'artikel':>9}{'drop':>6}"
    print(head)
    print("-" * (len(head) - 1))
    for lg, d in rep["leagues"].items():
        print(f"{lg[:33]:34}{d['n']:>4}{d['signal_rate']:>8.0%}"
              f"{d['absences_total']:>7}{d['avg_articles']:>9.1f}{d['dropped_uncited']:>6}")

    print(f"\npromote ke CONTEXT_BRIEF_MODE=on: "
          f"{'SIAP' if ov['promote_ready'] else 'BELUM — ' + ', '.join(ov['promote_blockers'])}")
    print("Catatan: signal_rate tinggi belum cukup — yang menentukan adalah kolom "
          "'absensi pada match tanpa data missing pipeline' (informasi BARU).")


def main() -> None:
    ap = argparse.ArgumentParser(description="Laporan coverage context brief (read-only).")
    ap.add_argument("--output-json", type=str, default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        rep = run(db=db)
    finally:
        db.close()

    if args.output_json:
        Path(args.output_json).write_text(json.dumps(rep, indent=2, ensure_ascii=False,
                                                     default=str))
    if not args.quiet:
        _print(rep)


if __name__ == "__main__":
    main()
