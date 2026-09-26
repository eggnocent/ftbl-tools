def _pos_group(pos: str) -> str:
    """Klasifikasi posisi pemain ke GK/DEF/MID/FWD."""
    p = (pos or "").upper().strip()
    if "GK" in p:
        return "GK"
    if p.startswith("D") and "DM" not in p:
        return "DEF"
    if p.startswith("F") or p in ("ST", "CF", "SS"):
        return "FWD"
    return "MID"  # MC, ML, MR, AMC, AML, AMR, DMC, DML, DMR


def _get_venue_data(p: dict, venue: str) -> dict:
    """Parse home_stats/away_stats JSON untuk satu pemain. Return dict atau {}."""
    import json as _json
    raw = p.get("home_stats" if venue == "home" else "away_stats")
    if not raw:
        return {}
    try:
        return _json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {}


def _compute_lineup_xg(players: list[dict], venue: str) -> float | None:
    """Agregasi xG lineup dari venue JSON, fallback overall. Butuh >=5 pemain berdata."""
    total, n = 0.0, 0
    for p in players:
        vd = _get_venue_data(p, venue)
        xg = (vd.get("xg") or {}).get("xg_pg") or (vd.get("summary") or {}).get("xg_pg") or p.get("xg_pg")
        if xg is not None:
            total += float(xg)
            n += 1
    return round(total, 3) if n >= 5 else None


def _compute_player_team_metrics(starters: list[dict], venue: str) -> dict:
    """
    Agregasi metrik tim dari seluruh starting XI di venue tertentu.
    Dipakai untuk:
    - lineup_xg_projection: proyeksi gol dari lineup ini
    - lineup_xg_diff: sinyal over/underperform xG musim ini (regresi)
    - lineup_def_rating: kualitas lini belakang di venue ini
    - lineup_off_rating: kualitas lini serang/tengah di venue ini
    - lineup_key_passes: total key passes lineup
    - lineup_fouled_pg: foul yang didapat (set piece danger)
    - lineup_tackles: total tackle defender (intensitas pressing)
    """
    xg_total = 0.0;  n_xg = 0
    xa_total = 0.0;  n_xa = 0
    xg_diff_total = 0.0;  n_xgd = 0
    def_ratings = [];  off_ratings = []
    kp_total = 0.0;  n_kp = 0
    bc_total = 0.0;  n_bc = 0
    tb_total = 0.0;  n_tb = 0
    drb_total = 0.0; n_drb = 0
    fouled_total = 0.0;  n_fouled = 0
    tackles_total = 0.0;  n_tackles = 0

    for p in starters:
        grp = _pos_group(p.get("position", ""))
        vd  = _get_venue_data(p, venue)

        # xG venue-specific (attack quality)
        xg = (vd.get("xg") or {}).get("xg_pg") or (vd.get("summary") or {}).get("xg_pg") or p.get("xg_pg")
        if xg is not None:
            xg_total += float(xg);  n_xg += 1

        # xA venue-specific (creative quality)
        xa = (vd.get("xg") or {}).get("xa_pg") or p.get("xa_pg")
        if xa is not None:
            xa_total += float(xa);  n_xa += 1

        # xg_diff overall (regression signal)
        xd = p.get("xg_diff")
        if xd is not None:
            xg_diff_total += float(xd);  n_xgd += 1

        if grp == "DEF":
            dr = (vd.get("defensive") or {}).get("def_rating") or p.get("def_rating")
            if dr is not None:
                def_ratings.append(float(dr))
            tk = (vd.get("defensive") or {}).get("tackles_pg") or p.get("tackles_pg")
            if tk is not None:
                tackles_total += float(tk);  n_tackles += 1

        if grp in ("FWD", "MID"):
            or_ = (vd.get("offensive") or {}).get("off_rating") or p.get("off_rating")
            if or_ is not None:
                off_ratings.append(float(or_))

        kp = (vd.get("offensive") or {}).get("key_passes_pg") or p.get("key_passes_pg")
        if kp is not None:
            kp_total += float(kp);  n_kp += 1

        bc = (vd.get("offensive") or {}).get("big_chances_created_pg") or p.get("big_chances_created_pg")
        if bc is not None:
            bc_total += float(bc);  n_bc += 1

        # Through balls — line-breaking pass indicator
        tb = (vd.get("passing") or {}).get("through_balls_pg") or p.get("through_balls_pg")
        if tb is not None:
            tb_total += float(tb);  n_tb += 1

        # Dribbles — ball progression & press bypass
        drb = (vd.get("offensive") or {}).get("dribbles_pg") or p.get("dribbles_pg")
        if drb is not None:
            drb_total += float(drb);  n_drb += 1

        fd = (vd.get("offensive") or {}).get("fouled_pg") or p.get("fouled_pg")
        if fd is not None:
            fouled_total += float(fd);  n_fouled += 1

    return {
        "lineup_xg_projection":  round(xg_total, 3)                            if n_xg     >= 5 else None,
        "lineup_xa_projection":  round(xa_total, 3)                            if n_xa     >= 5 else None,
        "lineup_xg_diff":        round(xg_diff_total, 2)                       if n_xgd    >= 5 else None,
        "lineup_def_rating":     round(sum(def_ratings) / len(def_ratings), 2) if def_ratings else None,
        "lineup_off_rating":     round(sum(off_ratings) / len(off_ratings), 2) if off_ratings else None,
        "lineup_key_passes":     round(kp_total, 2)                            if n_kp     >= 5 else None,
        "lineup_big_chances":    round(bc_total, 2)                            if n_bc     >= 5 else None,
        "lineup_through_balls":  round(tb_total, 2)                            if n_tb     >= 5 else None,
        "lineup_dribbles":       round(drb_total, 2)                           if n_drb    >= 5 else None,
        "lineup_fouled_pg":      round(fouled_total, 2)                        if n_fouled >= 5 else None,
        "lineup_tackles":        round(tackles_total, 2)                       if n_tackles >= 2 else None,
    }


