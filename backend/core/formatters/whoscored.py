"""
WhoScored + FotMob + H2H prompt formatter.

Menghasilkan section LLM prompt dari hasil ws_team_features_service.
Untuk club dan NT. Difokuskan pada info yang actionable untuk 1x2, O/U, AH.
"""
from __future__ import annotations

from typing import Optional


def _r(v, digits=2, suffix=""):
    if v is None:
        return "n/a"
    return f"{round(v, digits)}{suffix}"


def _pct(v):
    if v is None:
        return "n/a"
    return f"{round(v * 100, 1)}%"


# ── Club features ─────────────────────────────────────────────────────────────

def _format_club_side(label: str, ws: dict, fm: Optional[dict]) -> str:
    lines = [f"  [{label}] WhoScored Detailed (per game)"]

    # Attack
    shots   = _r(ws.get("shots_pg"))
    sot     = _r(ws.get("shots_on_tgt_pg"))
    goals   = _r(ws.get("goals_pg"))
    drib    = _r(ws.get("dribbles_pg"))
    drib_rt = _pct(ws.get("dribble_succ_rate"))
    kp      = _r(ws.get("key_passes_pg"))
    box_rt  = _pct(ws.get("box_shot_rate"))
    lines.append(f"    Atk: shots={shots} (SoT={sot}) goals={goals}/g "
                 f"key-passes={kp} dribbles={drib} ({drib_rt})")
    if ws.get("sp_goals_pct") is not None:
        lines.append(f"    GoalOrigin: setpiece={_pct(ws['sp_goals_pct'])} "
                     f"openplay={_pct(ws.get('op_goals_pct'))} "
                     f"box-shot-rate={box_rt}")

    # Defense
    tkl  = _r(ws.get("tackles_pg"))
    tkl_rt = _pct(ws.get("tackle_succ_rate"))
    intc = _r(ws.get("interceptions_pg"))
    clr  = _r(ws.get("clearances_pg"))
    blk  = _r(ws.get("blocks_pg"))
    svs  = _r(ws.get("saves_pg"))
    drb_past = _r(ws.get("dribbled_past_pg"))
    lines.append(f"    Def: tackles={tkl} ({tkl_rt}) interceptions={intc} "
                 f"clearances={clr} blocks={blk} saves={svs}")
    lines.append(f"    DefVuln: dribbled-past={drb_past}/g")

    # Aerial
    aerw  = _r(ws.get("aerial_won_pg"))
    aerrt = _pct(ws.get("aerial_win_rate"))
    lines.append(f"    Aerial: won={aerw}/g rate={aerrt}")

    # Passing
    pss   = _r(ws.get("passes_pg"))
    sp_ac = _pct(ws.get("short_pass_acc"))
    lb_ac = _pct(ws.get("long_ball_acc"))
    lines.append(f"    Passing: {pss}/g short-acc={sp_ac} long-acc={lb_ac}")

    # Venue splits
    sh_hm = _r(ws.get("shots_home_pg")); sh_aw = _r(ws.get("shots_away_pg"))
    go_hm = _r(ws.get("goals_home_pg")); go_aw = _r(ws.get("goals_away_pg"))
    tk_hm = _r(ws.get("tackles_home_pg")); tk_aw = _r(ws.get("tackles_away_pg"))
    if sh_hm != "n/a" or sh_aw != "n/a":
        lines.append(f"    VenueSplit: shots H={sh_hm} A={sh_aw} | "
                     f"goals H={go_hm} A={go_aw} | "
                     f"tackles H={tk_hm} A={tk_aw}")

    # WS ratings
    ws_atk = _r(ws.get("ws_attack_rating"))
    ws_def = _r(ws.get("ws_defense_rating"))
    ws_pss = _r(ws.get("ws_passing_rating"))
    if ws_atk != "n/a":
        lines.append(f"    WS-Rating: atk={ws_atk} def={ws_def} pass={ws_pss}")

    # FotMob quality layer
    if fm:
        shoot_p = _r(fm.get("shoot_percentile"))
        def_p   = _r(fm.get("defense_percentile"))
        play_p  = _r(fm.get("playmaking_percentile"))
        xg_p    = _r(fm.get("xg_percentile"))
        gk_p    = _r(fm.get("gk_save_percentile"))
        lines.append(f"    FotMob Percentile vs Liga: shoot={shoot_p} def={def_p} "
                     f"playmaking={play_p} xg={xg_p} GK-save={gk_p}")

    return "\n".join(lines)


# ── NT features ───────────────────────────────────────────────────────────────

