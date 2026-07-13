"""
Audit orientasi odds historis — deteksi match yang odds-nya tersimpan TERBALIK
(event Sofascore home/away kebalik vs Match kita; fuzzy matcher menerima swapped
tanpa flip — bug sudah difix forward di odds_service, ini audit data lama).

Desain hemat-request (IP baru pulih): audit PENUH strata risiko tinggi (NT + cup)
+ SAMPEL acak 100 liga (0 temuan → 95% CI upper ~3% → risiko liga negligible).

Usage:
  venv/bin/python audit_odds_orientation.py            # report only
  venv/bin/python audit_odds_orientation.py --fix      # flip MatchOdds + snapshot Prediction
"""
import json
import random
import sys
from difflib import SequenceMatcher

from backend.models.database import SessionLocal, Match, MatchOdds, MatchLineup, Prediction
from backend.scraper.espn import NT_COMPETITIONS
from backend.services.prediction_service import _CUP_LEAGUES
from backend.services.odds_service import _flip_market_orientation, _SIDE_DEPENDENT_MARKETS
from backend.scraper.sofascore_http import make_session, api_get, SofascoreChallengeError

LEAGUE_SAMPLE = 100
random.seed(42)


def _sim(a: str, b: str) -> float:
    a, b = a.lower().strip(), b.lower().strip()
    r = SequenceMatcher(None, a, b).ratio()
    if a in b or b in a:
        r = max(r, 0.85)
    return r


def flip_stored_odds(db, match_id: int) -> int:
    """Flip baris MatchOdds in-place (pakai logika sama dgn odds_service)."""
    rows = db.query(MatchOdds).filter(MatchOdds.match_id == match_id).all()
    n = 0
    for r in rows:
        if r.market in _SIDE_DEPENDENT_MARKETS:
            r.home_odds, r.away_odds = r.away_odds, r.home_odds
            if r.market == "spreads" and r.handicap_line is not None:
                r.handicap_line = -float(r.handicap_line)
            n += 1
    db.commit()
    return n


def flip_pred_snapshots(db, match_id: int) -> int:
    """Flip implied_home/away (+line sign spreads) di odds_at_prediction/odds_at_close."""
    preds = db.query(Prediction).filter(Prediction.match_id == match_id).all()
    n = 0
    for p in preds:
        changed = False
        for attr in ("odds_at_prediction", "odds_at_close"):
            raw = getattr(p, attr)
            if not raw:
                continue
            try:
                snap = json.loads(raw)
            except (ValueError, TypeError):
                continue
            for mk in ("h2h", "spreads"):
                d = snap.get(mk)
                if isinstance(d, dict):
                    if "implied_home" in d and "implied_away" in d:
                        d["implied_home"], d["implied_away"] = d["implied_away"], d["implied_home"]
                        changed = True
                    if mk == "spreads" and d.get("line") is not None:
                        try:
                            d["line"] = -float(d["line"])
                        except (ValueError, TypeError):
                            pass
            if changed:
                setattr(p, attr, json.dumps(snap, ensure_ascii=False))
        if changed:
            n += 1
    db.commit()
    return n


