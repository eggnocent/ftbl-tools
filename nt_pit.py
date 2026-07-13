"""
Point-in-time (PIT) NT team stats — anti-leakage untuk backtest jujur.

Hitung kekuatan tim NT *seperti yang diketahui SEBELUM* tanggal match (cutoff),
murni dari Match log (skor+tanggal per-match = ground truth, bukan agregat
Sofascore full-tournament yang bocor). xG = goals-proxy (per-match shots tak
tersedia point-in-time). Possession/shots sengaja TIDAK diisi (tak bisa
di-PIT-kan tanpa MatchStatistics per-match yang lengkap → kalau diisi malah
bocor lagi).

Dipakai backtest_nt_pit.py: upsert baris sentinel season="NT_PIT" league=<comp>
sebelum tiap prediksi; `_query_team_stats` otomatis prefer baris ini (season
tertinggi). Hapus semua NT_PIT setelah backtest → baris produksi utuh.
"""
import statistics

from backend.models.database import Match, TeamStats
from backend.scraper.espn import NT_COMPETITIONS
from backend.services.nt_service import _COMP_WEIGHTS

_NT_LEAGUES = list(NT_COMPETITIONS.keys())

# Field PIT yang ditulis ke baris NT_PIT (semua di-derive dari goals).
PIT_FIELDS = (
    "avg_goals_for", "avg_goals_against", "form", "matches_played",
    "gf_home_pm", "ga_home_pm", "gf_away_pm", "ga_away_pm",
    "xg_per_match", "xga_per_match",
    "xg_home_pm", "xga_home_pm", "xg_away_pm", "xga_away_pm",
    "xg_last5", "xga_last5",
    "var_goals_overall", "var_goals_home", "var_goals_away",
)


def _team_history(db, team: str, cutoff):
    """Semua match NT tim ini (kedua venue) dengan date < cutoff, weighted.
    Friendlies (weight 0) di-exclude — konsisten dgn recompute_nt_stats."""
    rows = db.query(Match).filter(
        Match.league.in_(_NT_LEAGUES),
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.match_date < cutoff,
        (Match.home_team == team) | (Match.away_team == team),
    ).all()

    hist = []
    for m in rows:
        w = _COMP_WEIGHTS.get(m.league, 0.5)
        if w == 0:
            continue
        try:
            hs, as_ = int(m.home_score), int(m.away_score)
        except (TypeError, ValueError):
            continue
        is_home = (m.home_team == team)
        gf, ga = (hs, as_) if is_home else (as_, hs)
        hist.append({
            "gf": gf, "ga": ga, "is_home": is_home,
            "result": "W" if gf > ga else ("D" if gf == ga else "L"),
            "date": m.match_date, "weight": w,
        })
    hist.sort(key=lambda x: x["date"] or "")
    return hist


def compute_pit_stats(db, team: str, cutoff, min_matches: int = 3) -> dict | None:
    """Dict field PIT untuk tim as-of cutoff, atau None jika histori < min_matches.
    Mirror math recompute_nt_stats (weighted) tapi single-team + cutoff + xG=proxy."""
    matches = _team_history(db, team, cutoff)
    if len(matches) < min_matches:
        return None

    total = len(matches)
    sum_w = sum(m["weight"] for m in matches) or 1
    avg_gf = round(sum(m["gf"] * m["weight"] for m in matches) / sum_w, 2)
    avg_ga = round(sum(m["ga"] * m["weight"] for m in matches) / sum_w, 2)
    form = "".join(m["result"] for m in matches[-5:])

    home_m = [m for m in matches if m["is_home"]]
    away_m = [m for m in matches if not m["is_home"]]
    sw_h = sum(m["weight"] for m in home_m) or 1
    sw_a = sum(m["weight"] for m in away_m) or 1
    gf_home = round(sum(m["gf"] * m["weight"] for m in home_m) / sw_h, 2) if home_m else avg_gf
    ga_home = round(sum(m["ga"] * m["weight"] for m in home_m) / sw_h, 2) if home_m else avg_ga
    gf_away = round(sum(m["gf"] * m["weight"] for m in away_m) / sw_a, 2) if away_m else avg_gf
    ga_away = round(sum(m["ga"] * m["weight"] for m in away_m) / sw_a, 2) if away_m else avg_ga

    l5 = matches[-5:]
    l5_gf = round(sum(m["gf"] for m in l5) / len(l5), 2)
    l5_ga = round(sum(m["ga"] for m in l5) / len(l5), 2)

    gf_list = [m["gf"] for m in matches]
    ga_list = [m["ga"] for m in matches]
    var_gf = round(statistics.variance(gf_list), 3) if total >= 5 else None
    var_ga = round(statistics.variance(ga_list), 3) if total >= 5 else None

    return {
        "avg_goals_for": avg_gf, "avg_goals_against": avg_ga,
        "form": form, "matches_played": total,
        "gf_home_pm": gf_home, "ga_home_pm": ga_home,
        "gf_away_pm": gf_away, "ga_away_pm": ga_away,
        # xG = goals proxy (honest point-in-time; no leaky season-shots)
        "xg_per_match": avg_gf, "xga_per_match": avg_ga,
        "xg_home_pm": gf_home, "xga_home_pm": ga_home,
        "xg_away_pm": gf_away, "xga_away_pm": ga_away,
        "xg_last5": l5_gf, "xga_last5": l5_ga,
        "var_goals_overall": var_gf, "var_goals_home": var_gf, "var_goals_away": var_ga,
    }


def upsert_pit_row(db, team: str, league: str, stats: dict):
    """Upsert baris sentinel (team, league, season='NT_PIT'). Possession/shots = None."""
    row = db.query(TeamStats).filter(
        TeamStats.team_name == team,
        TeamStats.league == league,
        TeamStats.season == "NT_PIT",
    ).first()
    if not row:
        row = TeamStats(team_name=team, league=league, season="NT_PIT")
        db.add(row)
    for k, v in stats.items():
        setattr(row, k, v)
    # null-kan field leaky agar tak ke-baca dari baris lain
    row.avg_possession = None
    row.avg_shots = None
    row.avg_shots_on_target = None
    row.sc_big_chances_pm = None
    db.commit()


def clear_pit_rows(db) -> int:
    n = db.query(TeamStats).filter(TeamStats.season == "NT_PIT").delete()
    db.commit()
    return n


if __name__ == "__main__":
    # Sanity test: Argentina as-of WC2022 final vs full aggregate
    from datetime import datetime
    from backend.models.database import SessionLocal
    db = SessionLocal()
    cut = datetime(2022, 12, 18)  # WC final day
    pit = compute_pit_stats(db, "Argentina", cut)
    full = db.query(TeamStats).filter(TeamStats.team_name == "Argentina", TeamStats.season == "NT").first()
    print("Argentina as-of 2022-12-18 (PIT):")
    print(f"  mp={pit['matches_played']} gf={pit['avg_goals_for']} ga={pit['avg_goals_against']} form={pit['form']} var={pit['var_goals_overall']}")
    print("Full NT aggregate (leaky):")
    print(f"  mp={full.matches_played} gf={full.avg_goals_for} ga={full.avg_goals_against} form={full.form}")
