from backend.core.prediction.offensive_efficiency import evaluate_offensive_efficiency
from backend.core.prediction.xg_quality import XG_STALE_DAYS


def _format_team_section(
    team: str,
    stats: dict,
    record: dict | None,
    streaks: dict | None,
    side: str,
) -> str:
    mp     = stats.get("matches_played", "N/A")
    xg_pm  = stats.get("xg_per_match",  "N/A")
    xga_pm = stats.get("xga_per_match", "N/A")
    avg_gf = stats.get("avg_goals_for", "N/A")
    avg_ga = stats.get("avg_goals_against", "N/A")
    form   = stats.get("form", "N/A")
    xg_l5  = stats.get("xg_last5")
    xga_l5 = stats.get("xga_last5")
    gf_l5  = stats.get("goals_for_last5")
    ga_l5  = stats.get("goals_against_last5")
    _venue_for_side = side.lower()
    _xg_stale = any(
        value is not None and value > XG_STALE_DAYS
        for value in (
            stats.get("_current_xg_age_days"),
            stats.get(f"_current_{_venue_for_side}_xg_age_days"),
        )
    )

    position = stats.get("standing_position")
    points   = stats.get("standing_points")
    standing_str = f"#{position} ({points}pt)" if position else "N/A"

    # The prompt must not resurrect a ratio rejected by the Python guard.
    off_eff = evaluate_offensive_efficiency(
        avg_gf, xg_pm, score_matches=stats.get("matches_played"),
        xg_matches=stats.get("_current_xg_matches"),
    )
    off_eff_str = (
        f" OffEff:{round(off_eff.raw_factor, 2)}" if off_eff.raw_factor is not None
        else f" OffEff:N/A ({off_eff.reason})"
    )
    _withhold_goals_for_xg = off_eff.reason == "OFFEFF_COVERAGE_MISMATCH"
    _display_avg_gf = "withheld (incomparable xG sample)" if _withhold_goals_for_xg else avg_gf

    # Defensive efficiency = xGA/GC (>1 solid, <1 fragile)
    def_eff_str = ""
    try:
        if (off_eff.reason != "OFFEFF_COVERAGE_MISMATCH"
                and xga_pm and avg_ga and float(avg_ga) > 0):
            eff = round(float(xga_pm) / float(avg_ga), 2)
            def_eff_str = f" DefEff:{eff}"
    except (TypeError, ValueError):
        pass

    # Offensive momentum: (xG_L5 - xG_season) / xG_season * 100
    off_mom_str = ""
    try:
        if not _xg_stale and xg_l5 and xg_pm and float(xg_pm) > 0:
            m = round((float(xg_l5) - float(xg_pm)) / float(xg_pm) * 100, 1)
            off_mom_str = f" Off:{'+' if m >= 0 else ''}{m}%"
    except (TypeError, ValueError):
        pass

    # Defensive momentum: (xGA_season - xGA_L5) / xGA_season * 100 (positif = improving)
    def_mom_str = ""
    try:
        if not _xg_stale and xga_l5 and xga_pm and float(xga_pm) > 0:
            m = round((float(xga_pm) - float(xga_l5)) / float(xga_pm) * 100, 1)
            def_mom_str = f" Def:{'+' if m >= 0 else ''}{m}%"
    except (TypeError, ValueError):
        pass

    mom_str = f" | Momentum:{off_mom_str}{def_mom_str}" if (off_mom_str or def_mom_str) else ""

    # Last 5 compact string
    l5_str = ""
    if xg_l5 and not _xg_stale:
        l5_str = (
            f"\n  Last5 : xG/M:{xg_l5} xGA/M:{xga_l5} Gol/M:{gf_l5} KC/M:{ga_l5}"
            f"{mom_str}"
        )

    # Venue split stats
    venue_str = ""
    xg_h  = stats.get("xg_home_pm");   xga_h = stats.get("xga_home_pm")
    gf_h  = stats.get("gf_home_pm");   ga_h  = stats.get("ga_home_pm")
    xg_a  = stats.get("xg_away_pm");   xga_a = stats.get("xga_away_pm")
    gf_a  = stats.get("gf_away_pm");   ga_a  = stats.get("ga_away_pm")
    xg_hl5  = stats.get("xg_home_last5"); xga_hl5 = stats.get("xga_home_last5")
    xg_al5  = stats.get("xg_away_last5"); xga_al5 = stats.get("xga_away_last5")
    if xg_h or xg_a:
        # Mark which venue stat is relevant for THIS match
        h_mark = " ◄ relevant (playing HOME)" if side == "HOME" else ""
        a_mark = " ◄ relevant (playing AWAY)" if side == "AWAY" else ""
        _home_gf = "withheld" if _withhold_goals_for_xg else gf_h
        _away_gf = "withheld" if _withhold_goals_for_xg else gf_a
        home_v = f"@Home xG:{xg_h} xGA:{xga_h} Gol:{_home_gf} KC:{ga_h}{h_mark}"
        away_v = f"Tandang xG:{xg_a} xGA:{xga_a} Gol:{_away_gf} KC:{ga_a}{a_mark}"
        venue_str = f"\n  Venue : {home_v} | {away_v}"
        if (xg_hl5 or xg_al5) and not _xg_stale:
            hl5_mark = " ◄ relevant" if side == "HOME" else ""
            al5_mark = " ◄ relevant" if side == "AWAY" else ""
            venue_str += f"\n  VnL5  : @Home xG:{xg_hl5} xGA:{xga_hl5}{hl5_mark} | Tandang xG:{xg_al5} xGA:{xga_al5}{al5_mark}"

    # PPDA (pressing intensity — makin kecil makin agresif, <9 high press)
    ppda = stats.get("ppda")
    ppda_str = f" | PPDA:{ppda}" if ppda else ""

    # Rest days (lintas kompetisi)
    rest_days = stats.get("rest_days")
    rest_comp = stats.get("rest_last_competition")
    if rest_days is not None:
        rest_str = f" | Rest:{rest_days}d({rest_comp})" if rest_comp else f" | Rest:{rest_days}d"
    else:
        rest_str = ""

    # Venue-specific form (kandang vs tandang terpisah)
    form_home = stats.get("form_home")
    form_away = stats.get("form_away")
    venue_form_str = ""
    if form_home or form_away:
        venue_form_str = f"\n  VForm : @Home:{form_home or 'N/A'} | Tandang:{form_away or 'N/A'}"

    # Clean sheet %
    cs_overall = stats.get("cs_pct_overall")
    cs_home    = stats.get("cs_pct_home")
    cs_away    = stats.get("cs_pct_away")
    cs_str = ""
    if cs_overall is not None:
        cs_str = f"\n  CS%   : Overall:{cs_overall}% | @Home:{cs_home}% | Tandang:{cs_away}%"

    # Match statistics averages (dari Sofascore MatchStatistics)
    ms_poss     = stats.get("ms_avg_possession")
    ms_shots    = stats.get("ms_avg_shots")
    ms_sot      = stats.get("ms_avg_sot")
    ms_corners  = stats.get("ms_avg_corners")
    ms_pass_acc = stats.get("ms_avg_pass_acc")
    ms_yellow   = stats.get("ms_avg_yellow")
    ms_red      = stats.get("ms_avg_red")
    ms_str = ""
    if any(x is not None for x in [ms_poss, ms_shots, ms_sot, ms_corners,
                                    ms_pass_acc, ms_yellow, ms_red]):
        ms_str = (
            f"\n  MStats: Poss:{ms_poss}% Shots:{ms_shots}(SoT:{ms_sot}) "
            f"Corners:{ms_corners} Pass%:{ms_pass_acc}"
        )
        if ms_yellow is not None or ms_red is not None:
            ms_str += f" | Kartu:{ms_yellow}Y/{ms_red}R/M"

    stats_source = stats.get("stats_source")
    stats_src_str = f" [stats:{stats_source}]" if stats_source and stats_source != stats.get("league") else ""

    lines = [
        f"[{side}: {team}] Klasemen:{standing_str} | Main:{mp} | Form:{form}{rest_str}{stats_src_str}",
        f"  Season: xG/M:{xg_pm} xGA/M:{xga_pm} Gol/M:{_display_avg_gf} KC/M:{avg_ga}"
        f"{off_eff_str}{def_eff_str}{ppda_str}",
    ]
    if off_eff.reason == "OFFEFF_COVERAGE_MISMATCH":
        lines.append(
            "  Coverage: goals and xG use incomparable match samples. "
            "Goals/M is withheld so do not infer finishing efficiency, scoring inflation, or "
            "defensive efficiency by comparing goals with xG."
        )
    if "_current_xg_matches" in stats:
        venue = _venue_for_side
        age = stats.get("_current_xg_age_days")
        venue_age = stats.get(f"_current_{venue}_xg_age_days")
        lines.append(
            f"  xG evidence: overall_n={stats.get('_current_xg_matches')} "
            f"score_n={stats.get('_current_score_matches', mp)} age_days={age}; "
            f"{venue}_n={stats.get(f'_current_{venue}_xg_matches')} "
            f"{venue}_age_days={venue_age}. Counts refer to local match-level observations."
        )
        if _xg_stale:
            lines.append(
                "  xG evidence is old: xG Last5/VnL5 and xG momentum are withheld. "
                "Do not infer current form from stale xG; qualify conclusions with sample age and coverage."
            )
    if l5_str:
        lines.append(l5_str)
    # Form per-laga — `Form:` di atas hanya "W D L L W", yang membuang kualitas lawan,
    # margin, venue, dan jarak waktu. Nama lawan sengaja ditampilkan APA ADANYA:
    # pipeline numerik nol tahu siapa "Djurgården", sedangkan LLM punya pengetahuan
    # parametrik soal kekuatan tim — itu informasi yang tak ada di jalur statistik
    # mana pun. (Caveat: pengetahuan itu bisa basi utk tim promosi/degradasi.)
    _fd = stats.get("form_detail") or []
    if _fd:
        lines.append("  Form per-laga (lama→baru):")
        for _r in _fd:
            _dt = _r.get("date")
            _dstr = _dt.strftime("%d %b") if hasattr(_dt, "strftime") else "?"
            _xg = ""
            if _r.get("xg_for") is not None and _r.get("xg_against") is not None:
                # Hanya bagian ini yang ORTOGONAL thd dc_ratings (fit-nya goals-only):
                # "menang tapi kalah xG" = keberuntungan yang tak terlihat sisi statistik.
                _xg = f" [xG {_r['xg_for']}-{_r['xg_against']}]"
            lines.append(
                f"    {_dstr} ({_r.get('venue','?')}) vs {_r.get('opponent','?')} "
                f"{_r.get('gf')}-{_r.get('ga')} {_r.get('result')}{_xg}"
            )
    if venue_str:
        lines.append(venue_str)
    if venue_form_str:
        lines.append(venue_form_str)
    if ms_str:
        lines.append(ms_str)

    # Sofascore extended stats (dari scraper baru)
    bc_c    = stats.get("big_chances_created_pm")
    bc_m    = stats.get("big_chances_missed_pm")
    kp      = stats.get("key_passes_pm")
    pass_pct= stats.get("accurate_passes_pct")
    tack    = stats.get("tackles_pm")
    inter   = stats.get("interceptions_pm")
    clr     = stats.get("clearances_pm")
    fouls   = stats.get("fouls_pm")
    drb     = stats.get("dribbles_pm")
    cs_pct  = stats.get("clean_sheet_pct")
    sc_xg   = stats.get("sc_xg_per_match")
    sc_xga  = stats.get("sc_xga_per_match")

    # sc_* extended fields for new sections
    sc_big_ch_pm = stats.get("sc_big_chances_pm")
    sc_fk_pm     = stats.get("sc_free_kicks_pm")
    sc_sot_off   = stats.get("sc_shots_off_target_pm")
    sc_blk       = stats.get("sc_blocked_shots_pm")
    sc_in_box_g  = stats.get("sc_goals_inside_box")
    sc_out_box_g = stats.get("sc_goals_outside_box")
    sc_in_box_s  = stats.get("sc_shots_inside_box")
    sc_out_box_s = stats.get("sc_shots_outside_box")
    sc_headed    = stats.get("sc_headed_goals")
    sc_right     = stats.get("sc_right_foot_goals")
    sc_left      = stats.get("sc_left_foot_goals")
    sc_pen_g     = stats.get("sc_penalty_goals")
    sc_pen_t     = stats.get("sc_penalties_taken")
    sc_pen_comm  = stats.get("sc_penalties_committed")
    sc_pen_gc    = stats.get("sc_penalty_goals_conceded")
    sc_fk_g      = stats.get("sc_free_kick_goals")
    sc_fb_g      = stats.get("sc_fast_break_goals")
    sc_fb        = stats.get("sc_fast_breaks")
    sc_wood      = stats.get("sc_hit_woodwork")
    sc_opp_pass  = stats.get("sc_opp_half_passes_pm")
    sc_opp_pct   = stats.get("sc_opp_half_passes_pct")
    sc_own_pass  = stats.get("sc_own_half_passes_pm")
    sc_own_pct   = stats.get("sc_own_half_passes_pct")
    sc_long_pm   = stats.get("sc_long_balls_pm")
    sc_long_pct  = stats.get("sc_long_balls_pct")
    sc_cross_pm  = stats.get("sc_crosses_pm")
    sc_cross_pct = stats.get("sc_crosses_pct")
    sc_saves     = stats.get("sc_saves_pm")
    sc_ball_rec  = stats.get("sc_ball_recovery_pm")
    sc_err_shot  = stats.get("sc_errors_leading_to_shot")
    sc_err_goal  = stats.get("sc_errors_leading_to_goal")
    sc_clf_line  = stats.get("sc_clearances_off_line")
    sc_last_man  = stats.get("sc_last_man_tackles")
    sc_aerial_pct    = stats.get("sc_aerial_duels_won_pct")
    sc_ground_pct    = stats.get("sc_ground_duels_won_pct")
    sc_offside   = stats.get("sc_offsides_pm")
    sc_poss_lost = stats.get("sc_possession_lost_pm")
    sc_duel_pct  = stats.get("sc_duels_won_pct")
    sc_rating    = stats.get("sc_avg_rating")
    sc_assists   = stats.get("sc_assists_pm")
    avg_yellow   = stats.get("avg_yellow_cards")
    avg_red      = stats.get("avg_red_cards")
    var_h        = stats.get("var_goals_home")
    var_a        = stats.get("var_goals_away")
    var_ovr      = stats.get("var_goals_overall")

    sofa_attack = ""
    if any(x is not None for x in [bc_c, bc_m, sc_big_ch_pm, kp, pass_pct, drb,
                                    sc_sot_off, sc_blk, sc_in_box_s, sc_out_box_s,
                                    sc_fk_pm]):
        sofa_attack = (
            f"\n  Attack: BigChance:{bc_c}(miss:{bc_m})"
        )
        # Total BC per match (berbeda dari created — mencakup semua peluang emas)
        if sc_big_ch_pm is not None:
            sofa_attack += f"(total:{sc_big_ch_pm}/M)"
        sofa_attack += f" KeyPass:{kp} Pass%:{pass_pct} Dribble:{drb}"
        if sc_fk_pm is not None:
            sofa_attack += f" FK/M:{sc_fk_pm}"
        if sc_sot_off is not None or sc_blk is not None:
            sofa_attack += f" ShotOff:{sc_sot_off} Blocked:{sc_blk}"
        # Shot quality: inside/outside box ratio
        if sc_in_box_s is not None and sc_out_box_s is not None:
            total_s = sc_in_box_s + sc_out_box_s
            if total_s > 0:
                sofa_attack += (
                    f" | ShotQual: InBox:{round(sc_in_box_s/total_s*100,1)}%"
                    f"({sc_in_box_s}/M) OutBox:{round(sc_out_box_s/total_s*100,1)}%"
                )

    # Section: Gol (scoring pattern)
    sofa_gol = ""
    _gol_fields = [sc_in_box_g, sc_out_box_g, sc_headed, sc_right, sc_left,
                   sc_pen_g, sc_pen_t, sc_fk_g, sc_fb_g, sc_wood]
    if any(x is not None for x in _gol_fields):
        parts_gol = []
        if sc_in_box_g is not None and sc_out_box_g is not None:
            total_g = sc_in_box_g + sc_out_box_g
            if total_g > 0:
                parts_gol.append(f"DlmKotak:{round(sc_in_box_g/total_g*100,1)}%|LuarKotak:{round(sc_out_box_g/total_g*100,1)}%")
        total_g_type = (sc_headed or 0) + (sc_right or 0) + (sc_left or 0)
        if total_g_type > 0:
            if sc_headed is not None:
                parts_gol.append(f"Kepala:{round(sc_headed/total_g_type*100,1)}%")
            if sc_right is not None:
                parts_gol.append(f"KakiKn:{round(sc_right/total_g_type*100,1)}%")
            if sc_left is not None:
                parts_gol.append(f"KakiKi:{round(sc_left/total_g_type*100,1)}%")
        if sc_pen_g is not None:
            parts_gol.append(f"Penalti:{sc_pen_g}gol/{sc_pen_t}pk")
        if sc_fk_g is not None:
            parts_gol.append(f"FreKick:{sc_fk_g}")
        # Fast break: tampilkan konversi jika total tersedia
        if sc_fb_g is not None:
            if sc_fb is not None and sc_fb > 0:
                parts_gol.append(f"FastBreak:{sc_fb_g}gol/{sc_fb}({round(sc_fb_g/sc_fb*100,1)}%)")
            else:
                parts_gol.append(f"FastBreak:{sc_fb_g}")
        if sc_wood is not None:
            parts_gol.append(f"Woodwork:{sc_wood}x")
        sofa_gol = "\n  Gol   : " + " | ".join(parts_gol)

    # Section: Pass (umpan) — own half + opp half + long + cross
    sofa_pass = ""
    if any(x is not None for x in [sc_own_pass, sc_opp_pass, sc_long_pm, sc_cross_pm]):
        parts_pass = []
        if sc_own_pass is not None:
            parts_pass.append(f"OwnHalf:{sc_own_pass}/M({sc_own_pct}%)")
        if sc_opp_pass is not None:
            parts_pass.append(f"OppHalf:{sc_opp_pass}/M({sc_opp_pct}%)")
        if sc_long_pm is not None:
            parts_pass.append(f"LongBall:{sc_long_pm}/M({sc_long_pct}%)")
        if sc_cross_pm is not None:
            parts_pass.append(f"Cross:{sc_cross_pm}/M({sc_cross_pct}%)")
        sofa_pass = "\n  Pass  : " + " | ".join(parts_pass)

    sofa_defend = ""
    if any(x is not None for x in [tack, inter, clr, fouls, cs_pct,
                                    sc_saves, sc_ball_rec, sc_err_goal, sc_err_shot,
                                    sc_aerial_pct, sc_offside, sc_poss_lost,
                                    sc_pen_comm, sc_clf_line, sc_last_man]):
        sofa_defend = (
            f"\n  Defend: Tackles:{tack} Intercept:{inter} Clear:{clr} "
            f"Fouls:{fouls} CS%:{cs_pct}"
        )
        extras = []
        if sc_saves is not None:
            extras.append(f"Saves:{sc_saves}/M")
        if sc_ball_rec is not None:
            extras.append(f"BallRec:{sc_ball_rec}/M")
        if sc_err_goal is not None or sc_err_shot is not None:
            extras.append(f"ErrGoal:{sc_err_goal}|ErrShot:{sc_err_shot}")
        if sc_pen_comm is not None:
            pen_str = f"PenComm:{sc_pen_comm}"
            if sc_pen_gc is not None:
                pen_str += f"({sc_pen_gc}conceded)"
            extras.append(pen_str)
        if sc_clf_line is not None:
            extras.append(f"ClearLine:{sc_clf_line}")
        if sc_last_man is not None:
            extras.append(f"LastManTkl:{sc_last_man}")
        if sc_aerial_pct is not None:
            extras.append(f"Aerial:{sc_aerial_pct}%")
        if sc_offside is not None:
            extras.append(f"Offside:{sc_offside}/M")
        if sc_poss_lost is not None:
            extras.append(f"PossLost:{sc_poss_lost}/M")
        if extras:
            sofa_defend += " | " + " ".join(extras)

    sofa_xg = ""
    if sc_xg or sc_xga:
        sofa_xg = f"\n  SofaXG: xG/M:{sc_xg} xGA/M:{sc_xga}"

    # Variance goals (untuk context overdispersion — NB vs Poisson)
    sofa_var = ""
    if any(x is not None for x in [var_h, var_a, var_ovr]):
        _venue_var = var_h if side == "HOME" else var_a
        sofa_var = f"\n  Var   : Goals(venue):{_venue_var} | Overall:{var_ovr}"

    # Section: Duel & Meta (rating, assist, kartu)
    sofa_duel = ""
    if any(x is not None for x in [sc_duel_pct, sc_ground_pct, sc_aerial_pct,
                                    sc_poss_lost, sc_offside, sc_rating,
                                    sc_assists, avg_yellow, avg_red]):
        parts_duel = []
        if sc_duel_pct is not None or sc_aerial_pct is not None or sc_ground_pct is not None:
            parts_duel.append(
                f"Duel  : Won:{sc_duel_pct}% | Ground:{sc_ground_pct}% | Aerial:{sc_aerial_pct}%"
            )
        meta = []
        if sc_rating is not None:
            meta.append(f"Rating:{sc_rating}")
        if sc_assists is not None:
            meta.append(f"Assist/M:{sc_assists}")
        if avg_yellow is not None or avg_red is not None:
            meta.append(f"Kartu:K:{avg_yellow}/M M:{avg_red}/M")
        if meta:
            parts_duel.append("Meta  : " + " | ".join(meta))
        sofa_duel = "\n  " + "\n  ".join(parts_duel)

    if sofa_attack:
        lines.append(sofa_attack)
    if sofa_gol:
        lines.append(sofa_gol)
    if sofa_pass:
        lines.append(sofa_pass)
    if sofa_defend:
        lines.append(sofa_defend)
    if sofa_xg:
        lines.append(sofa_xg)
    if sofa_var:
        lines.append(sofa_var)
    if sofa_duel:
        lines.append(sofa_duel)

    if record:
        overall = record.get("overall", {})
        home_r  = record.get("home", {})
        away_r  = record.get("away", {})
        lines.append(
            f"  Rekap : W{overall.get('wins',0)}D{overall.get('draws',0)}L{overall.get('losses',0)}"
            f" | Kandang:W{home_r.get('wins',0)}D{home_r.get('draws',0)}L{home_r.get('losses',0)}"
            f" | Tandang:W{away_r.get('wins',0)}D{away_r.get('draws',0)}L{away_r.get('losses',0)}"
        )

    if streaks:
        n = streaks.get("last_n", 5)
        lines.append(
            f"  Streak: Cetak {n}M:{streaks.get('scored_in_last_n','?')}/{n} | "
            f"CleanSheet {n}M:{streaks.get('clean_sheets_in_last_n','?')}/{n}"
        )
    if cs_str:
        lines.append(cs_str)

    return "\n".join(lines)
