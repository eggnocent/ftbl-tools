"""
Fase 0 (kalibrasi Player Module v3) — corpus extractor + audit → pm_corpus.json.

Dua sumber, dua kualitas:
  Sumber A (gold, forward)  : player_module_snapshot × matches — multiplier & fitur
                              PERSIS produksi (xG-based, base_lambda post-DC pre-module).
                              Dedupe per match; flag pit_clean (computed_at < kickoff).
  Sumber B (silver, historis): match finished ber-lineup yang FotMob-covered — fitur
                              pemain PIT goals-based dari recent_matches_json (ber-tanggal,
                              leak-free by construction; season_stats_json TIDAK dipakai
                              karena snapshot-sekarang = leaky utk match lampau).

Output pm_corpus.json:
  meta / audit  — ukuran korpus per sumber, liga, status (power eksplisit)
  source_a      — per team-side: base_lambda, z-features, shadow_variants, gol aktual
  source_b      — per team-side: team_base PIT, delta/missing PIT goals-based, gol aktual
  backfill_priority — tim yang bila di-scrape membuka match one-side-covered terbanyak
                      (input Fase 1)

Konsumen: pm_forward_eval.py (Sumber A), pm_glm_fit.py (A+B, fit terpisah per sumber).

Run: PYTHONPATH=. venv/bin/python -u pm_corpus.py
"""
import json
import logging
from collections import Counter, defaultdict

logging.disable(logging.INFO)

from backend.models.database import (SessionLocal, Match, MatchLineup,
                                     PlayerModuleSnapshot, PlayerStats)
from backend.core.math.player_module import _pos_group, _POS_BASELINE, _DEF_WEIGHT
from backend.services.prediction_service import PredictionService
from validate_lineup_concept import _parse, team_pit_goals, MIN_APP_PIT

MIN_RELIABLE = 8          # starter ber-PIT-g90 reliabel minimum utk row berkualitas penuh
_W_MIN_DENOM = 900.0      # shrinkage reliability — sama dengan player_module


# ── Sumber A: snapshot produksi ───────────────────────────────────────────────

def extract_source_a(db) -> list[dict]:
    snaps = (db.query(PlayerModuleSnapshot, Match)
             .join(Match, Match.id == PlayerModuleSnapshot.match_id)
             .filter(Match.status == "finished",
                     Match.home_score.isnot(None), Match.away_score.isnot(None))
             .all())

    # Dedupe per match: snapshot TERAKHIR yang pra-kickoff bila ada (pit_clean),
    # else snapshot terakhir apa pun (pit_clean=False — replay post-KO).
    by_match: dict[int, list] = defaultdict(list)
    for s, m in snaps:
        by_match[m.id].append((s, m))

    rows = []
    for mid, items in by_match.items():
        m = items[0][1]
        pre = [s for s, _ in items if s.computed_at and s.computed_at < m.match_date]
        pool = pre if pre else [s for s, _ in items]
        snap = max(pool, key=lambda s: s.computed_at or s.id)
        pit_clean = bool(pre)
        try:
            d = json.loads(snap.report_json or "{}")
        except Exception:
            continue
        if "player_module_status" not in d:   # skema lama (pre-v3) — tak punya fitur
            continue
        base = d.get("base_lambda") or {}
        variants = d.get("shadow_variants") or {}
        for side, opp in (("home", "away"), ("away", "home")):
            own, other = d.get(side) or {}, d.get(opp) or {}
            if base.get(side) is None:
                continue
            gf = m.home_score if side == "home" else m.away_score
            rows.append({
                "match_id": mid, "league": m.league,
                "match_date": str(m.match_date), "pit_clean": pit_clean,
                "side": side, "team": m.home_team if side == "home" else m.away_team,
                "status": own.get("status"),
                "coverage": own.get("coverage_score"),
                "base_lambda": base.get(side),
                "att_delta_z": own.get("att_delta_z"),
                "missing_att_z": own.get("missing_att_z"),
                "opp_missing_def_z": other.get("missing_def_z"),
                "opp_gk_absence": other.get("gk_absence_flag"),
                "opp_coverage": other.get("coverage_score"),
                "variants": variants.get(side) or own.get("shadow_variants"),
                "production_mult": own.get("production_with_player"),
                "goals": int(gf),
            })
    return rows


