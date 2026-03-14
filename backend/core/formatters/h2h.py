from datetime import datetime


def _format_h2h(home_team: str, away_team: str, h2h: list[dict]) -> str:
    lines = ["── HEAD TO HEAD (5 pertemuan terakhir) ──"]

    if not h2h:
        lines.append("  Tidak ada data H2H tersedia")
        return "\n".join(lines)

    home_wins = draw = away_wins = 0
    total_goals = []

    for match in h2h[:5]:
        date = match.get("match_date", "")
        if isinstance(date, datetime):
            date = date.strftime("%d %b %Y")

        h  = match.get("home_team", "?")
        a  = match.get("away_team", "?")
        hs = match.get("home_score")
        as_ = match.get("away_score")

        if hs is None or as_ is None:
            lines.append(f"  {date}: {h} vs {a} (skor N/A)")
            continue

        result_str = "—"
        if h == home_team:
            if hs > as_:
                result_str = f"✓ {home_team} menang"; home_wins += 1
            elif hs == as_:
                result_str = "Imbang"; draw += 1
            else:
                result_str = f"✓ {away_team} menang"; away_wins += 1
        else:
            if as_ > hs:
                result_str = f"✓ {home_team} menang"; home_wins += 1
            elif hs == as_:
                result_str = "Imbang"; draw += 1
            else:
                result_str = f"✓ {away_team} menang"; away_wins += 1

        tg = hs + as_
        total_goals.append(tg)
        lines.append(f"  {date}: {h} {hs}–{as_} {a} ({tg} gol) — {result_str}")

    avg_h2h_goals = round(sum(total_goals) / len(total_goals), 1) if total_goals else None
    over25_h2h    = sum(1 for g in total_goals if g > 2) if total_goals else 0

    lines.append(f"  Ringkasan: {home_team} {home_wins}W – {draw}D – {away_wins}W {away_team}")
    if avg_h2h_goals is not None:
        lines.append(
            f"  Avg gol H2H: {avg_h2h_goals}/match | Over 2.5: {over25_h2h}/{len(total_goals)} match"
        )

    return "\n".join(lines)
