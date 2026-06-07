"""
NT (National Team) stats recomputation service.

Moved from scrape_nt_all.py to allow import from routes.py without
sys.path manipulation. No external HTTP calls — reads/writes DB only.
"""
import logging
import statistics

from backend.models.database import Match, TeamStats
from backend.scraper.espn import NT_COMPETITIONS

logger = logging.getLogger(__name__)

# Competition importance weights for NT stats aggregation.
# Friendlies excluded (weight=0): high rotation, no competitive incentive → pure noise.
# Nations League 0.75: weaker opposition pool than WC/continental tournaments.
_COMP_WEIGHTS: dict[str, float] = {
    "FIFA World Cup":           1.0,
    "UEFA WC Qualifiers":       1.0,
    "CONMEBOL WC Qualifiers":   1.0,
    "CONCACAF WC Qualifiers":   1.0,
    "AFC WC Qualifiers":        1.0,
    "CAF WC Qualifiers":        1.0,
    "Copa America":             1.0,
    "EURO":                     1.0,
    "Africa Cup of Nations":    1.0,
    "AFC Asian Cup":            1.0,
    "UEFA Nations League":      0.75,
    "CONCACAF Nations League":  0.75,
    "FIFA Friendlies":          0.0,
}


def _compute_synthetic_xg(team_name: str, db) -> float | None:
    """Compute synthetic xG/match from Sofascore shots data.

    Conversion rates (Brier 2014 / Opta model):
    - Big chances: 0.38 xG  (1v1, unmarked close range — ~55% on target)
    - Regular shots on target (excl. BC): 0.12 xG
    - Off-target + blocked (excl. BC): 0.03 xG

    Returns synthetic xG per match, or None if no Sofascore shots data available.
    """
    rows = db.query(TeamStats).filter(
        TeamStats.team_name == team_name,
        TeamStats.avg_shots.isnot(None),
        TeamStats.avg_shots > 0,
        TeamStats.season.is_(None),
    ).all()

    if not rows:
        return None

    total_mp = sum(r.matches_played or 0 for r in rows)
    if total_mp == 0:
        return None

    w_sot   = sum((r.avg_shots_on_target or 0) * (r.matches_played or 0) for r in rows) / total_mp
    w_shots = sum((r.avg_shots          or 0) * (r.matches_played or 0) for r in rows) / total_mp
    w_bc    = sum((r.sc_big_chances_pm  or 0) * (r.matches_played or 0) for r in rows) / total_mp

    if w_shots <= 0:
        return None

    bc_on_target  = w_bc * 0.55
    bc_off_target = w_bc * 0.45
    regular_sot   = max(0, w_sot - bc_on_target)
    regular_off   = max(0, (w_shots - w_sot) - bc_off_target)

    xg = w_bc * 0.38 + regular_sot * 0.12 + regular_off * 0.03
    return round(xg, 3) if xg > 0 else None


