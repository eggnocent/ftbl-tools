#!/usr/bin/env python
"""Replay match yang SUDAH SELESAI dengan LLM AKTIF — untuk MELIHAT jejak penalaran AI.

TIGA penjaga harus ditembus, dan ketiganya sudah ditemukan dari log nyata:

1. `predict_by_match_id` menolak match berstatus `finished` kecuali `backtest=True`
   (`prediction_service.py:444`). → status diubah **in-memory saja** (lihat di bawah).

2. Gate temporal prematch: kickoff sudah lewat → `KICKOFF_DEADLINE_EXPIRED` →
   `analysis_only=True` → LLM dimatikan. Dibuka lewat `PREMATCH_TEMPORAL_GATE_OFF=1`
   — jalur audit yang MEMANG ada di `backend/core/prediction_llm_budget.py` dan
   dijaga `tests/test_prematch_temporal_gate_bypass.py`.

3. `backtest=True` (cara "resmi" menembus penjaga 1) membuat
   `historical_evidence_strict=True` → snapshot bukti PIT kosong →
   `fallback_reason=EVIDENCE_INSUFFICIENT_ITEMS` → `provider_status=NOT_CALLED`.
   Terukur pada match 23220: LLM TIDAK dipanggil sama sekali, dan odds dibuang
   ("Backtest mode — existing live odds excluded"). Jadi `backtest=True` BUKAN
   jalan untuk melihat AI; ia justru mematikan bukti untuk AI.

Karena itu script ini memakai `backtest=False` + mengubah `match.status` menjadi
`scheduled` **hanya di memori**:

    Guard di baris 444 membaca ATRIBUT objek, dan service mengambil ulang match
    itu dari session yang sama — SQLAlchemy mengembalikan instance yang sama dari
    identity map, jadi guard melihat "scheduled" sementara DB tetap "finished".
    `match.status` hanya dibaca di baris 444 pada alur predict; semua pemakai lain
    adalah filter SQL (`Match.status == "finished"`) yang tetap membaca nilai DB
    dan perilakunya tidak berubah.

    PENTING: perubahannya lewat `set_committed_value`, BUKAN `match.status = ...`.
    Penugasan biasa menandai objek dirty, dan service memang meng-commit session
    ini (baris budget LLM / audit snapshot) — sehingga status "scheduled"
    ikut tertulis ke DB. Itu benar-benar terjadi saat script ini pertama dicoba
    dan tertangkap oleh pemeriksaan fingerprint di bawah; `set_committed_value`
    mengubah nilai yang terbaca tanpa membuat objek dirty, jadi flush/commit
    mana pun tidak menyentuhnya.

EFEK SAMPING YANG HARUS KAU TAHU (jangan dibiarkan tak terucap)
──────────────────────────────────────────────────────────────
`backtest=False` melonggarkan penjaga PIT pada BUKTI. Itu perlu supaya AI punya
bahan sama sekali, tapi artinya agregat team-stats yang dibaca bisa berasal dari
koleksi SETELAH laga — jadi ini run AUDIT, bukan simulasi prematch yang jujur.
Hasilnya TIDAK disimpan (persist dipaksa OFF oleh kode), jadi korpus aman, tapi
JANGAN pakai angka run ini sebagai bukti performa.

Jalan yang benar-benar jujur untuk audit ber-AI: sediakan snapshot team-stats
point-in-time per kickoff (`TeamStatSnapshot`) sehingga bukti strict pun cukup —
selama itu belum ada, `backtest=True` akan selalu kehabisan bukti.

`persist=False` melindungi KORPUS PREDIKSI (Prediction / Match.best_bet /
BestBetDecisionSnapshot tetap utuh, diverifikasi fingerprint lewat session baru),
tapi ia TIDAK melindungi LEDGER AUDIT LLM: `LLMProductionCanarySnapshot` dan
`LLMProviderAttemptAudit` tetap mendapat baris. Script ini mencatat baris mana
yang ia tambahkan supaya jejaknya bisa dibersihkan kalau memang mau dibersihkan —
dan supaya laporan kesehatan canary tidak diam-diam tercemar run audit ini.

PAKAI
─────
    venv/bin/python -m backend.tools.replay_finished_with_llm 23220
    venv/bin/python -m backend.tools.replay_finished_with_llm 23220 --no-llm
    venv/bin/python -m backend.tools.replay_finished_with_llm 23220 --no-bypass
    venv/bin/python -m backend.tools.replay_finished_with_llm 23220 --dump /tmp/r.json

`--no-llm`   : kontrol — LLM dimatikan manual, pipeline Python saja.
`--no-bypass`: kontrol — perilaku asli untuk match selesai (backtest=True, gate
               aktif): tunjukkan bahwa LLM memang tidak bisa dipanggil.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import sys
import threading
import time

# WAJIB sebelum impor backend apa pun. `dotenv` tidak menimpa env yang sudah ada.
if "--no-bypass" not in sys.argv:
    os.environ["PREMATCH_TEMPORAL_GATE_OFF"] = "1"

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from sqlalchemy import func  # noqa: E402
from sqlalchemy.orm.attributes import set_committed_value  # noqa: E402

from backend.core.ah_settlement import parse_selection, settle_ah  # noqa: E402
from backend.models.database import (  # noqa: E402
    BestBetDecisionSnapshot,
    LLMProductionCanarySnapshot,
    Match,
    Prediction,
    SessionLocal,
)
from backend.services.prediction_service import PredictionService  # noqa: E402

WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS = "win", "half_win", "push", "half_loss", "loss"


# ── Verdict vs hasil aktual ──────────────────────────────────────────────────
# AH memakai `settle_ah` (satu sumber kebenaran produksi), bukan rumus lokal.
# O/U & BTTS biner → cukup push-aware; quarter line dipecah dua leg seperti AH.

def _collapse(lo: str, hi: str) -> str:
    if lo == hi:
        return lo
    if PUSH in (lo, hi):
        other = hi if lo == PUSH else lo
        return HALF_WIN if other == WIN else HALF_LOSS
    return "win_loss_ambiguous"


def _leg_ou(over: bool, line: float, total: int) -> str:
    if total > line:
        return WIN if over else LOSS
    if total < line:
        return LOSS if over else WIN
    return PUSH


def _ou_verdict(pick: str, line: float, total: int) -> str:
    over = str(pick or "").strip().lower().startswith("over")
    frac = abs(abs(line) % 1)
    if abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01:
        return _collapse(_leg_ou(over, line - 0.25, total), _leg_ou(over, line + 0.25, total))
    return _leg_ou(over, line, total)


def _fmt(verdict: str) -> str:
    mark = {WIN: "✅", HALF_WIN: "✅½", PUSH: "➖", HALF_LOSS: "❌½", LOSS: "❌"}.get(verdict, "❔")
    return f"{mark} {verdict}"


# ── Stream log LLM ───────────────────────────────────────────────────────────

def _drain(q: queue.Queue, stop: threading.Event) -> None:
    """Cetak apa pun yang ditulis service ke `log_queue` (token/jejak LLM)."""
    while True:
        try:
            msg = q.get(timeout=0.5)
        except queue.Empty:
            if stop.is_set():
                return
            continue
        if msg is None:
            return
        # Sebagian pemanggil menulis "\\n" literal, bukan newline sungguhan.
        text = str(msg).replace("\\n", "\n")
        if not text.endswith("\n"):
            text += "\n"
        sys.stdout.write(f"[AI] {text}")
        sys.stdout.flush()


def _fingerprint(match_id: int) -> dict:
    """Baca state TER-COMMIT lewat session baru — bukan lewat session run.

    Session milik run sengaja tidak dipakai: perubahan status in-memory akan
    ikut terbaca dan menyamarkan apakah ada yang benar-benar tertulis ke DB.
    """
    db = SessionLocal()
    try:
        preds = db.query(Prediction).filter(Prediction.match_id == match_id).all()
        return {
            "status": db.query(Match.status).filter(Match.id == match_id).scalar(),
            "predictions": len(preds),
            "newest_created_at": str(max((p.created_at for p in preds), default=None)),
            "best_bet": str(db.query(Match.best_bet).filter(Match.id == match_id).scalar())[:50],
            "bb_snapshots": db.query(BestBetDecisionSnapshot)
                              .filter(BestBetDecisionSnapshot.match_id == match_id).count(),
        }
    finally:
        db.close()


def _canary_max_id(match_id: int) -> int:
    db = SessionLocal()
    try:
        return db.query(func.max(LLMProductionCanarySnapshot.id)).filter(
            LLMProductionCanarySnapshot.match_id == match_id).scalar() or 0
    finally:
        db.close()


def _audit_rows_since(match_id: int, after_id: int) -> list[dict]:
    """Baris ledger audit yang DITAMBAHKAN run ini — footprint yang harus diakui."""
    db = SessionLocal()
    try:
        rows = (db.query(LLMProductionCanarySnapshot)
                  .filter(LLMProductionCanarySnapshot.match_id == match_id,
                          LLMProductionCanarySnapshot.id > after_id)
                  .order_by(LLMProductionCanarySnapshot.id).all())
        return [{"id": r.id, "status": r.status, "fallback_reason": r.fallback_reason,
                 "provider_status": (r.integrity_json or {}).get("provider_status"),
                 "created_at": str(r.created_at)[:19]} for r in rows]
    finally:
        db.close()


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("match_id", type=int)
    ap.add_argument("--no-llm", action="store_true", help="kontrol: LLM dimatikan manual")
    ap.add_argument("--no-bypass", action="store_true",
                    help="kontrol: perilaku asli match selesai (backtest=True, gate aktif)")
    ap.add_argument("--model", default=None)
    ap.add_argument("--quiet", action="store_true", help="sembunyikan log pipeline, sisakan jejak LLM")
    ap.add_argument("--dump", default=None, metavar="PATH", help="tulis hasil lengkap sebagai JSON")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname).1s %(message)s", datefmt="%H:%M:%S", stream=sys.stdout,
    )
    for noisy in ("httpx", "httpcore", "urllib3", "openai", "sqlalchemy.engine", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    bypass = not args.no_bypass
    use_llm = not args.no_llm

    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == args.match_id).first()
        if not match:
            print(f"match_id={args.match_id} tidak ada di DB")
            return 2

        print("=" * 78)
        print(f"REPLAY FINISHED + LLM   match_id={match.id}")
        print(f"  {match.home_team} vs {match.away_team}  [{match.league}]  {match.match_date}")
        print(f"  status DB = {match.status}   skor akhir = {match.home_score}-{match.away_score}")
        print(f"  bypass={bypass}  backtest={not bypass}  LLM={use_llm}  persist=OFF (dipaksa kode)")
        if bypass:
            print("  ⚠  backtest=False → bukti PIT dilonggarkan. Run AUDIT, bukan simulasi "
                  "prematch jujur;")
            print("     hasil tak disimpan, tapi jangan dipakai sebagai bukti performa.")
        print("=" * 78)

        before = _fingerprint(match.id)
        canary_before = _canary_max_id(match.id)

        # Bypass penjaga `finished`: ubah nilai yang TERBACA tanpa menandai dirty.
        original_status = match.status
        if bypass:
            set_committed_value(match, "status", "scheduled")

        q: queue.Queue = queue.Queue()
        stop = threading.Event()
        thread = threading.Thread(target=_drain, args=(q, stop), daemon=True)
        thread.start()

        svc = PredictionService(db=db, model=args.model, log_queue=q)
        t0 = time.time()
        try:
            result = svc.predict_by_match_id(
                match.id, backtest=not bypass, use_llm_turn1=use_llm, persist=False,
            )
        finally:
            if bypass:
                set_committed_value(match, "status", original_status)      # pulihkan
            q.put(None)
            thread.join(timeout=3)
            stop.set()
        elapsed = time.time() - t0
        after = _fingerprint(match.id)

        if "error" in result:
            print(f"\nGAGAL: {result['error']}")
            return 1

        preds = result.get("predictions") or {}
        hg, ag = int(match.home_score), int(match.away_score)
        total = hg + ag
        actual = "Home" if hg > ag else ("Away" if ag > hg else "Draw")

        print(f"\n{'─' * 78}\nJEJAK AI (observabilitas)")
        for key, value in sorted(result.items()):
            if "llm" in key.lower() or key in ("prediction_mode", "analysis_only",
                                               "analysis_only_reason", "temporal"):
                print(f"  {key:<24} {json.dumps(value, default=str)[:160]}")

        print(f"\nHASIL vs AKTUAL (skor {hg}-{ag}, total {total} gol, {actual} menang)")
        r1 = preds.get("1x2") or {}
        pick1 = r1.get("prediction")
        print(f"  1X2              {str(pick1):<10} model_pct="
              f"{r1.get('model_probability') or r1.get('confidence')} → "
              f"{_fmt(WIN if pick1 == actual else LOSS)}")

        ou = preds.get("over_under") or {}
        if ou.get("prediction"):
            line = float(ou.get("line") or 2.5)
            print(f"  OVER/UNDER {line:<4g} {str(ou.get('prediction')):<10} "
                  f"model_pct={ou.get('model_pct')} → "
                  f"{_fmt(_ou_verdict(ou.get('prediction'), line, total))}")

        btts = preds.get("btts") or {}
        if btts.get("prediction"):
            want_yes = str(btts.get("prediction")).strip().lower().startswith("y")
            print(f"  BTTS             {str(btts.get('prediction')):<10} → "
                  f"{_fmt(WIN if want_yes == (hg > 0 and ag > 0) else LOSS)}")

        ah = preds.get("asian_handicap") or {}
        if ah.get("side") and ah.get("line") is not None:
            parsed = parse_selection(str(ah.get("selection") or "")) or (
                str(ah["side"]), float(ah["line"]))
            s = settle_ah(parsed[0], parsed[1], hg, ag)
            print(f"  ASIAN HANDICAP   {str(ah.get('selection') or ah.get('side')):<10} "
                  f"entry_odds={ah.get('entry_odds')} → {_fmt(s.outcome if s else '?')}")

        dc = preds.get("double_chance") or {}
        if dc.get("prediction"):
            print(f"  DOUBLE CHANCE    {dc.get('prediction')} (info saja, tak dinilai)")

        bb = result.get("best_bet") or {}
        print(f"  BEST BET         {bb.get('selection') or bb.get('market') or bb.get('status') or '—'}")

        mode = result.get("prediction_mode")
        print(f"\nSELESAI dalam {elapsed:.1f}s | prediction_mode={mode}")
        if before == after:
            print("✅ State DB ter-commit TIDAK berubah — hasil tak masuk korpus.")
        else:
            print(f"⚠️  State DB berubah! sebelum={before} sesudah={after}")
            return 3

        new_rows = _audit_rows_since(match.id, canary_before)
        if new_rows:
            print(f"⚠️  Ledger audit LLM bertambah {len(new_rows)} baris (korpus tetap bersih, "
                  f"tapi laporan kesehatan canary melihat ini):")
            for row in new_rows:
                print(f"     id={row['id']} status={row['status']} "
                      f"fallback={row['fallback_reason']} provider={row['provider_status']}")
            print("     Bersihkan dengan: delete dari LLMProductionCanarySnapshot "
                  f"where id in ({', '.join(str(r['id']) for r in new_rows)})")

        if args.dump:
            with open(args.dump, "w") as fh:
                json.dump(result, fh, indent=2, default=str)
            print(f"hasil lengkap → {args.dump}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
