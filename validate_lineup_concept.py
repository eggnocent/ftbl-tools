"""
#3 Opsi B — Validasi KONSEP lineup→λ secara LEAK-FREE (match-log PIT).

Pertanyaan: apakah proyeksi kekuatan dari XI AKTUAL (Σ goals/90 pemain, point-in-time
dari match-log < kickoff) membawa sinyal INKREMENTAL untuk gol tim di match itu, di atas
baseline form tim? Kalau goals-based saja TAK menang → versi xG (8c) juga meragukan.

Leak-free by construction: tiap statistik pemain dihitung HANYA dari match log dengan
matchDate < kickoff match yang diuji (recent_matches_json FotMob punya tanggal).

Metode:
- team_base = rata2 gol tim di N match terakhir SEBELUM cutoff (dari Match DB, PIT).
- lineup_proj = Σ goals/90 PIT starter reliabel (≥3 app sebelum cutoff). Gate ≥8 reliabel.
- Uji: korelasi (lineup_proj − team_base) vs (actual − team_base) → sinyal inkremental?
  + MAE: predict=team_base vs blend(w) vs lineup_proj.

Run: PYTHONPATH=. venv/bin/python validate_lineup_concept.py
"""
import json
import logging
import statistics as st
from datetime import datetime

logging.disable(logging.INFO)

from sqlalchemy import or_
from backend.models.database import SessionLocal, Match, MatchLineup
from backend.services.prediction_service import PredictionService

MIN_RELIABLE = 8
MIN_APP_PIT = 3


def _parse(t):
    try:
        return datetime.fromisoformat(t.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def team_pit_goals(db, team, cutoff, n=10):
    ms = (db.query(Match)
          .filter(Match.status == "finished", Match.match_date < cutoff,
                  Match.home_score.isnot(None),
                  or_(Match.home_team == team, Match.away_team == team))
          .order_by(Match.match_date.desc()).limit(n).all())
    goals = [(m.home_score if m.home_team == team else m.away_score) for m in ms]
    return st.mean(goals) if goals else None


def player_pit_g90(rec_json, cutoff):
    g = mins = app = 0
    for m in json.loads(rec_json or "[]"):
        t = (m.get("matchDate") or {}).get("utcTime")
        d = _parse(t) if t else None
        if d and d < cutoff and not m.get("onBench"):
            g += m.get("goals") or 0
            mins += m.get("minutesPlayed") or 0
            app += 1
    if app < MIN_APP_PIT or mins < 90:
        return None
    return g / mins * 90


def lineup_proj_pit(players, cutoff):
    """Σ goals/90 PIT starter reliabel. Return (proj, n_reliable)."""
    vals = []
    for p in (players or []):
        if not p.get("is_starting"):
            continue
        v = player_pit_g90(p.get("recent_matches_json"), cutoff)
        if v is not None:
            vals.append(v)
    return (round(sum(vals), 3), len(vals)) if vals else (None, 0)


# Pilot set (scraped). Bisa di-extend saat scrape lebih banyak match.
PILOT_IDS = [21403, 21404, 21405, 21406, 21391, 21408, 21386, 20164, 20282, 20316, 20281, 20314]


def main():
    db = SessionLocal()
    svc = PredictionService(db=db)
    rows = (db.query(Match, MatchLineup).join(MatchLineup, MatchLineup.match_id == Match.id)
            .filter(Match.id.in_(PILOT_IDS),
                    Match.status == "finished", Match.home_score.isnot(None),
                    MatchLineup.home_starting.isnot(None)).all())
    recs = []   # (actual, team_base, lineup_proj, n_rel, label)
    n_cov = 0
    for m, lu in rows:
        cutoff = m.match_date
        for side, team, actual in (("home", m.home_team, m.home_score),
                                   ("away", m.away_team, m.away_score)):
            starting = json.loads((lu.home_starting if side == "home" else lu.away_starting) or "[]")
            if len(starting) < 10:
                continue
            players = svc._join_lineup_player_stats(starting, [], team)
            if not players:
                continue
            proj, n_rel = lineup_proj_pit(players, cutoff)
            if proj is None or n_rel < MIN_RELIABLE:
                continue
            tb = team_pit_goals(db, team, cutoff)
            if tb is None:
                continue
            n_cov += 1
            recs.append((float(actual), float(tb), float(proj), n_rel, f"{team[:18]} @{m.id}"))

    print(f"Coverage (team-rows lolos gate ≥{MIN_RELIABLE} reliabel + team_base): {n_cov}")
    if len(recs) < 8:
        print("Sampel terlalu kecil utk kesimpulan — scrape lebih banyak finished match dulu.")
        for r in recs:
            print(f"  {r[4]}: actual={r[0]} team_base={r[1]:.2f} lineup_proj={r[2]:.2f} (n={r[3]})")
        return

    actual = [r[0] for r in recs]
    base = [r[1] for r in recs]
    proj = [r[2] for r in recs]
    n = len(recs)

    # 1) Sinyal inkremental: korelasi deviasi
    dev_proj = [proj[i] - base[i] for i in range(n)]
    dev_act = [actual[i] - base[i] for i in range(n)]
    try:
        corr = st.correlation(dev_proj, dev_act)
    except Exception:
        corr = float("nan")
    print(f"\n[Sinyal inkremental] corr( lineup_proj−team_base , actual−team_base ) = {corr:+.3f}  (n={n})")
    print("  >0 = saat XI proyeksi di atas baseline tim, tim benar2 cetak lebih → lineup PUNYA sinyal inkremental")

    # 2) MAE: baseline vs blend(w) vs lineup-only
    def mae(pred):
        return sum(abs(pred[i] - actual[i]) for i in range(n)) / n
    print(f"\n[MAE vs gol aktual]")
    print(f"  team_base saja : {mae(base):.3f}")
    for w in (0.15, 0.30, 0.50):
        blend = [(1 - w) * base[i] + w * proj[i] for i in range(n)]
        print(f"  blend w={w:.2f}   : {mae(blend):.3f}")
    print(f"  lineup_proj saja: {mae(proj):.3f}")
    print(f"\n  mean actual={st.mean(actual):.2f} | mean team_base={st.mean(base):.2f} | mean lineup_proj={st.mean(proj):.2f}")


if __name__ == "__main__":
    main()