def main():
    fix = "--fix" in sys.argv
    db = SessionLocal()
    nt = set(NT_COMPETITIONS)

    ids = [r[0] for r in db.query(MatchOdds.match_id).distinct().all()]
    lus = {l.match_id: l.sofascore_event_id
           for l in db.query(MatchLineup).filter(MatchLineup.match_id.in_(ids)).all()
           if l.sofascore_event_id}
    ms = {m.id: m for m in db.query(Match).filter(Match.id.in_(ids)).all()}

    hi_risk, league_pool = [], []
    for mid in ids:
        m = ms.get(mid)
        if not m or mid not in lus:
            continue
        (hi_risk if (m.league in nt or m.league in _CUP_LEAGUES) else league_pool).append(mid)
    league_sample = random.sample(league_pool, min(LEAGUE_SAMPLE, len(league_pool)))
    targets = hi_risk + league_sample
    print(f"Audit: {len(hi_risk)} NT/cup (full) + {len(league_sample)} liga (sample dari {len(league_pool)})"
          f" = {len(targets)} API calls | fix={fix}\n")

    # Resumable: progress disimpan inkremental; challenge → tidur 10 mnt → probe → lanjut.
    import os, time
    PROG = "logs/audit_orientation_progress.json"
    done: dict = {}
    if os.path.exists(PROG):
        done = json.load(open(PROG))
        print(f"resume: {len(done)} sudah dicek sebelumnya")
    swapped = [int(k) for k, v in done.items() if v == "swapped"]
    unsure = [int(k) for k, v in done.items() if v == "unsure"]
    errors = sum(1 for v in done.values() if v == "error")
    MAX_WAIT_ROUNDS = 8  # 8 × 10 mnt = max ~80 mnt nunggu recovery

    pending = [mid for mid in targets if str(mid) not in done]
    wait_rounds = 0
    session = make_session()
    i = 0
    while pending and wait_rounds < MAX_WAIT_ROUNDS:
        mid = pending[0]
        m = ms[mid]
        try:
            ev = (api_get(session, f"/event/{lus[mid]}") or {}).get("event") or {}
        except SofascoreChallengeError:
            wait_rounds += 1
            print(f"  [challenge] tidur 10 mnt (round {wait_rounds}/{MAX_WAIT_ROUNDS}, sisa {len(pending)})...")
            try:
                session.close()
            except Exception:
                pass
            time.sleep(600)
            session = make_session()
            continue
        pending.pop(0)
        i += 1
        sh = (ev.get("homeTeam") or {}).get("name") or ""
        sa = (ev.get("awayTeam") or {}).get("name") or ""
        if not sh:
            errors += 1
            done[str(mid)] = "error"
        else:
            normal = _sim(m.home_team, sh) + _sim(m.away_team, sa)
            swap = _sim(m.home_team, sa) + _sim(m.away_team, sh)
            if swap > normal + 0.1:
                swapped.append(mid)
                done[str(mid)] = "swapped"
                print(f"  SWAPPED [{m.league[:20]:20s}] {m.home_team} vs {m.away_team} "
                      f"(sofa: {sh} vs {sa}) match_id={mid}")
            elif abs(swap - normal) <= 0.1:
                unsure.append(mid)
                done[str(mid)] = "unsure"
                print(f"  UNSURE  [{m.league[:20]:20s}] {m.home_team} vs {m.away_team} (sofa: {sh} vs {sa})")
            else:
                done[str(mid)] = "ok"
        if i % 10 == 0:
            json.dump(done, open(PROG, "w"))
            print(f"  ... {len(done)}/{len(targets)} (swapped={len(swapped)})")
    json.dump(done, open(PROG, "w"))
    if pending:
        print(f"\nBELUM TUNTAS: {len(pending)} tersisa (IP belum pulih setelah {wait_rounds} round) — "
              f"jalankan ulang nanti, progress tersimpan")

    n_hi = len([x for x in swapped if x in set(hi_risk)])
    n_lg = len(swapped) - n_hi
    print(f"\nHASIL: swapped={len(swapped)} (NT/cup: {n_hi}, liga-sample: {n_lg}) "
          f"| unsure={len(unsure)} | errors={errors}")
    if not pending and n_lg == 0 and len(league_sample) >= 50:
        print(f"Liga sample {len(league_sample)}: 0 swapped → 95% CI upper ≈ {3.0 * 100 / len(league_sample):.1f}% — risiko liga negligible")

    if fix and swapped:
        print("\nFIXING...")
        for mid in swapped:
            n_odds = flip_stored_odds(db, mid)
            n_snap = flip_pred_snapshots(db, mid)
            print(f"  match {mid}: {n_odds} baris odds di-flip, {n_snap} prediction snapshot di-flip")
    elif swapped:
        print("\n(report-only — jalankan dengan --fix untuk memperbaiki)")

    json.dump({"swapped": swapped, "unsure": unsure,
               "hi_risk_audited": len(hi_risk), "league_sampled": len(league_sample)},
              open("logs/audit_orientation.json", "w"), indent=2)
    print("→ logs/audit_orientation.json")


if __name__ == "__main__":
    main()