# ── Sumber B: historis PIT goals-based ────────────────────────────────────────

def _pit_player(rec_json: str | None, cutoff) -> dict | None:
    """Agregat PIT satu pemain dari match-log ber-tanggal (< cutoff, non-bench)."""
    try:
        log = json.loads(rec_json or "[]")
    except Exception:
        return None
    g = mins = apps = 0
    for e in log:
        t = (e.get("matchDate") or {}).get("utcTime")
        d = _parse(t) if t else None
        if d and d < cutoff and not e.get("onBench"):
            g += e.get("goals") or 0
            mins += e.get("minutesPlayed") or 0
            apps += 1
    if apps < MIN_APP_PIT or mins < 90:
        return None
    return {"g90": g / mins * 90, "mins": mins, "apps": apps,
            "rel": mins / (mins + _W_MIN_DENOM)}


def _squad_pos_baseline(squad_rows, cutoff) -> dict[str, float]:
    """Baseline g90 PIT per posisi dari seluruh skuad FotMob tim (mins PIT ≥270)."""
    vals: dict[str, list[float]] = defaultdict(list)
    for r in squad_rows:
        p = _pit_player(r.recent_matches_json, cutoff)
        if p and p["mins"] >= 270:
            vals[_pos_group(r.position)].append(p["g90"])
    # fallback konstanta modul (xG-impact scale ≈ g90 scale utk cold-start; ditandai)
    return {grp: (sum(v) / len(v) if v else _POS_BASELINE[grp])
            for grp, v in ((g, vals.get(g, [])) for g in ("FWD", "MID", "DEF", "GK"))}


def _side_features_pit(svc, db, team: str, starting: list, missing: list, cutoff,
                       squad_cache: dict) -> dict | None:
    players = svc._join_lineup_player_stats(starting, missing, team)
    if not players:
        return None
    if team not in squad_cache:
        squad_rows = db.query(PlayerStats).filter(
            PlayerStats.source == "fotmob", PlayerStats.team_name == team).all()
        squad_cache[team] = (_squad_pos_baseline(squad_rows, cutoff), len(squad_rows))
    baseline, squad_n = squad_cache[team]

    att_delta = 0.0
    n_rel = 0
    for p in [p for p in players if p.get("is_starting")]:
        pit = _pit_player(p.get("recent_matches_json"), cutoff)
        if pit is None:
            continue
        n_rel += 1
        grp = _pos_group(p.get("position"))
        exp_min = min(90.0, pit["mins"] / pit["apps"])
        att_delta += (pit["g90"] - baseline[grp]) * exp_min / 90.0

    miss_att = miss_def = 0.0
    gk_absence = 0
    for p in [p for p in players if not p.get("is_starting")]:
        pit = _pit_player(p.get("recent_matches_json"), cutoff)
        if pit is None:
            continue
        grp = _pos_group(p.get("position"))
        replacement = baseline[grp] * 0.5          # tanpa bench PIT → fallback modul
        miss_att += max(0.0, pit["g90"] - replacement) * pit["rel"]
        miss_def += _DEF_WEIGHT.get(grp, 0.0) * pit["rel"]
        if grp == "GK" and pit["rel"] >= 0.4:
            gk_absence = 1

    tb = team_pit_goals(db, team, cutoff)
    if tb is None or tb <= 0:
        return None
    return {"team_base": round(tb, 3), "att_delta": round(att_delta, 4),
            "miss_att": round(miss_att, 4), "miss_def": round(miss_def, 4),
            "gk_absence": gk_absence, "n_reliable": n_rel,
            "n_joined": len(players), "squad_n": squad_n}


