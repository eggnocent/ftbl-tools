def _format_poisson_section(p: dict, home_team: str, away_team: str) -> str:
    """Format hasil Poisson pre-computation untuk prompt — dasar matematis confidence."""
    lh = p["lambda_home"]
    la = p["lambda_away"]
    p1 = p["p1x2"]
    bt = p["p_btts"]

    top_str = "  ".join(
        f"{s['score']}({s['prob_pct']}%)"
        for s in p["top_scores"][:6]
    )

    def _ou_str(tbl):
        keys = ["0.5", "1.0", "1.5", "2.0", "2.5", "3.0", "3.5", "4.0", "4.5", "5.0"]
        return "  ".join(f"{k}→{tbl[k]}%" for k in keys if k in tbl)

    def _at_str(tbl):
        return "  ".join(f"{k}→{tbl[k]}%" for k in sorted(tbl))

    def _eu_str(tbl):
        keys = ["-2.0", "-1.5", "-1.0", "-0.5", "+0.0", "+0.5", "+1.0", "+1.5", "+2.0"]
        return "  ".join(f"{k}→{tbl[k]}%" for k in keys if k in tbl)

    def _ah_str(tbl):
        return "  ".join(f"{k}→{tbl[k]}%" for k in sorted(tbl, key=lambda x: float(x)))

    model_label = p.get("model_used", "Poisson")
    lines = [
        f"── ENSEMBLE MODEL: {model_label} (λ_Home={lh} [venue-specific], λ_Away={la} [venue-specific]) ──",
        f"  1X2    : Home {p1['home']}% | Draw {p1['draw']}% | Away {p1['away']}%",
        f"  BTTS   : Yes {bt['yes']}% | No {bt['no']}%",
        f"  Top skor: {top_str}",
        f"  O/U Std : {_ou_str(p['ou_table'])}",
        f"  AsianTtl: {_at_str(p['at_table'])}  ← quarter Over%",
        f"  EU HDP  : {_eu_str(p['eu_table'])}  ← P(Home win setelah HDP)",
        f"  AH Eff% : {_ah_str(p['ah_table'])}  ← P(Home eff win, quarter ball)",
    ]

    gap_ou = p.get("gap_ou_pct")
    gap_scores = p.get("gap_scores", {})
    if gap_ou is not None:
        gap_line = (
            f"  GAP O/U : P(Over 2.5) = {gap_ou}%  "
            f"[shots_h={gap_scores.get('shots_home_atk','?')} "
            f"def_h={gap_scores.get('shots_home_def','?')} "
            f"shots_a={gap_scores.get('shots_away_atk','?')} "
            f"def_a={gap_scores.get('shots_away_def','?')} "
            f"corners={gap_scores.get('gap_corners','?')} "
            f"GAP={gap_scores.get('gap_combined','?')}]"
            f"  ← Wheatcroft 2020 (shots+corners)"
        )
        lines.insert(3, gap_line)  # after BTTS line

    return "\n".join(lines)
