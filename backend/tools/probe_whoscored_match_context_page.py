"""Probe WhoScored match context pages without writing to the database.

This tool deliberately uses normal HTTP/browser rendering only. It does not use
stealth plugins, proxies, CAPTCHA bypasses, or persisted cookies.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup


NORMAL_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch_url_normal(url: str) -> dict:
    try:
        response = requests.get(url, headers=NORMAL_HEADERS, timeout=40)
    except Exception as exc:
        return {
            "status": "FAILED",
            "mode": "url",
            "http_status": None,
            "url": url,
            "reason": "REQUEST_FAILED",
            "error": str(exc),
            "html": None,
        }
    if response.status_code == 403:
        return {
            "status": "FAILED",
            "mode": "url",
            "http_status": 403,
            "url": url,
            "reason": "WHOSCORED_PROVIDER_FORBIDDEN",
            "html": None,
        }
    if response.status_code >= 400:
        return {
            "status": "FAILED",
            "mode": "url",
            "http_status": response.status_code,
            "url": url,
            "reason": "HTTP_ERROR",
            "html": None,
        }
    return {
        "status": "SUCCESS",
        "mode": "url",
        "http_status": response.status_code,
        "url": url,
        "html": response.text,
    }


def load_html_file(path: str) -> dict:
    html = Path(path).read_text(encoding="utf-8")
    return {
        "status": "SUCCESS",
        "mode": "html_file",
        "http_status": None,
        "url": str(path),
        "html": html,
    }


def fetch_url_browser_render(url: str, output_html: str | None = None) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        return {
            "status": "FAILED",
            "mode": "browser_render",
            "http_status": None,
            "url": url,
            "reason": "BROWSER_RENDER_UNAVAILABLE",
            "error": str(exc),
            "html": None,
        }
    try:
        with sync_playwright() as p:
            browser = p.firefox.launch(headless=True)
            context = browser.new_context(user_agent=NORMAL_HEADERS["User-Agent"], locale="en-US")
            page = context.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(7000)
            html = page.content()
            browser.close()
        if output_html:
            Path(output_html).parent.mkdir(parents=True, exist_ok=True)
            Path(output_html).write_text(html, encoding="utf-8")
        return {
            "status": "SUCCESS",
            "mode": "browser_render",
            "http_status": response.status if response else None,
            "url": url,
            "html": html,
        }
    except Exception as exc:
        return {
            "status": "FAILED",
            "mode": "browser_render",
            "http_status": None,
            "url": url,
            "reason": "BROWSER_RENDER_FAILED",
            "error": str(exc),
            "html": None,
        }


def parse_whoscored_match_context_from_html(html: str, url: str | None = None) -> dict:
    if not html:
        return {
            "match_header": {},
            "previous_meetings": [],
            "fixtures": {"home": [], "away": []},
            "venue_context": {},
            "warnings": ["HTML_EMPTY"],
            "debug": {},
        }
    soup = BeautifulSoup(html, "html.parser")
    header = parse_match_header(soup, url=url)
    previous = parse_previous_meetings(soup)
    fixtures = parse_team_fixtures_form(soup, header=header)
    venue = parse_venue_or_kickoff_context(soup, header=header)
    debug = build_debug_sections(soup)
    warnings = []
    if not header.get("home_team_name") or not header.get("away_team_name"):
        warnings.append("MATCH_HEADER_INCOMPLETE")
    if not previous:
        warnings.append("PREVIOUS_MEETINGS_NOT_FOUND")
    if not fixtures["home"] or not fixtures["away"]:
        warnings.append("FIXTURES_INCOMPLETE")
    if not venue.get("venue_name"):
        warnings.append("VENUE_NOT_PRESENT_IN_PARSED_DOM")
    return {
        "match_header": header,
        "previous_meetings": previous,
        "fixtures": fixtures,
        "venue_context": venue,
        "warnings": warnings,
        "debug": debug,
    }


def parse_match_header(soup: BeautifulSoup, url: str | None = None) -> dict:
    text = _clean_text(soup.get_text(" "))
    whoscored_match_id = _match_id_from_url(url)
    slug_data = _header_from_slug(url)
    teams = _teams_from_dom(soup)
    kickoff_time = _first_match(text, r"\b([01]?\d|2[0-3]):[0-5]\d\b")
    date_text = _first_match(text, r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+\d{1,2}[-\s][A-Za-z]{3}[-\s]\d{2,4}\b")
    competition = _competition_from_dom(soup) or slug_data.get("competition")
    confidence = "dom" if _competition_from_dom(soup) else "slug_fallback"
    return {
        "whoscored_match_id": whoscored_match_id,
        "competition": competition,
        "competition_confidence": confidence if competition else None,
        "home_team_name": teams.get("home") or slug_data.get("home_team_name"),
        "away_team_name": teams.get("away") or slug_data.get("away_team_name"),
        "kickoff_time": kickoff_time,
        "match_date_text": date_text,
        "source_url": url,
    }


def parse_previous_meetings(soup: BeautifulSoup) -> list[dict]:
    section = _section_after_heading(soup, ("previous meetings", "head to head", "last 6"))
    rows = _extract_table_like_rows(section)
    meetings: list[dict] = []
    for row in rows:
        parsed = _parse_meeting_cells(row)
        if parsed:
            parsed["order"] = len(meetings) + 1
            meetings.append(parsed)
        if len(meetings) >= 6:
            break
    return meetings


def parse_team_fixtures_form(soup: BeautifulSoup, header: dict | None = None) -> dict:
    header = header or parse_match_header(soup)
    section = _section_after_heading(soup, ("fixtures", "form"))
    home_name = header.get("home_team_name")
    away_name = header.get("away_team_name")
    fixtures = {"home": [], "away": []}
    side_blocks = _fixture_side_blocks(section, home_name, away_name)
    for side, block in side_blocks.items():
        for row in _extract_table_like_rows(block):
            parsed = _parse_fixture_cells(row, side_team_name=home_name if side == "home" else away_name)
            if parsed:
                parsed["order"] = len(fixtures[side]) + 1
                fixtures[side].append(parsed)
            if len(fixtures[side]) >= 5:
                break
    if not fixtures["home"] and not fixtures["away"]:
        rows = _extract_table_like_rows(section)
        for row in rows:
            parsed_home = _parse_fixture_cells(row, side_team_name=home_name)
            parsed_away = _parse_fixture_cells(row, side_team_name=away_name)
            if parsed_home and len(fixtures["home"]) < 5:
                parsed_home["order"] = len(fixtures["home"]) + 1
                fixtures["home"].append(parsed_home)
            if parsed_away and len(fixtures["away"]) < 5:
                parsed_away["order"] = len(fixtures["away"]) + 1
                fixtures["away"].append(parsed_away)
    return fixtures


def parse_venue_or_kickoff_context(soup: BeautifulSoup, header: dict | None = None) -> dict:
    header = header or parse_match_header(soup)
    text = _clean_text(soup.get_text(" "))
    venue_name = None
    for label in ("Venue", "Stadium"):
        match = re.search(rf"{label}\s*[:\-]\s*([^|·\n]+)", text, re.IGNORECASE)
        if match:
            venue_name = match.group(1).strip()
            break
    return {
        "kickoff_time": header.get("kickoff_time"),
        "match_date_text": header.get("match_date_text"),
        "venue_name": venue_name,
        "venue_country": None,
        "is_neutral": None,
        "neutral_reason": None if venue_name else "NOT_PRESENT_IN_PARSED_DOM",
    }


def build_probe_result(fetch: dict, parsed: dict | None = None) -> dict:
    if fetch.get("status") != "SUCCESS":
        return {
            "fetch": {k: fetch.get(k) for k in ("status", "mode", "http_status", "url", "reason", "error") if fetch.get(k) is not None},
            "parse": {"status": "SKIPPED_NO_HTML"},
            "data": {"match_header": {}, "previous_meetings": [], "fixtures": {"home": [], "away": []}, "venue_context": {}},
        }
    parsed = parsed or parse_whoscored_match_context_from_html(fetch.get("html") or "", fetch.get("url"))
    header = parsed["match_header"]
    previous = parsed["previous_meetings"]
    fixtures = parsed["fixtures"]
    sections_found = {
        "match_header": bool(header.get("home_team_name") and header.get("away_team_name")),
        "previous_meetings": bool(previous),
        "fixtures": bool(fixtures["home"] or fixtures["away"]),
        "venue_context": bool(parsed["venue_context"]),
    }
    counts = {
        "previous_meetings": len(previous),
        "home_fixtures": len(fixtures["home"]),
        "away_fixtures": len(fixtures["away"]),
    }
    if sections_found["match_header"] and counts["previous_meetings"] >= 6 and counts["home_fixtures"] >= 5 and counts["away_fixtures"] >= 5:
        status = "PASS"
    elif sections_found["match_header"] and (counts["previous_meetings"] or counts["home_fixtures"] or counts["away_fixtures"]):
        status = "WARN"
    else:
        status = "FAIL"
    return {
        "fetch": {k: fetch.get(k) for k in ("status", "mode", "http_status", "url") if fetch.get(k) is not None},
        "parse": {
            "status": status,
            "whoscored_match_id": header.get("whoscored_match_id"),
            "sections_found": sections_found,
            "counts": counts,
            "warnings": parsed.get("warnings") or [],
        },
        "data": {
            "match_header": header,
            "previous_meetings": previous,
            "fixtures": fixtures,
            "venue_context": parsed["venue_context"],
        },
    }


def build_debug_sections(soup: BeautifulSoup) -> dict:
    text = _clean_text(soup.get_text(" "))
    return {
        "tables_count": len(soup.find_all("table")),
        "rows_count": len(soup.find_all("tr")),
        "previous_meetings_snippet": _snippet_around(text, "Previous Meetings") or _snippet_around(text, "Head to Head"),
        "fixtures_snippet": _snippet_around(text, "Fixtures"),
        "selector_candidates": {
            "previous_meetings_heading": bool(_find_heading(soup, ("previous meetings", "head to head", "last 6"))),
            "fixtures_heading": bool(_find_heading(soup, ("fixtures", "form"))),
        },
    }


def _section_after_heading(soup: BeautifulSoup, labels: tuple[str, ...]):
    heading = _find_heading(soup, labels)
    if not heading:
        return soup
    container = heading
    for parent in heading.parents:
        parent_text = _clean_text(parent.get_text(" "))
        if any(label in parent_text.casefold() for label in labels) and (parent.find("table") or parent.find_all(["tr", "li"])):
            container = parent
            break
    return container


def _find_heading(soup: BeautifulSoup, labels: tuple[str, ...]):
    for node in soup.find_all(string=True):
        text = _clean_text(str(node)).casefold()
        if any(label in text for label in labels):
            return node.parent
    return None


def _extract_table_like_rows(section) -> list[list[str]]:
    if not section:
        return []
    rows: list[list[str]] = []
    for tr in section.find_all("tr"):
        cells = [_clean_text(cell.get_text(" ")) for cell in tr.find_all(["th", "td"])]
        cells = [cell for cell in cells if cell]
        if len(cells) >= 3:
            rows.append(cells)
    if rows:
        return rows
    for item in section.find_all(["li", "div"]):
        data_row = item.get("data-row") or item.get("role") == "row"
        classes = " ".join(item.get("class") or [])
        if not (data_row or "row" in classes.lower() or "fixture" in classes.lower() or "meeting" in classes.lower()):
            continue
        cells = [_clean_text(child.get_text(" ")) for child in item.find_all(["span", "a", "div"], recursive=False)]
        cells = [cell for cell in cells if cell]
        if len(cells) >= 3:
            rows.append(cells)
    return rows


def _parse_meeting_cells(cells: list[str]) -> dict | None:
    joined = " ".join(cells)
    score = _score_from_text(joined)
    if not score:
        return None
    date_text = _first_cell_matching(cells, r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}") or _first_cell_matching(cells, r"\d{1,2}-[A-Za-z]{3}-\d{2,4}")
    score_index = next((i for i, cell in enumerate(cells) if _score_from_text(cell)), None)
    if score_index is None:
        return None
    before = cells[:score_index]
    after = cells[score_index + 1:]
    home = _last_team_cell(before)
    away = _first_team_cell(after)
    if not home or not away:
        teams = _team_candidates(cells)
        if len(teams) >= 2:
            home, away = teams[-2], teams[-1]
    return {
        "competition_code": _competition_code(cells),
        "date": date_text,
        "home_team_name": home,
        "away_team_name": away,
        "home_score": score[0],
        "away_score": score[1],
        "raw_score": score[2],
        "source": "whoscored_dom",
    }


def _parse_fixture_cells(cells: list[str], side_team_name: str | None) -> dict | None:
    joined = " ".join(cells)
    score = _score_from_text(joined)
    if not score or not side_team_name:
        return None
    team_cells = _team_candidates(cells)
    if side_team_name not in team_cells:
        return None
    score_index = next((i for i, cell in enumerate(cells) if _score_from_text(cell)), None)
    team_index = team_cells.index(side_team_name)
    teams_near_score = _team_candidates(cells[max(0, (score_index or 0) - 3):(score_index or 0) + 4])
    if len(teams_near_score) >= 2:
        left_team, right_team = teams_near_score[0], teams_near_score[1]
    else:
        left_team = team_cells[max(0, team_index - 1)] if team_index > 0 else side_team_name
        right_team = team_cells[team_index + 1] if team_index + 1 < len(team_cells) else None
    if left_team == side_team_name:
        score_for, score_against = score[0], score[1]
        opponent = right_team
        venue_side = "home"
    else:
        score_for, score_against = score[1], score[0]
        opponent = left_team
        venue_side = "away"
    result = _first_cell_matching(cells, r"^[WDL]$") or _result_from_score(score_for, score_against)
    return {
        "competition_code": _competition_code(cells),
        "team_name": side_team_name,
        "opponent_name": opponent,
        "date": _first_cell_matching(cells, r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}") or _first_cell_matching(cells, r"\d{1,2}-[A-Za-z]{3}-\d{2,4}"),
        "score_for": score_for,
        "score_against": score_against,
        "raw_score": score[2],
        "result": result,
        "venue_side": venue_side or "unknown",
        "source": "whoscored_dom",
    }


def _fixture_side_blocks(section, home_name: str | None, away_name: str | None) -> dict:
    blocks: dict[str, Any] = {"home": section, "away": section}
    if not section:
        return blocks
    for side, name in (("home", home_name), ("away", away_name)):
        candidates = []
        for node in section.find_all(attrs={"data-side": side}):
            candidates.append(node)
        if name:
            for node in section.find_all(["section", "div", "table"]):
                text = _clean_text(node.get_text(" "))
                if name in text and ("Fixtures" in text or len(node.find_all("tr")) >= 5):
                    candidates.append(node)
        if candidates:
            blocks[side] = min(candidates, key=lambda n: len(_clean_text(n.get_text(" "))))
    return blocks


def _teams_from_dom(soup: BeautifulSoup) -> dict:
    for selector in (
        "[data-home-team], [data-away-team]",
        ".match-header",
        ".match-centre-header",
        "header",
    ):
        for node in soup.select(selector):
            home = node.get("data-home-team")
            away = node.get("data-away-team")
            if home and away:
                return {"home": home, "away": away}
            links = [_clean_text(a.get_text(" ")) for a in node.find_all(["a", "span"]) if _clean_text(a.get_text(" "))]
            if "vs" in " ".join(links).casefold() and len(links) >= 2:
                teams = [item for item in links if not re.search(r"\d|:|vs", item, re.I)]
                if len(teams) >= 2:
                    return {"home": teams[0], "away": teams[-1]}
    return {}


def _competition_from_dom(soup: BeautifulSoup) -> str | None:
    for selector in (".competition", "[data-competition]", ".tournament", ".breadcrumb"):
        node = soup.select_one(selector)
        if node:
            return node.get("data-competition") or _clean_text(node.get_text(" "))
    return None


def _header_from_slug(url: str | None) -> dict:
    if not url:
        return {}
    slug = urlparse(url).path.rstrip("/").split("/")[-1]
    parts = slug.split("-")
    if len(parts) < 4:
        return {}
    home = _title_from_slug(parts[-2])
    away = _title_from_slug(parts[-1])
    competition = " ".join(_title_from_slug(part) for part in parts[:-2])
    return {"competition": competition, "home_team_name": home, "away_team_name": away}


def _match_id_from_url(url: str | None) -> str | None:
    if not url:
        return None
    match = re.search(r"/matches/(\d+)/", url)
    return match.group(1) if match else None


def _score_from_text(text: str) -> tuple[int, int, str] | None:
    match = re.search(r"\b(\d{1,2})\s*:\s*(\d{1,2})\b", text)
    if not match:
        match = re.search(r"(?<!\d[-/.])\b(\d{1,2})\s*-\s*(\d{1,2})\b(?![-/.]\d)", text)
    if not match:
        return None
    raw = f"{match.group(1)}:{match.group(2)}"
    return int(match.group(1)), int(match.group(2)), raw


def _result_from_score(score_for: int | None, score_against: int | None) -> str | None:
    if score_for is None or score_against is None:
        return None
    if score_for > score_against:
        return "W"
    if score_for < score_against:
        return "L"
    return "D"


def _competition_code(cells: list[str]) -> str | None:
    for cell in cells:
        if re.fullmatch(r"[A-Z]{2,6}", cell):
            return cell
    return None


def _team_candidates(cells: list[str]) -> list[str]:
    out = []
    for cell in cells:
        if _score_from_text(cell):
            continue
        if re.fullmatch(r"[A-Z]{1,6}", cell):
            continue
        if re.search(r"\d{1,2}[-/.]\d{1,2}|[WDL]$|^\d+$", cell):
            continue
        if len(cell) >= 2:
            out.append(cell)
    return out


def _last_team_cell(cells: list[str]) -> str | None:
    teams = _team_candidates(cells)
    return teams[-1] if teams else None


def _first_team_cell(cells: list[str]) -> str | None:
    teams = _team_candidates(cells)
    return teams[0] if teams else None


def _first_cell_matching(cells: list[str], pattern: str) -> str | None:
    for cell in cells:
        if re.search(pattern, cell):
            return cell
    return None


def _first_match(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(0) if match else None


def _snippet_around(text: str, needle: str, radius: int = 900) -> str | None:
    idx = text.casefold().find(needle.casefold())
    if idx < 0:
        return None
    return text[max(0, idx - radius):idx + radius]


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _title_from_slug(value: str) -> str:
    aliases = {"fifa": "FIFA", "uefa": "UEFA", "wc": "WC"}
    return aliases.get(value.casefold(), value.replace("_", " ").title())


def _write_json(path: str | None, payload: dict) -> None:
    if not path:
        return
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _print_403_instruction() -> None:
    print("Normal HTTP fetch returned 403.")
    print("Open the page in browser, wait until Head to Head tab is rendered, then save rendered HTML and run:")
    print("venv/bin/python -m backend.tools.probe_whoscored_match_context_page \\")
    print("  --html-file data/samples/whoscored_match_1953900_rendered.html \\")
    print("  --output-json logs/probe_whoscored_1953900.json")
    print("Do not put cookies in the repo and do not commit sample HTML if it contains sensitive data.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe WhoScored match context page parsing")
    parser.add_argument("--url")
    parser.add_argument("--html-file")
    parser.add_argument("--browser-render", action="store_true")
    parser.add_argument("--output-html")
    parser.add_argument("--output-json")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--dump-sections")
    args = parser.parse_args()

    if args.html_file:
        fetch = load_html_file(args.html_file)
    elif args.url and args.browser_render:
        fetch = fetch_url_browser_render(args.url, args.output_html)
    elif args.url:
        fetch = fetch_url_normal(args.url)
    else:
        raise SystemExit("--url or --html-file is required")

    if fetch.get("status") == "SUCCESS":
        parsed = parse_whoscored_match_context_from_html(fetch.get("html") or "", fetch.get("url") if args.url else None)
        result = build_probe_result(fetch, parsed)
        if args.dump_sections:
            _write_json(args.dump_sections, parsed.get("debug") or {})
    else:
        result = build_probe_result(fetch)
        if fetch.get("http_status") == 403:
            _print_403_instruction()
    _write_json(args.output_json, result)
    if args.debug or not args.output_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
