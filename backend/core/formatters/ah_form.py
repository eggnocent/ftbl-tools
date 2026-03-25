def _format_ah_form_section(
    home_team: str,
    away_team: str,
    home_ah_form: list[dict],
    away_ah_form: list[dict],
) -> str:
    """
    Format AH form historis kedua tim untuk prompt LLM.
    Setiap entry: {opponent, date, gf, ga, ah_line, ah_covered: True/False/None}
    """
    if not home_ah_form and not away_ah_form:
        return ""

    def _cover_label(covered: bool | None) -> str:
        if covered is True:
            return "✓ WIN"
        if covered is False:
            return "✗ LOSE"
        return "~ HALF"

    def _cover_rate(form: list[dict]) -> str:
        evaluable = [r for r in form if r["ah_covered"] is not None]
        if not evaluable:
            return "N/A"
        wins = sum(1 for r in evaluable if r["ah_covered"] is True)
        pct = round(wins / len(evaluable) * 100)
        return f"{wins}/{len(evaluable)} ({pct}%)"

    def _build_rows(form: list[dict], team: str, venue: str) -> list[str]:
        rows = []
        for r in form:
            sign = "+" if r["ah_line"] >= 0 else ""
            rows.append(
                f"  vs {r['opponent']:<22} {sign}{r['ah_line']:+.2f}  "
                f"{r['gf']}-{r['ga']} ({r['goal_diff']:+d})  {_cover_label(r['ah_covered'])}"
            )
        return rows

    lines = ["── AH FORM (predicted line as proxy) ──"]

    if home_ah_form:
        n = len(home_ah_form)
        lines.append(f"  {home_team} last {n} HOME: cover {_cover_rate(home_ah_form)}")
        lines.extend(_build_rows(home_ah_form, home_team, "home"))

    if away_ah_form:
        n = len(away_ah_form)
        lines.append(f"  {away_team} last {n} AWAY: cover {_cover_rate(away_ah_form)}")
        lines.extend(_build_rows(away_ah_form, away_team, "away"))

    return "\n".join(lines) + "\n"
