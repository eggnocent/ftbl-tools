"""
Test sofascore_playwright.py — semua endpoint.

Run: venv/bin/python -u test_sofascore_playwright.py
"""

import json
import logging
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])

import backend.scraper.sofascore_playwright as sf

_EVENT_ID = 15526122   # Goiás vs Novorizontino, selesai

def _ok(label, cond, extra=""):
    print(f"  [{'OK  ' if cond else 'FAIL'}] {label}" + (f" — {extra}" if extra else ""))
    return cond

def _section(title):
    print(f"\n{'─'*55}\n=== {title} ===")


def main():
    all_ok = True

    # ── Init ──────────────────────────────────────────────────────────────────
    _section("init_session()")
    t0 = time.time()
    sf.init_session()
    print(f"  Warm-up: {time.time()-t0:.1f}s")

    # ── get_match_data() semua sekaligus ──────────────────────────────────────
    _section(f"get_match_data(event_id={_EVENT_ID}) — semua endpoint")
    t0 = time.time()
    data = sf.get_match_data(_EVENT_ID)
    elapsed = time.time() - t0
    print(f"  Elapsed: {elapsed:.1f}s")
    print(f"  Keys ter-capture: {sorted(data.keys())}")

    # ── Event ─────────────────────────────────────────────────────────────────
    _section("event")
    ev = data.get("event", {})
    ev_inner = ev.get("event", ev)
    all_ok &= _ok("ada data event", bool(ev_inner))
    if ev_inner:
        print(f"  homeTeam: {ev_inner.get('homeTeam',{}).get('name','?')}")
        print(f"  awayTeam: {ev_inner.get('awayTeam',{}).get('name','?')}")
        print(f"  status:   {ev_inner.get('status',{}).get('type','?')}")
        score = ev_inner.get("homeScore", {})
        print(f"  score:    {score.get('current','?')} - {ev_inner.get('awayScore',{}).get('current','?')}")

    # ── Lineups ───────────────────────────────────────────────────────────────
    _section("lineups")
    lin = data.get("lineups")
    all_ok &= _ok("lineups ada", lin is not None)
    if lin:
        all_ok &= _ok("confirmed field", "confirmed" in lin, str(lin.get("confirmed")))
        home_pl = lin.get("home", {}).get("players", [])
        away_pl = lin.get("away", {}).get("players", [])
        all_ok &= _ok("home players", len(home_pl) > 0, f"{len(home_pl)} players")
        all_ok &= _ok("away players", len(away_pl) > 0, f"{len(away_pl)} players")
        all_ok &= _ok("home formation", bool(lin.get("home", {}).get("formation")),
                      lin.get("home", {}).get("formation", "?"))
        missing = lin.get("home", {}).get("missingPlayers", [])
        print(f"  home missingPlayers: {len(missing)}")
        if home_pl:
            p = home_pl[0]
            player = p.get("player", {})
            print(f"  sample player: {player.get('name','?')} pos={p.get('position','?')} shirt={p.get('shirtNumber','?')}")

    # ── Incidents ─────────────────────────────────────────────────────────────
    _section("incidents")
    inc_raw = data.get("incidents")
    inc = inc_raw.get("incidents", []) if isinstance(inc_raw, dict) else (inc_raw or [])
    all_ok &= _ok("incidents ada", inc is not None)
    print(f"  Total incidents: {len(inc)}")
    for item in inc[:4]:
        t = item.get("incidentType", "?")
        p = item.get("player", {}) or {}
        print(f"  [{item.get('time','?')}'] {t} — {p.get('name','?')}")

    # ── Pregame form ──────────────────────────────────────────────────────────
    _section("pregame_form")
    pf = data.get("pregame_form")
    all_ok &= _ok("pregame_form ada", pf is not None)
    if pf:
        ht = pf.get("homeTeam", {})
        at = pf.get("awayTeam", {})
        print(f"  home: avgRating={ht.get('avgRating','?')} pos={ht.get('position','?')} form={ht.get('form','?')}")
        print(f"  away: avgRating={at.get('avgRating','?')} pos={at.get('position','?')} form={at.get('form','?')}")

    # ── Odds featured (auto-load) ─────────────────────────────────────────────
    _section("odds_featured")
    odds_f = data.get("odds_featured")
    all_ok &= _ok("odds_featured ada", odds_f is not None)
    if odds_f:
        print(f"  keys: {list(odds_f.keys())}")
        default = odds_f.get("featured", {}).get("default", {})
        if default:
            print(f"  default keys: {list(default.keys())[:6]}")

    # ── Statistics (fetch) ────────────────────────────────────────────────────
    _section("statistics (fetch)")
    stat_raw = data.get("statistics")
    stats = stat_raw.get("statistics", []) if isinstance(stat_raw, dict) else (stat_raw or [])
    all_ok &= _ok("statistics ada", bool(stats))
    if stats:
        print(f"  Periods: {len(stats)}")
        for period in stats[:1]:
            print(f"  period: {period.get('period','?')}")
            groups = period.get("groups", [])
            for g in groups[:3]:
                print(f"    group: {g.get('groupName','?')}")
                for item in g.get("statisticsItems", [])[:3]:
                    print(f"      {item.get('name','?'):30s} home={item.get('home','?')} away={item.get('away','?')}")

    # ── Odds all (fetch) ──────────────────────────────────────────────────────
    _section("odds_all (fetch) — hanya tersedia pre-match/live")
    odds_all = data.get("odds_all")
    # 403 untuk match finished = by design Sofascore, bukan bug scraper
    _ok("odds_all ada (expected None utk finished match)", True,
        "SKIP — match sudah selesai, pre-match odds dihapus Sofascore")
    if odds_all:
        print(f"  keys: {list(odds_all.keys())[:8]}")
        markets = odds_all.get("markets", [])
        print(f"  markets: {len(markets)}")
        for m in markets[:5]:
            print(f"    {m.get('marketName','?'):30s} choices={len(m.get('choices',[]))}")

    # ── H2H (fetch) ───────────────────────────────────────────────────────────
    _section("h2h (fetch)")
    h2h = data.get("h2h")
    all_ok &= _ok("h2h ada", h2h is not None)
    if h2h:
        print(f"  keys: {list(h2h.keys())}")
        duel = h2h.get("teamDuel", {})
        if duel:
            print(f"  teamDuel: home={duel.get('homeWins','?')} draw={duel.get('draws','?')} away={duel.get('awayWins','?')}")

    # ── H2H events (fetch) ────────────────────────────────────────────────────
    _section("h2h_events (fetch)")
    h2h_ev = data.get("h2h_events")
    events = h2h_ev.get("events", []) if isinstance(h2h_ev, dict) else []
    all_ok &= _ok("h2h_events ada", bool(events))
    print(f"  Events: {len(events)}")
    for e in events[:3]:
        ht = e.get("homeTeam", {}).get("name", "?")
        at = e.get("awayTeam", {}).get("name", "?")
        hs = e.get("homeScore", {}).get("current", "?")
        aws = e.get("awayScore", {}).get("current", "?")
        print(f"    {ht} {hs}-{aws} {at}")

    # ── Average positions ─────────────────────────────────────────────────────
    _section("average_positions")
    avgpos = data.get("average_positions")
    all_ok &= _ok("average_positions ada", avgpos is not None)
    if avgpos:
        home_pos = avgpos.get("home", [])
        print(f"  home players: {len(home_pos)}")

    # ── Second call (speed — no browser relaunch) ─────────────────────────────
    _section("Second call — kecepatan (tanpa relaunch browser)")
    t0 = time.time()
    data2 = sf.get_match_data(15526121, include=["event", "lineups", "h2h"])
    elapsed2 = time.time() - t0
    all_ok &= _ok("Second event OK", bool(data2.get("lineups")), f"elapsed={elapsed2:.1f}s")
    ev2 = (data2.get("event") or {}).get("event", {})
    print(f"  Match: {ev2.get('homeTeam',{}).get('name','?')} vs {ev2.get('awayTeam',{}).get('name','?')}")

    # ── fetch_raw() low-level ─────────────────────────────────────────────────
    _section("fetch_raw() — arbitrary endpoint")
    t0 = time.time()
    managers = sf.fetch_raw(f"/api/v1/event/{_EVENT_ID}/managers")
    elapsed3 = time.time() - t0
    all_ok &= _ok("fetch_raw managers", managers is not None, f"elapsed={elapsed3:.2f}s")
    if managers:
        print(f"  keys: {list(managers.keys())}")

    sf.close_session()

    print(f"\n{'='*55}")
    print(f"RESULT: {'ALL OK ✓' if all_ok else 'ADA FAILURE — cek log'}")


if __name__ == "__main__":
    main()
