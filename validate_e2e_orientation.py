"""
E2E audit #5 — verifikasi flip orientasi lineup/stats/H2H/odds di match yang
TERBUKTI terbalik (22704 Azerbaijan vs San Marino; Sofascore: San Marino home).

Patient: probe IP tiap 15 mnt (max 8 round) sampai pulih, lalu jalankan sekali.
PASS bila: (1) warning flip ter-trigger, (2) odds h2h orientasi waras
(Azerbaijan=home kita harus favorit, odds < away), (3) H2H record condong
Azerbaijan setelah flip, (4) home_form berisi match Azerbaijan.
"""
import logging
import time

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("e2e")

from backend.models.database import SessionLocal, Match, MatchLineup
from backend.scraper.sofascore_http import make_session, api_get, SofascoreChallengeError

MATCH_ID = 22704
MAX_ROUNDS = 8
SLEEP_S = 900


def ip_ok() -> bool:
    try:
        with make_session() as s:
            api_get(s, "/unique-tournament/17/seasons")
            # endpoint /event lebih sensitif — probe juga
            api_get(s, "/event/12436870")  # event tua sembarang; non-200 selain challenge → tetap ok
        return True
    except SofascoreChallengeError:
        return False
    except Exception:
        return False


def main():
    db = SessionLocal()
    m = db.query(Match).filter(Match.id == MATCH_ID).first()
    lu = db.query(MatchLineup).filter(MatchLineup.match_id == MATCH_ID).first()
    log.info(f"Target: {m.home_team} vs {m.away_team} | event {lu.sofascore_event_id}")

    for rnd in range(1, MAX_ROUNDS + 1):
        if ip_ok():
            log.info(f"IP PULIH (round {rnd}) — jalankan E2E...")
            break
        log.info(f"[round {rnd}/{MAX_ROUNDS}] masih ke-flag — tidur {SLEEP_S//60} mnt")
        time.sleep(SLEEP_S)
    else:
        log.info("GAGAL: IP tak pulih dalam batas waktu — jalankan ulang nanti")
        return

    # tangkap warning flip
    flip_fired = {"v": False}

    class _H(logging.Handler):
        def emit(self, rec):
            if "TERBALIK" in rec.getMessage():
                flip_fired["v"] = True

    logging.getLogger("backend.scraper.sofascore").addHandler(_H())

    from backend.scraper.sofascore import find_and_scrape
    event_id, data = find_and_scrape(
        m.home_team, m.away_team, m.match_date, known_event_id=lu.sofascore_event_id
    )
    if not event_id:
        log.info("FAIL: find_and_scrape tidak mengembalikan event")
        return

    checks = []
    checks.append(("flip warning ter-trigger", flip_fired["v"]))

    odds = data.get("odds") or []
    h2h_odds = next((o for o in odds if o.get("market") == "h2h"), None)
    if h2h_odds:
        ok = (h2h_odds.get("home_odds") or 99) < (h2h_odds.get("away_odds") or 0)
        checks.append((f"odds h2h waras (home {h2h_odds.get('home_odds')} < away {h2h_odds.get('away_odds')})", ok))
    else:
        checks.append(("odds h2h tersedia", False))

    h2h = data.get("h2h") or {}
    hw, aw = h2h.get("home_wins", 0), h2h.get("away_wins", 0)
    checks.append((f"H2H condong Azerbaijan (home {hw} ≥ away {aw})", hw >= aw))

    hf = h2h.get("home_form") or []
    az_in_hf = sum(1 for e in hf if "Azerbaijan" in (e.get("home_team", "") + e.get("away_team", "")))
    checks.append((f"home_form = match Azerbaijan ({az_in_hf}/{len(hf)})", len(hf) == 0 or az_in_hf >= max(1, len(hf) - 1)))

    st = data.get("statistics") or {}
    log.info(f"statistics keys: {sorted(st.keys())[:6]}{'...' if len(st) > 6 else ''}")

    log.info("\n══ HASIL E2E #5 ══")
    all_ok = True
    for name, ok in checks:
        log.info(f"  {'PASS ✓' if ok else 'FAIL ✗'}  {name}")
        all_ok &= ok
    log.info(f"\n{'✅ E2E PASS' if all_ok else '❌ E2E ADA FAIL — periksa di atas'}")


if __name__ == "__main__":
    main()
