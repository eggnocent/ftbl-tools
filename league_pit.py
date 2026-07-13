"""
League point-in-time (PIT) stats — anti-leakage untuk backtest liga domestik jujur.

Masalah: backtest liga pakai TeamStats agregat-SEMUSIM (termasuk match yg diprediksi
+ match masa depan di musim itu) → leakage. Sama seperti NT-PIT.

PIT: hitung stats tim HANYA dari match same-season dengan date < kickoff, murni dari
Match log (skor+tanggal = ground truth). xG = goals-proxy; possession/shots/sc_* &
xG-Understat di-NULL (semua itu agregat-musim leaked). Inject sentinel season="PIT"
untuk SEMUA tim liga (bukan cuma 2 yg main) → league-average (OffEff/opponent-adj)
juga point-in-time. Predict via ?season=PIT.

Konsekuensi jujur: PIT model = goals + DC + ensemble (tanpa GAP/sc/xG-Understat).
Tes "apakah edge bertahan pakai HANYA info bebas-bocor".
"""
import statistics

from backend.models.database import Match, TeamStats
from backend.scraper.espn import canonical_season, season_date_bounds, NT_COMPETITIONS

_NT = set(NT_COMPETITIONS)

PIT_FIELDS = (
    "avg_goals_for", "avg_goals_against", "form", "matches_played",
    "gf_home_pm", "ga_home_pm", "gf_away_pm", "ga_away_pm",
    "xg_per_match", "xga_per_match", "xg_home_pm", "xga_home_pm",
    "xg_away_pm", "xga_away_pm", "xg_last5", "xga_last5",
    "var_goals_overall", "var_goals_home", "var_goals_away",
)
# kolom leaked yang di-null saat PIT (semua agregat-musim)
_NULL_FIELDS = (
    "avg_possession", "avg_shots", "avg_shots_on_target", "ppda",
    "sc_big_chances_pm", "sc_xg_per_match", "sc_xga_per_match",
)


def _season_window(league: str, cutoff):
    """Window musim yang MENGANDUNG cutoff — bukan musim hari-ini.

    FIX (2026-07-04): dulu `canonical_season(league)` (berbasis TANGGAL SEKARANG)
    → param cutoff diterima tapi tak dipakai → harness hanya benar bila dijalankan
    di tengah musim yang sama; dijalankan pasca-cutover (mis. Juli utk backtest
    musim lalu) window resolve ke musim BARU → semua prior PIT kosong → semua
    match ter-skip diam-diam. Kini format musim (Eropa vs kalender) tetap dari
    canonical_season, tapi TAHUN diturunkan dari cutoff.
    """
    try:
        fmt = canonical_season(league)   # hanya utk deteksi format liga
        if "-" in fmt:   # liga Eropa: window Jul–Jun yang mengandung cutoff
            y = cutoff.year if cutoff.month >= 7 else cutoff.year - 1
            return season_date_bounds(f"{y}-{y + 1}")
        return season_date_bounds(str(cutoff.year))
    except Exception:
        return None, None


def _prior(db, team, league, cutoff):
    lo, _ = _season_window(league, cutoff)
    q = db.query(Match).filter(
        Match.league == league, Match.status == "finished",
        Match.home_score.isnot(None), Match.match_date < cutoff,
        (Match.home_team == team) | (Match.away_team == team),
    )
    if lo is not None:
        q = q.filter(Match.match_date >= lo)
    hist = []
    for m in q.all():
        try:
            hs, as_ = int(m.home_score), int(m.away_score)
        except (TypeError, ValueError):
            continue
        is_home = (m.home_team == team)
        gf, ga = (hs, as_) if is_home else (as_, hs)
        hist.append({"gf": gf, "ga": ga, "is_home": is_home,
                     "result": "W" if gf > ga else ("D" if gf == ga else "L"),
                     "date": m.match_date})
    hist.sort(key=lambda x: x["date"] or "")
    return hist


def compute_pit_stats(db, team, league, cutoff, min_matches=5):
    """Dict field PIT (goals-based) untuk tim as-of cutoff, atau None jika < min_matches."""
    M = _prior(db, team, league, cutoff)
    if len(M) < min_matches:
        return None
    total = len(M)
    avg_gf = round(sum(m["gf"] for m in M) / total, 2)
    avg_ga = round(sum(m["ga"] for m in M) / total, 2)
    form = "".join(m["result"] for m in M[-5:])
    hm = [m for m in M if m["is_home"]]; am = [m for m in M if not m["is_home"]]
    gf_h = round(sum(m["gf"] for m in hm) / len(hm), 2) if hm else avg_gf
    ga_h = round(sum(m["ga"] for m in hm) / len(hm), 2) if hm else avg_ga
    gf_a = round(sum(m["gf"] for m in am) / len(am), 2) if am else avg_gf
    ga_a = round(sum(m["ga"] for m in am) / len(am), 2) if am else avg_ga
    l5 = M[-5:]
    l5_gf = round(sum(m["gf"] for m in l5) / len(l5), 2)
    l5_ga = round(sum(m["ga"] for m in l5) / len(l5), 2)
    vg = round(statistics.variance([m["gf"] for m in M]), 3) if total >= 5 else None
    va = round(statistics.variance([m["ga"] for m in M]), 3) if total >= 5 else None
    return {
        "avg_goals_for": avg_gf, "avg_goals_against": avg_ga, "form": form, "matches_played": total,
        "gf_home_pm": gf_h, "ga_home_pm": ga_h, "gf_away_pm": gf_a, "ga_away_pm": ga_a,
        "xg_per_match": avg_gf, "xga_per_match": avg_ga,
        "xg_home_pm": gf_h, "xga_home_pm": ga_h, "xg_away_pm": gf_a, "xga_away_pm": ga_a,
        "xg_last5": l5_gf, "xga_last5": l5_ga,
        "var_goals_overall": vg, "var_goals_home": vg, "var_goals_away": va,
    }


def _league_teams(db, league, cutoff):
    lo, _ = _season_window(league, cutoff)
    q = db.query(Match).filter(
        Match.league == league, Match.status == "finished",
        Match.home_score.isnot(None), Match.match_date < cutoff,
    )
    if lo is not None:
        q = q.filter(Match.match_date >= lo)
    teams = set()
    for m in q.all():
        teams.add(m.home_team); teams.add(m.away_team)
    return teams


def inject_league_pit(db, league, cutoff, baseline_min=2):
    """Upsert baris PIT (season='PIT') untuk SEMUA tim liga as-of cutoff (baseline_min
    rendah agar league-average punya cukup tim). Return set tim yang punya baris PIT."""
    injected = set()
    for team in _league_teams(db, league, cutoff):
        s = compute_pit_stats(db, team, league, cutoff, min_matches=baseline_min)
        if not s:
            continue
        row = db.query(TeamStats).filter(
            TeamStats.team_name == team, TeamStats.league == league, TeamStats.season == "PIT"
        ).first()
        if not row:
            row = TeamStats(team_name=team, league=league, season="PIT")
            db.add(row)
        for k, v in s.items():
            setattr(row, k, v)
        for k in _NULL_FIELDS:
            setattr(row, k, None)
        injected.add(team)
    db.commit()
    return injected


def clear_pit_rows(db):
    n = db.query(TeamStats).filter(TeamStats.season == "PIT").delete()
    db.commit()
    return n
