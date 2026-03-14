def _format_odds_section(odds: dict, home_team: str = "", away_team: str = "") -> str:
    if not odds:
        return ""

    ht = home_team or "Home"
    at = away_team or "Away"
    lines = ["── MARKET ODDS (Sofascore/bet365) ──"]
    n   = odds.get("bookmaker_count", "?")
    vig = odds.get("h2h", {}).get("vig_pct", "?")
    lines.append(f"  Sumber: Sofascore | {n} bookmaker | Vig: {vig}%")

    # ── Full-time 1X2 ──────────────────────────────────────────────────────
    if "h2h" in odds:
        h = odds["h2h"]
        lines.append(f"  1X2    : {ht} {h['home']} | Draw {h['draw']} | {at} {h['away']}")
        lines.append(
            f"  Implied: {ht} {h['implied_home']*100:.1f}% | "
            f"Draw {h['implied_draw']*100:.1f}% | "
            f"{at} {h['implied_away']*100:.1f}% (no-vig)"
        )

    # ── Double Chance ──────────────────────────────────────────────────────
    if "double_chance" in odds:
        dc    = odds["double_chance"]
        parts = []
        if "1X" in dc: parts.append(f"1X {dc['1X']}")
        if "X2" in dc: parts.append(f"X2 {dc['X2']}")
        if "12" in dc: parts.append(f"12 {dc['12']}")
        if parts:
            lines.append(f"  DC     : {' | '.join(parts)}")

    # ── Draw No Bet ────────────────────────────────────────────────────────
    if "dnb" in odds:
        d = odds["dnb"]
        lines.append(f"  DNB    : {ht} {d['home']} | {at} {d['away']}")

    # ── First Half 1X2 ────────────────────────────────────────────────────
    if "h2h_ht" in odds:
        h = odds["h2h_ht"]
        lines.append(
            f"  HT 1X2 : {ht} {h['home']} (imp {h['implied_home']*100:.1f}%) | "
            f"Draw {h['draw']} ({h['implied_draw']*100:.1f}%) | "
            f"{at} {h['away']} ({h['implied_away']*100:.1f}%)"
        )

    # ── Asian Handicap (semua line) ────────────────────────────────────────
    if "spreads_lines" in odds:
        for s in odds["spreads_lines"]:
            lv   = s["line"]
            sign = "+" if lv > 0 else ""
            lines.append(
                f"  AH{sign}{lv}  : {ht} {s['home']} (imp {s['implied_home']*100:.1f}%) | "
                f"{at} {s['away']} (imp {s['implied_away']*100:.1f}%)"
            )
    elif "spreads" in odds:
        s    = odds["spreads"]
        lv   = s.get("line") or 0
        sign = "+" if float(lv) > 0 else ""
        lines.append(
            f"  AH{sign}{lv}  : {ht} {s['home']} (imp {s['implied_home']*100:.1f}%) | "
            f"{at} {s['away']} (imp {s['implied_away']*100:.1f}%)"
        )

    # ── Goals Over/Under (semua line) ─────────────────────────────────────
    if "totals_lines" in odds:
        for t in odds["totals_lines"]:
            lines.append(
                f"  O/U{t['line']:4.1f}: Over {t['over']} (imp {t['implied_over']*100:.1f}%) | "
                f"Under {t['under']} (imp {t['implied_under']*100:.1f}%)"
            )
    elif "totals" in odds:
        t    = odds["totals"]
        line = t.get("line") or "2.5"
        lines.append(
            f"  O/U {line}: Over {t['over']} (imp {t['implied_over']*100:.1f}%) | "
            f"Under {t['under']} (imp {t['implied_under']*100:.1f}%)"
        )

    # ── BTTS ──────────────────────────────────────────────────────────────
    if "btts" in odds:
        b     = odds["btts"]
        yes_o = b.get("home_odds") or b.get("home")
        no_o  = b.get("away_odds") or b.get("away")
        if yes_o and no_o:
            imp_y = 1 / yes_o
            imp_n = 1 / no_o
            tot   = imp_y + imp_n
            lines.append(
                f"  BTTS   : Yes {yes_o} (imp {imp_y/tot*100:.1f}%) | "
                f"No {no_o} (imp {imp_n/tot*100:.1f}%)"
            )

    # ── Cards & Corners ───────────────────────────────────────────────────
    aux = []
    if "cards_ou" in odds:
        c = odds["cards_ou"]
        aux.append(f"Kartu O/U {c['line']}: Over {c['over']} | Under {c['under']}")
    if "corners_ou" in odds:
        k = odds["corners_ou"]
        aux.append(f"Sudut O/U {k['line']}: Over {k['over']} | Under {k['under']}")
    if aux:
        lines.append(f"  Spesial: {' | '.join(aux)}")

    # ── First to Score ────────────────────────────────────────────────────
    if "first_to_score" in odds:
        f    = odds["first_to_score"]
        pts  = [f"{ht} {f['home']}"]
        if f.get("away"):    pts.append(f"{at} {f['away']}")
        if f.get("no_goal"): pts.append(f"No Goal {f['no_goal']}")
        lines.append(f"  1st Gol: {' | '.join(pts)}")

    lines.append(
        "\n  Bandingkan Poisson probability vs implied odds — jika selisih ≥8% → value bet."
        "\n  Jangan ikuti odds secara buta; pasar bisa mis-price, gunakan data xG sebagai acuan."
    )

    return "\n".join(lines)