def _format_player_stats_section(
    home_players: list[dict] | None,
    away_players: list[dict] | None,
    home_team: str,
    away_team: str,
    home_lineup_xg: float | None = None,   # kept for compat, metrics computed internally
    away_lineup_xg: float | None = None,
) -> str:
    """
    Format semua starting XI per tim, dikelompokkan per posisi (GK/DEF/MID/FWD).
    Menampilkan stats venue-specific (home atau away) per pemain.
    Pemain absen ditampilkan di bawah sebagai ringkasan.
    """
    if not home_players and not away_players:
        return ""

    def _fmt_side(players: list[dict], team: str, venue: str) -> str:
        if not players:
            return f"  {team}: data tidak tersedia\n"

        starters = [p for p in players if p.get("is_starting")]
        missing  = [p for p in players if not p.get("is_starting")]
        venue_label = "@Home" if venue == "home" else "Away"

        # Team-level metrics dari starters
        metrics = _compute_player_team_metrics(starters, venue)
        lxg  = metrics.get("lineup_xg_projection")
        lxa  = metrics.get("lineup_xa_projection")
        lxgd = metrics.get("lineup_xg_diff")
        ldr  = metrics.get("lineup_def_rating")
        lor  = metrics.get("lineup_off_rating")
        lkp  = metrics.get("lineup_key_passes")
        lbc  = metrics.get("lineup_big_chances")
        ltb  = metrics.get("lineup_through_balls")
        ldrb = metrics.get("lineup_dribbles")
        lfd  = metrics.get("lineup_fouled_pg")

        # Header tim
        hparts = []
        if lxg  is not None: hparts.append(f"LineupXG({venue_label}):{lxg}/g")
        if lxa  is not None: hparts.append(f"LineupXA:{lxa}/g")
        if lxgd is not None:
            tag = "(regress!)" if lxgd > 3 else "(boost?)" if lxgd < -3 else ""
            hparts.append(f"xG_diff:{'+' if lxgd >= 0 else ''}{lxgd}{tag}")
        if ldr  is not None: hparts.append(f"DefRat:{ldr}")
        if lor  is not None: hparts.append(f"OffRat:{lor}")
        if lkp  is not None: hparts.append(f"KP:{lkp}/g")
        if lbc  is not None: hparts.append(f"BC:{lbc}/g")
        if ltb  is not None: hparts.append(f"TB:{ltb}/g")
        if ldrb is not None: hparts.append(f"Drb:{ldrb}/g")
        if lfd  is not None: hparts.append(f"FoulDrawn:{lfd}/g")
        header = f"  {team} [{venue_label}]"
        if hparts:
            header += " | " + " | ".join(hparts)
        header += ":"

        # Group starters by position
        grp_order = ["GK", "DEF", "MID", "FWD"]
        groups: dict[str, list] = {g: [] for g in grp_order}
        for p in starters:
            groups[_pos_group(p.get("position", ""))].append(p)

        lines = [header]
        for grp in grp_order:
            for i, p in enumerate(groups[grp]):
                name = (p.get("player_name") or "?")[:20]
                prefix = f"  {grp:<3} " if i == 0 else "       "
                vd = _get_venue_data(p, venue)
                parts = []

                if grp == "GK":
                    rat = p.get("home_rating" if venue == "home" else "away_rating")
                    app = p.get("home_appearances" if venue == "home" else "away_appearances")
                    if rat is not None: parts.append(f"Rat:{rat:.1f}({venue_label})")
                    if app is not None: parts.append(f"{app}app")
                    else:
                        rat_o = p.get("avg_rating")
                        if rat_o: parts.append(f"Rat:{rat_o:.1f}(ovr)")

                elif grp == "DEF":
                    dr  = (vd.get("defensive") or {}).get("def_rating") or p.get("def_rating")
                    tk  = (vd.get("defensive") or {}).get("tackles_pg") or p.get("tackles_pg")
                    it  = (vd.get("defensive") or {}).get("interceptions_pg") or p.get("interceptions_pg")
                    blk = (vd.get("defensive") or {}).get("blocks_pg") or p.get("blocks_pg")
                    clr = (vd.get("defensive") or {}).get("clearances_pg") or p.get("clearances_pg")
                    aer = p.get("aerial_won_pct") or p.get("aerial_won_pg")
                    app = p.get("home_appearances" if venue == "home" else "away_appearances")
                    if dr  is not None: parts.append(f"DefRat:{dr:.1f}({venue_label})")
                    if tk  is not None: parts.append(f"Tkl:{tk:.1f}")
                    if it  is not None: parts.append(f"Int:{it:.1f}")
                    if blk is not None: parts.append(f"Blk:{blk:.1f}")
                    if clr is not None: parts.append(f"Clr:{clr:.1f}")
                    if aer is not None: parts.append(f"Aer:{aer:.0f}{'%' if p.get('aerial_won_pct') else '/g'}")
                    if app is not None: parts.append(f"{app}app")

                elif grp == "MID":
                    rat  = p.get("home_rating" if venue == "home" else "away_rating")
                    vg   = p.get("home_goals" if venue == "home" else "away_goals")
                    app  = p.get("home_appearances" if venue == "home" else "away_appearances")
                    kp   = (vd.get("offensive") or {}).get("key_passes_pg") or p.get("key_passes_pg")
                    ast  = (vd.get("offensive") or {}).get("assists") or p.get("assists")
                    xg   = (vd.get("xg") or {}).get("xg_pg") or p.get("xg_pg")
                    xa   = (vd.get("xg") or {}).get("xa_pg") or p.get("xa_pg")
                    bc   = (vd.get("offensive") or {}).get("big_chances_created_pg") or p.get("big_chances_created_pg")
                    tb   = (vd.get("passing") or {}).get("through_balls_pg") or p.get("through_balls_pg")
                    drb  = (vd.get("offensive") or {}).get("dribbles_pg") or p.get("dribbles_pg")
                    tv   = (vd.get("offensive") or {}).get("turnovers_pg") or p.get("turnovers_pg")
                    pr   = (vd.get("passing") or {}).get("pass_rating") or p.get("pass_rating")
                    or_  = (vd.get("offensive") or {}).get("off_rating") or p.get("off_rating")
                    if rat is not None: parts.append(f"Rat:{rat:.1f}({venue_label})")
                    if vg  is not None and app: parts.append(f"G:{vg:.0f}/{app}app")
                    if xg  is not None: parts.append(f"xG:{xg:.2f}/g")
                    if xa  is not None: parts.append(f"xA:{xa:.2f}/g")
                    if kp  is not None: parts.append(f"KP:{kp:.1f}")
                    if bc  is not None: parts.append(f"BC:{bc:.1f}")
                    if tb  is not None: parts.append(f"TB:{tb:.1f}")
                    if drb is not None: parts.append(f"Drb:{drb:.1f}")
                    if tv  is not None: parts.append(f"TO:{tv:.1f}")
                    if pr  is not None: parts.append(f"PassRat:{pr:.1f}")
                    if ast is not None: parts.append(f"Ast:{ast:.0f}")
                    if or_ is not None: parts.append(f"OffRat:{or_:.1f}")

                elif grp == "FWD":
                    xg   = (vd.get("xg") or {}).get("xg_pg") or p.get("xg_pg")
                    xa   = (vd.get("xg") or {}).get("xa_pg") or p.get("xa_pg")
                    xgps = (vd.get("xg") or {}).get("xg_per_shot") or p.get("xg_per_shot")
                    xgd  = p.get("xg_diff")
                    vg   = p.get("home_goals" if venue == "home" else "away_goals")
                    app  = p.get("home_appearances" if venue == "home" else "away_appearances")
                    kp   = (vd.get("offensive") or {}).get("key_passes_pg") or p.get("key_passes_pg")
                    bc   = (vd.get("offensive") or {}).get("big_chances_created_pg") or p.get("big_chances_created_pg")
                    drb  = (vd.get("offensive") or {}).get("dribbles_pg") or p.get("dribbles_pg")
                    disp = (vd.get("offensive") or {}).get("dispossessed_pg") or p.get("dispossessed_pg")
                    tv   = (vd.get("offensive") or {}).get("turnovers_pg") or p.get("turnovers_pg")
                    offs = p.get("offsides_pg")
                    sot  = p.get("shots_on_target_pg") or p.get("shots_pg")
                    if xg   is not None: parts.append(f"xG:{xg:.2f}/g({venue_label})")
                    if xa   is not None: parts.append(f"xA:{xa:.2f}/g")
                    if vg   is not None and app: parts.append(f"G:{vg:.0f}/{app}app")
                    if xgd  is not None: parts.append(f"xGdiff:{'+' if xgd >= 0 else ''}{xgd:.1f}")
                    if xgps is not None: parts.append(f"xG/sh:{xgps:.3f}")
                    if sot  is not None: parts.append(f"SoT:{sot:.1f}/g")
                    if kp   is not None: parts.append(f"KP:{kp:.1f}")
                    if bc   is not None: parts.append(f"BC:{bc:.1f}")
                    if drb  is not None: parts.append(f"Drb:{drb:.1f}")
                    if disp is not None: parts.append(f"Disp:{disp:.1f}")
                    if tv   is not None: parts.append(f"TO:{tv:.1f}")
                    if offs is not None: parts.append(f"Offs:{offs:.1f}/g")

                stat_str = " | ".join(parts) if parts else "data terbatas"
                lines.append(f"{prefix}{name:<20} | {stat_str}")

        # Ringkasan pemain absen — dengan kartu & offsides untuk context suspensi
        if missing:
            miss_parts = []
            for p in missing:
                n    = (p.get("player_name") or "?")[:16]
                pos  = p.get("position", "?")
                rat  = p.get("avg_rating")
                xg   = p.get("xg_pg")
                yc   = p.get("yellow_cards")
                rc   = p.get("red_cards")
                offs = p.get("offsides_pg")
                s    = f"{n}({pos}"
                if rat:  s += f" Rat:{rat:.1f}"
                if xg:   s += f" xG:{xg:.2f}/g"
                # Kartu — relevan untuk context suspensi
                if yc is not None or rc is not None:
                    s += f" K:{yc or 0}Y/{rc or 0}R"
                if offs is not None and offs > 0.5:
                    s += f" Offs:{offs:.1f}/g"
                s += ")"
                miss_parts.append(s)
            lines.append(f"  [ABSEN: {' | '.join(miss_parts)}]")

        return "\n".join(lines) + "\n"

    sections = ["── STATS PEMAIN KUNCI ──\n"]
    sections.append(_fmt_side(home_players or [], home_team, "home"))
    sections.append(_fmt_side(away_players or [], away_team, "away"))
    return "\n" + "".join(sections) + "\n"