def _format_nt_side(label: str, ws: dict, fm: Optional[dict]) -> str:
    lines = [f"  [{label}] WhoScored NT (squad={ws.get('squad_count', ws.get('player_count', 0))} players)"]
    n_matches = ws.get("n_team_matches", 1)
    has_data  = ws.get("has_match_data", False)

    lines.append(f"    Matches played: {n_matches}")

    if has_data:
        goals   = _r(ws.get("goals_pm"))
        assists = _r(ws.get("assists_pm"))
        shots   = _r(ws.get("shots_pm"))
        xg      = _r(ws.get("xg_pm"))
        xa      = _r(ws.get("xa_pm"))
        lines.append(f"    Perf/match: goals={goals} assists={assists} shots={shots} xG={xg} xA={xa}")
    else:
        lines.append("    Perf/match: no match data yet (squad registered)")

    # Team defense/passing stats (weighted avg player pg)
    tkl   = _r(ws.get("tackles_pg"))
    intc  = _r(ws.get("interceptions_pg"))
    aerw  = _r(ws.get("aerial_won_pg"))
    pss   = _r(ws.get("passes_pg"))
    kp    = _r(ws.get("key_passes_pg"))
    pacc  = _r(ws.get("pass_accuracy"))
    rating = _r(ws.get("avg_team_rating"))

    if tkl != "n/a" or intc != "n/a":
        lines.append(f"    Defense: tackles={tkl} interceptions={intc} aerial-won={aerw}")
    if pss != "n/a":
        lines.append(f"    Passing: {pss}/g acc={pacc}% key-passes={kp}")
    lines.append(f"    Avg WS rating: {rating}")

    key_players = ws.get("key_players") or []
    if key_players:
        label2 = "Key Players (by contribution)" if has_data else "Notable Players (by rating)"
        lines.append(f"    {label2}:")
        for p in key_players[:4]:
            name = p.get("name", "?")
            pos  = p.get("pos") or "?"
            g    = p.get("goals") or 0
            a    = p.get("assists") or 0
            xg   = _r(p.get("xg"))
            r    = _r(p.get("rating"))
            app  = p.get("apps") or 0
            lines.append(f"      {name} ({pos}, {app}apps): {g}g/{a}a xG={xg} rating={r}")

    if fm:
        shoot_p = _r(fm.get("shoot_percentile"))
        def_p   = _r(fm.get("defense_percentile"))
        xg_p    = _r(fm.get("xg_percentile"))
        gk_p    = _r(fm.get("gk_save_percentile"))
        lines.append(f"    FotMob Percentile: shoot={shoot_p} def={def_p} "
                     f"xg={xg_p} GK-save={gk_p}")

    return "\n".join(lines)


# ── H2H section ──────────────────────────────────────────────────────────────

def _format_h2h_section(h2h: dict, home_team: str, away_team: str) -> str:
    n   = h2h.get("n_matches", 0)
    hw  = h2h.get("home_wins", 0)
    d   = h2h.get("draws", 0)
    aw  = h2h.get("away_wins", 0)
    ag  = _r(h2h.get("avg_goals"))
    b   = _pct(h2h.get("btts_rate"))
    o25 = _pct(h2h.get("over25_rate"))
    last5 = h2h.get("last_5") or []

    lines = [
        f"  H2H (last {n}): {home_team} {hw}W-{d}D-{aw}L {away_team}",
        f"  Avg goals: {ag} | BTTS: {b} | Over 2.5: {o25}",
    ]
    if last5:
        lines.append("  Recent:")
        for r in last5:
            lines.append(f"    {r}")

    return "\n".join(lines)


# ── Main formatter ────────────────────────────────────────────────────────────

def format_ws_features_section(
    home_team: str,
    away_team: str,
    ws_data: dict,
    is_nt: bool = False,
) -> str:
    """
    Build full WhoScored/FotMob/H2H section for LLM prompt.
    ws_data = output of ws_team_features_service.get_match_ws_features()
    """
    home_ws = ws_data.get("home_ws")
    away_ws = ws_data.get("away_ws")
    home_fm = ws_data.get("home_fm")
    away_fm = ws_data.get("away_fm")
    h2h     = ws_data.get("h2h")
    tier    = ws_data.get("data_tier", "SPARSE")

    if not home_ws and not away_ws and not h2h:
        return ""

    parts = [f"\n── WHOSCORED/FOTMOB DATA (tier={tier}) ──"]

    _fmt_side = _format_nt_side if is_nt else _format_club_side

    if home_ws:
        parts.append(_fmt_side(home_team, home_ws, home_fm))
    elif home_fm:
        parts.append(f"  [{home_team}] FotMob only (no WS)")
        parts.append(_fmt_fotmob_only(home_team, home_fm))

    if away_ws:
        parts.append(_fmt_side(away_team, away_ws, away_fm))
    elif away_fm:
        parts.append(f"  [{away_team}] FotMob only (no WS)")
        parts.append(_fmt_fotmob_only(away_team, away_fm))

    if h2h and h2h.get("n_matches", 0) > 0:
        parts.append("\n" + _format_h2h_section(h2h, home_team, away_team))

    # λ-adjustment signal (informational — LLM sees the relative strengths)
    from backend.services.ws_team_features_service import compute_ws_lambda_adjustment
    adj = compute_ws_lambda_adjustment(home_ws, away_ws)
    h_atk = adj["home_attack_factor"]
    a_atk = adj["away_attack_factor"]
    if abs(h_atk - 1.0) > 0.05 or abs(a_atk - 1.0) > 0.05:
        parts.append(
            f"\n  WS Attack Signal: {home_team} ×{h_atk:.2f} | "
            f"{away_team} ×{a_atk:.2f} (vs league avg)"
        )

    return "\n".join(parts)


def _fmt_fotmob_only(team: str, fm: dict) -> str:
    shoot_p = _r(fm.get("shoot_percentile"))
    def_p   = _r(fm.get("defense_percentile"))
    xg_p    = _r(fm.get("xg_percentile"))
    gk_p    = _r(fm.get("gk_save_percentile"))
    return (f"  FotMob Percentile: shoot={shoot_p} def={def_p} "
            f"xg={xg_p} GK-save={gk_p}")
