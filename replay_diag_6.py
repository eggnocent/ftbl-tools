"""
Replay/evaluation diagnostic TERBATAS — 6 match finished (15768-15773).
Tujuan: smoke test eval end-to-end + cek fitur baru (guard family-specific, anchor_compression,
book_clv_pp, player 4-varian, shadow tak nyetir produksi). BUKAN validasi performa (n=6).

CATATAN VALIDITY: persisted predictions PRE-feature (tak punya tag baru) → untuk exercise fitur
harus REPLAY dgn kode sekarang → computed_at=now > kickoff & player_stats=agregat current-season
(leaky) → SEMUA replay ini = BACKFILL_DIAGNOSTIC_ONLY. Validity prediksi PERSISTED dilaporkan
terpisah (created_at vs KO). Jangan campur label dlm metrik performa.

Run: PYTHONPATH=. venv/bin/python replay_diag_6.py
"""
import re
import logging
from datetime import datetime

from dotenv import load_dotenv
load_dotenv()
logging.disable(logging.INFO)

from backend.core.config import DEFAULT_MODEL
from backend.models.database import SessionLocal, Match, Prediction, PlayerModuleSnapshot
from backend.services.prediction_service import PredictionService
from backend.services.odds_service import compute_clv

IDS = [15768, 15769, 15770, 15771, 15772, 15773]
_SIDE = {"1x2", "asian_handicap", "eu_handicap", "double_chance"}
_GUARD_TAGS = ("[NT-MKT-ANCHOR", "[NT-MKT-DEFER", "[NT-XCONF-DIVERGENCE")
_OUT = {0: "H", 1: "D", 2: "A"}


def _outcome(hs, as_):
    return "H" if hs > as_ else ("A" if as_ > hs else "D")


def _pick_letter(pred_val):
    v = (pred_val or "").lower()
    if "home" in v: return "H"
    if "away" in v: return "A"
    if "draw" in v: return "D"
    return "?"