def _format_lineup_section(
    home_team: str,
    away_team: str,
    home_lineup: dict | None,
    away_lineup: dict | None,
) -> str:
    """Format lineup + pemain absen untuk prompt. Kosong jika tidak ada data."""
    if not home_lineup and not away_lineup:
        return ""

    lines = ["── LINEUP & KONDISI ──"]

    def _fmt_missing(p):
        kind = "inj" if "inj" in p.get("type", "").lower() else (
            "sus" if "sus" in p.get("type", "").lower() else "doubt"
        )
        parts = []
        if p.get("goals") is not None:
            parts.append(f"{p['goals']}G")
        if p.get("assists") is not None:
            parts.append(f"{p['assists']}A")
        if p.get("rating") is not None:
            parts.append(f"★{p['rating']}")
        stats_str = f" [{'/'.join(parts)}]" if parts else ""
        return f"{p['name']}({kind}{stats_str})"

    has_context_only = any(
        (lineup or {}).get("availability_confidence") == "context_only"
        and (lineup or {}).get("context_missing")
        for lineup in (home_lineup, away_lineup)
    )
    if has_context_only:
        lines.append(
            "UNCONFIRMED AVAILABILITY: no confirmed XI or formation for the side below; "
            "these reports must not be treated as confirmed absences or a primary directional signal."
        )
    for team, lineup, side in [
        (home_team, home_lineup, "HOME"),
        (away_team, away_lineup, "AWAY"),
    ]:
        if not lineup:
            continue
        formation = lineup.get("formation") or "?"
        missing   = lineup.get("missing", [])
        starting  = lineup.get("starting", [])
        context_missing = lineup.get("context_missing", [])

        if lineup.get("availability_confidence") == "context_only":
            lines.append(f"{side} {team}: XI/formation unconfirmed")
            if context_missing:
                miss_str = ", ".join(_fmt_missing(p) for p in context_missing[:8])
                lines.append(f"  Availability context only: {miss_str}")
            continue

        # Nama pemain starting XI (singkat)
        xi_names = ", ".join(p["name"] for p in starting[:11]) if starting else "N/A"
        lines.append(f"{side} {team} [{formation}]: {xi_names}")

        if missing:
            miss_str = ", ".join(_fmt_missing(p) for p in missing[:8])
            lines.append(f"  ⚠ Absen: {miss_str}")

    return "\n".join(lines) + "\n\n"