def recompute_nt_stats(db) -> int:
    """Recompute NT TeamStats from finished matches in DB.

    Aggregates across all NT competitions using importance weights.
    Upserts a single TeamStats row per team with season='NT'.
    Returns number of teams saved/updated.
    """
    nt_leagues = list(NT_COMPETITIONS.keys())
    finished_matches = db.query(Match).filter(
        Match.league.in_(nt_leagues),
        Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()

    logger.info(f"[NT] Recomputing stats from {len(finished_matches)} finished NT matches")

    team_data: dict[str, list[dict]] = {}
    skipped_friendly = 0

    for m in finished_matches:
        w = _COMP_WEIGHTS.get(m.league, 0.5)
        if w == 0:
            skipped_friendly += 1
            continue

        try:
            hs, as_ = int(m.home_score), int(m.away_score)
        except (TypeError, ValueError):
            continue

        for is_home, gf, ga in [(True, hs, as_), (False, as_, hs)]:
            team = m.home_team if is_home else m.away_team
            result = "W" if gf > ga else ("D" if gf == ga else "L")
            team_data.setdefault(team, []).append({
                "gf": gf, "ga": ga, "is_home": is_home,
                "result": result, "date": m.match_date, "comp": m.league, "weight": w,
            })

    logger.info(f"[NT] Skipped {skipped_friendly} friendly matches (weight=0)")

    saved = 0
    for team, matches in team_data.items():
        if len(matches) < 2:
            continue

        matches.sort(key=lambda x: x["date"] or "")
        total  = len(matches)
        sum_w  = sum(m["weight"] for m in matches)

        avg_gf = round(sum(m["gf"] * m["weight"] for m in matches) / sum_w, 2)
        avg_ga = round(sum(m["ga"] * m["weight"] for m in matches) / sum_w, 2)
        form   = "".join(m["result"] for m in matches[-5:])

        home_m = [m for m in matches if m["is_home"]]
        away_m = [m for m in matches if not m["is_home"]]
        sum_w_h = sum(m["weight"] for m in home_m) or 1
        sum_w_a = sum(m["weight"] for m in away_m) or 1

        gf_home = round(sum(m["gf"] * m["weight"] for m in home_m) / sum_w_h, 2) if home_m else avg_gf
        ga_home = round(sum(m["ga"] * m["weight"] for m in home_m) / sum_w_h, 2) if home_m else avg_ga
        gf_away = round(sum(m["gf"] * m["weight"] for m in away_m) / sum_w_a, 2) if away_m else avg_gf
        ga_away = round(sum(m["ga"] * m["weight"] for m in away_m) / sum_w_a, 2) if away_m else avg_ga

        l5     = matches[-5:]
        l5_gf  = round(sum(m["gf"] for m in l5) / len(l5), 2)
        l5_ga  = round(sum(m["ga"] for m in l5) / len(l5), 2)

        gf_list = [m["gf"] for m in matches]
        ga_list = [m["ga"] for m in matches]
        var_gf  = round(statistics.variance(gf_list), 3) if total >= 5 else None
        var_ga  = round(statistics.variance(ga_list), 3) if total >= 5 else None

        comps_seen     = list(set(m["comp"] for m in matches))
        primary_league = comps_seen[0] if len(comps_seen) == 1 else "National Team"

        existing = db.query(TeamStats).filter(
            TeamStats.team_name == team,
            TeamStats.season == "NT",
        ).first()

        if existing:
            ts = existing
        else:
            ts = TeamStats(team_name=team, league=primary_league, season="NT")
            db.add(ts)

        ts.avg_goals_for   = avg_gf
        ts.avg_goals_against = avg_ga
        ts.form            = form
        ts.matches_played  = total
        ts.gf_home_pm      = gf_home
        ts.ga_home_pm      = ga_home
        ts.gf_away_pm      = gf_away
        ts.ga_away_pm      = ga_away

        syn_xg = _compute_synthetic_xg(team, db)
        if syn_xg is not None:
            ts.xg_per_match  = syn_xg
            ratio = avg_gf or 1
            ts.xg_home_pm    = round(syn_xg * (gf_home / ratio), 3)
            ts.xg_away_pm    = round(syn_xg * (gf_away / ratio), 3)

            sc_rows = db.query(TeamStats).filter(
                TeamStats.team_name == team,
                TeamStats.avg_shots.isnot(None),
                TeamStats.avg_shots > 0,
                TeamStats.season.is_(None),
            ).all()
            sc_mp = sum(r.matches_played or 0 for r in sc_rows)
            if sc_mp > 0:
                ts.avg_shots           = round(sum((r.avg_shots or 0) * (r.matches_played or 0) for r in sc_rows) / sc_mp, 2)
                ts.avg_shots_on_target = round(sum((r.avg_shots_on_target or 0) * (r.matches_played or 0) for r in sc_rows) / sc_mp, 2)
        else:
            ts.xg_per_match  = avg_gf
            ts.xg_home_pm    = gf_home
            ts.xg_away_pm    = gf_away

        ts.xga_per_match  = avg_ga
        ts.xga_home_pm    = ga_home
        ts.xga_away_pm    = ga_away
        ts.xg_last5       = l5_gf
        ts.xga_last5      = l5_ga
        ts.var_goals_overall = var_gf
        ts.var_goals_home    = var_gf
        ts.var_goals_away    = var_ga

        saved += 1

    db.commit()

    syn_count = db.query(TeamStats).filter(
        TeamStats.season == "NT",
        TeamStats.xg_per_match != TeamStats.avg_goals_for,
    ).count()
    logger.info(
        f"[NT] Saved/updated {saved} team stats "
        f"(synthetic xG: {syn_count}, goals proxy: {saved - syn_count})"
    )
    return saved