def main():
    db = SessionLocal()
    ps = PredictionService(db=db, model=DEFAULT_MODEL)
    now = datetime.utcnow()
    rows = []
    variants_acc = {"team_only": [], "missing_only": [], "lineup_delta": [], "full_player_module": []}

    for mid in IDS:
        m = db.query(Match).filter(Match.id == mid).first()
        ko = m.match_date
        actual = f"{m.home_score}-{m.away_score}"
        outcome = _outcome(m.home_score, m.away_score)

        # validity prediksi PERSISTED (created_at vs KO)
        pp = db.query(Prediction).filter(Prediction.match_id == mid).all()
        p_created = min((p.created_at for p in pp), default=None)
        persisted_valid = ("FORWARD_VALID" if (p_created and ko and p_created <= ko)
                           else "BACKFILL_DIAGNOSTIC_ONLY")

        # REPLAY kode sekarang (exercise fitur). computed_at=now > KO → BACKFILL.
        res = ps.predict_by_match_id(mid, backtest=True, use_llm_turn1=True, persist=False)
        preds = res["predictions"]
        pm = res.get("player_module") or {}
        eval_validity = "BACKFILL_DIAGNOSTIC_ONLY"   # replay computed now & player stats leaky

        r1 = preds.get("1x2", {})
        rs1 = r1.get("reasoning", "") or ""
        # guard family detection
        def _supp(mk):
            return any(t in (preds.get(mk, {}).get("reasoning") or "") for t in _GUARD_TAGS)
        guard_fired = any(_supp(mk) for mk in preds)
        side_guard = any(_supp(mk) for mk in _SIDE)
        total_guard = _supp("over_under") or _supp("btts")
        totals_disagree = any("Totals-Disagree" in (preds.get(mk, {}).get("reasoning") or "")
                              for mk in ("over_under", "btts"))
        anchor_comp = r1.get("anchor_compression")
        # pre_anchor pick dari tag
        _m = re.search(r"pick_pre=(\w+)", rs1)
        pre_anchor_pick = (_m.group(1)[0].upper() if _m else None)
        prod_pick = _pick_letter(r1.get("prediction"))
        result = ("WIN" if prod_pick == outcome else "LOSE")

        # book_clv (butuh close snapshot)
        clv = compute_clv(mid, db)
        book_clv = None
        if clv:
            _c = clv.get("1x2") or {}
            book_clv = _c.get("book_clv_pp")

        # player 4-varian (rata-rata home+away saat ACTIVE)
        for side in ("home", "away"):
            sv = (pm.get(side) or {}).get("shadow_variants") or {}
            if (pm.get(side) or {}).get("status") == "ACTIVE":
                for k in variants_acc:
                    if k in sv:
                        variants_acc[k].append(sv[k])

        rows.append({
            "mid": mid, "ko": ko, "computed": now, "eval_validity": eval_validity,
            "persisted_valid": persisted_valid, "actual": actual, "outcome": outcome,
            "guard": guard_fired, "side_g": side_guard, "total_g": total_guard,
            "tot_dis": totals_disagree,
            "pm_h": (pm.get("home") or {}).get("status"), "pm_a": (pm.get("away") or {}).get("status"),
            "book_clv": book_clv, "anchor_comp": anchor_comp,
            "prod_pick": prod_pick, "pre_pick": pre_anchor_pick, "result": result,
            "fwb_delta": r1.get("fwb_shadow_delta"),
        })

    # ── A. TABLE ──
    print("\n" + "=" * 100 + "\nA. PER-MATCH\n" + "=" * 100)
    for r in rows:
        print(f"\nmatch {r['mid']} | KO={r['ko']} computed={r['computed']:%Y-%m-%d %H:%M}")
        print(f"  eval_validity={r['eval_validity']} (persisted_pred={r['persisted_valid']})")
        print(f"  actual={r['actual']} ({r['outcome']}) | guard_fired={r['guard']} "
              f"side_guard={r['side_g']} total_guard={r['total_g']} totals_disagree={r['tot_dis']}")
        print(f"  player_module: home={r['pm_h']} away={r['pm_a']}")
        print(f"  book_clv_pp={r['book_clv']} anchor_compression={r['anchor_comp']} "
              f"fwb_shadow_delta={r['fwb_delta']}")
        print(f"  production_pick={r['prod_pick']} pre_anchor_pick={r['pre_pick']} → result={r['result']}")

    # ── B. SUMMARY ──
    print("\n" + "=" * 100 + "\nB. SUMMARY (DIAGNOSTIC — bukan metrik performa)\n" + "=" * 100)
    nfwd = sum(1 for r in rows if r["eval_validity"] == "FORWARD_VALID")
    nbf = sum(1 for r in rows if r["eval_validity"] == "BACKFILL_DIAGNOSTIC_ONLY")
    n_persist_fwd = sum(1 for r in rows if r["persisted_valid"] == "FORWARD_VALID")
    acs = [r["anchor_comp"] for r in rows if r["anchor_comp"] is not None]
    bcs = [r["book_clv"] for r in rows if r["book_clv"] is not None]
    print(f"n FORWARD_VALID (replay ini): {nfwd}")
    print(f"n BACKFILL_DIAGNOSTIC_ONLY (replay ini): {nbf}")
    print(f"  (persisted predictions FORWARD_VALID: {n_persist_fwd}/6 — tapi PRE-feature, tak punya tag baru)")
    print(f"guard fired count: {sum(1 for r in rows if r['guard'])}")
    print(f"  side_guard: {sum(1 for r in rows if r['side_g'])} | total_guard: {sum(1 for r in rows if r['total_g'])}")
    print(f"totals disagreement count: {sum(1 for r in rows if r['tot_dis'])}")
    print(f"average anchor_compression: {round(sum(acs)/len(acs),2) if acs else 'n/a (no anchor)'} (n={len(acs)})")
    print(f"average book_clv_pp: {round(sum(bcs)/len(bcs),2) if bcs else 'n/a (no closing snapshot captured)'} (n={len(bcs)})")
    print("player module 4-varian (avg multiplier, tim ACTIVE):")
    for k, v in variants_acc.items():
        print(f"  {k:20} avg={round(sum(v)/len(v),4) if v else 'n/a':<8} (n={len(v)})")

    print("\nC. n=6 → DIAGNOSTIC ONLY. Tidak ada keputusan production dari batch ini.")


if __name__ == "__main__":
    main()
