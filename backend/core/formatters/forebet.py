def _format_forebet_section(data: dict | None, home_team: str, away_team: str) -> str:
    """Format data Forebet untuk prompt sebagai second opinion algoritmik."""
    if not data or "prob_home" not in data:
        return ""

    ph   = data.get("prob_home", "?")
    pd   = data.get("prob_draw", "?")
    pa   = data.get("prob_away", "?")
    pred = data.get("prediction_1x2", "?")
    sc   = data.get("predicted_score", "?")
    avg  = data.get("avg_goals", "?")
    ou25 = data.get("prob_over25")
    ou15 = data.get("prob_over15")
    btts = data.get("prob_btts_yes")
    hf   = data.get("home_form", "")
    af   = data.get("away_form", "")

    lines = [
        "── FOREBET (Poisson Algoritmik, Second Opinion) ──",
        f"  1X2    : Home {ph}% | Draw {pd}% | Away {pa}%  → Pred: {pred}",
        f"  Score  : {sc}  Avg Goals: {avg}",
    ]
    ou_parts = []
    if ou15 is not None:
        ou_parts.append(f"O1.5:{ou15}%")
    if ou25 is not None:
        ou_parts.append(f"O2.5:{ou25}%")
    if ou_parts:
        lines.append(f"  O/U    : {' | '.join(ou_parts)}")
    if btts is not None:
        lines.append(f"  BTTS   : Yes {btts}%")
    if hf or af:
        lines.append(f"  Form   : {home_team}={hf or '?'}  {away_team}={af or '?'}")

    # H2H ringkasan dari Forebet
    h2h_list = data.get("h2h", [])
    if h2h_list:
        lines.append(f"  H2H ({len(h2h_list)} recent):")
        for m in h2h_list[:5]:
            lines.append(
                f"    {m.get('date','?')} {m.get('home_team','?')} "
                f"{m.get('home_score','?')}-{m.get('away_score','?')} "
                f"{m.get('away_team','?')} [{m.get('competition','?')}]"
            )

    return "\n".join(lines) + "\n\n"