def extract_source_b(db) -> tuple[list[dict], list[dict]]:
    """Return (rows, one_side_info utk backfill priority)."""
    svc = PredictionService(db=db)
    fm_teams = {r[0] for r in db.query(PlayerStats.team_name)
                .filter(PlayerStats.source == "fotmob").distinct()}

    q = (db.query(Match, MatchLineup)
         .join(MatchLineup, MatchLineup.match_id == Match.id)
         .filter(Match.status == "finished",
                 Match.home_score.isnot(None), Match.away_score.isnot(None),
                 MatchLineup.home_starting.isnot(None))
         .all())

    rows, one_side = [], []
    squad_cache: dict = {}
    for m, lu in q:
        h_cov, a_cov = m.home_team in fm_teams, m.away_team in fm_teams
        if not (h_cov or a_cov):
            continue
        if h_cov != a_cov:
            one_side.append({"match_id": m.id, "league": m.league,
                             "missing_team": m.away_team if h_cov else m.home_team})
        try:
            h_start = json.loads(lu.home_starting or "[]")
            a_start = json.loads(lu.away_starting or "[]")
            h_miss = json.loads(lu.home_missing or "[]")
            a_miss = json.loads(lu.away_missing or "[]")
        except Exception:
            continue
        if len(h_start) < 10 or len(a_start) < 10:
            continue
        cutoff = m.match_date
        sides = {}
        for side, team, start, miss, cov in (
                ("home", m.home_team, h_start, h_miss, h_cov),
                ("away", m.away_team, a_start, a_miss, a_cov)):
            sides[side] = (_side_features_pit(svc, db, team, start, miss, cutoff, squad_cache)
                           if cov else None)
        for side, opp in (("home", "away"), ("away", "home")):
            own = sides[side]
            if own is None:
                continue
            other = sides[opp] or {}
            gf = m.home_score if side == "home" else m.away_score
            rows.append({
                "match_id": m.id, "league": m.league, "match_date": str(m.match_date),
                "side": side, "team": m.home_team if side == "home" else m.away_team,
                "goals": int(gf), "reliable": own["n_reliable"] >= MIN_RELIABLE,
                **own,
                "opp_miss_def": other.get("miss_def"),
                "opp_gk_absence": other.get("gk_absence"),
                "opp_covered": sides[opp] is not None,
            })
    return rows, one_side


# ── Audit + backfill priority ────────────────────────────────────────────────

def main():
    db = SessionLocal()
    try:
        src_a = extract_source_a(db)
        src_b, one_side = extract_source_b(db)
    finally:
        db.close()

    unlock = Counter(o["missing_team"] for o in one_side)
    backfill = [{"team": t, "matches_unlocked": n} for t, n in unlock.most_common()]

    audit = {
        "source_a": {
            "team_obs": len(src_a),
            "matches": len({r["match_id"] for r in src_a}),
            "pit_clean_obs": sum(1 for r in src_a if r["pit_clean"]),
            "by_status": dict(Counter(r["status"] for r in src_a)),
            "by_league": dict(Counter(r["league"] for r in src_a)),
        },
        "source_b": {
            "team_obs": len(src_b),
            "matches": len({r["match_id"] for r in src_b}),
            "reliable_obs": sum(1 for r in src_b if r["reliable"]),
            "both_side_obs": sum(1 for r in src_b if r["opp_covered"]),
            "by_league": dict(Counter(r["league"] for r in src_b)),
        },
        "one_side_matches": len(one_side),
        "backfill_teams": len(backfill),
    }

    out = {"meta": {"generated_by": "pm_corpus.py", "min_reliable": MIN_RELIABLE},
           "audit": audit, "source_a": src_a, "source_b": src_b,
           "backfill_priority": backfill}
    with open("pm_corpus.json", "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)

    print(json.dumps(audit, indent=2, ensure_ascii=False))
    print("\nTop backfill priority:")
    for b in backfill[:15]:
        print(f"  {b['team']}: unlock {b['matches_unlocked']} match")
    print("\n→ pm_corpus.json")


if __name__ == "__main__":
    main()
