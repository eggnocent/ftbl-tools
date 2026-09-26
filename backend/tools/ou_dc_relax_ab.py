"""A/B λ FINAL: melonggarkan gate DC (thr 3 vs 6) khusus MLS+Russian.
Jalankan prediksi math-only utk match selesai, bandingkan pick O/U + ROI/Brier."""
import os
import sys

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from dotenv import load_dotenv
load_dotenv("/home/egnooc/Documents/footballTools/.env")
os.environ["PREMATCH_TEMPORAL_GATE_OFF"] = "1"

from sqlalchemy.orm.attributes import set_committed_value  # noqa: E402
from backend.models.database import SessionLocal, Match  # noqa: E402
from backend.services import market_service as ms  # noqa: E402
from backend.services.prediction_service import PredictionService  # noqa: E402
from backend.core.math import dc_ratings as dcr  # noqa: E402

LIG = ["MLS", "Russian Premier League"]
# isolasi efek gate DC: matikan arm block/suppress; floor = unfloor (Arm 2)
ms._OU_SUPPRESS_LINES_CFG = set()
ms._OU_LEAGUE_BLOCK_CFG = set()
ms._OU_EDGE_FLOOR_CFG = -999.0

db = SessionLocal()
ms_list = []
for lg in LIG:
    ms_list += [m for m in db.query(Match).filter(
        Match.league == lg, Match.status == "finished",
        Match.home_score.isnot(None), Match.away_score.isnot(None),
    ).order_by(Match.match_date.desc()).limit(60).all()]
print(f"[i] {len(ms_list)} match (MLS+Russian)", flush=True)


def run_batch(matches, threshold):
    dcr.DC_MAX_SCHEDULE_IMBALANCE = threshold
    dcr._cache.clear()
    out = []
    for m in matches:
        s2 = SessionLocal()
        mm = s2.query(Match).filter(Match.id == m.id).first()
        orig = mm.status
        set_committed_value(mm, "status", "scheduled")
        try:
            svc = PredictionService(db=s2, model=None, log_queue=None)
            r = svc.predict_by_match_id(m.id, backtest=False, use_llm_turn1=False, persist=False)
        except Exception as e:
            s2.close(); continue
        finally:
            set_committed_value(mm, "status", orig)
        s2.close()
        ou = (r.get("predictions") or {}).get("over_under") or {}
        d, ln = ou.get("prediction"), ou.get("line")
        total = int(m.home_score) + int(m.away_score)
        win = None
        if d and ln is not None:
            ln = float(ln)
            win = (total > ln) if d == "Over" else (total < ln)
        odds = ou.get("entry_odds")
        roi = (((odds - 1) if win else -1.0) if (odds and win is not None) else None)
        brier = ((float(ou.get("model_pct")) / 100 - (1 if win else 0)) ** 2
                 if (ou.get("model_pct") is not None and win is not None) else None)
        out.append({"mid": m.id, "lg": m.league, "pick": d, "line": ln, "win": win,
                    "odds": odds, "roi": roi, "brier": brier, "edge": ou.get("edge")})
    return out


A = run_batch(ms_list, 3)
B = run_batch(ms_list, 6)


def agg(label, rows):
    n = len(rows)
    wins = sum(1 for r in rows if r["win"])
    rois = [r["roi"] for r in rows if r["roi"] is not None]
    briers = [r["brier"] for r in rows if r["brier"] is not None]
    print(f"{label:<16} n={n:<3} win={100*wins/n if n else 0:>5.1f}% "
          f"ROI={100*sum(rois)/len(rois) if rois else 0:>+6.1f}%(n{len(rois)}) "
          f"Brier={sum(briers)/len(briers) if briers else 0:.4f}")


print("\n=== λ FINAL A/B (gate DC 3 vs 6, MLS+Russian) ===")
agg("gate=3 (baseline)", A)
agg("gate=6 (relaxed)", B)
flip = 0
for a, b in zip(A, B):
    if (a["pick"], a["line"]) != (b["pick"], b["line"]):
        flip += 1
print(f"\npick O/U berubah: {flip}/{len(A)}")
if flip:
    fb = [b for a, b in zip(A, B) if (a["pick"], a["line"]) != (b["pick"], b["line"])]
    fa = [a for a, b in zip(A, B) if (a["pick"], a["line"]) != (b["pick"], b["line"])]
    agg("  flip: baseline", fa)
    agg("  flip: relaxed", fb)
