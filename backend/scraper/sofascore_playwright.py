"""
Sofascore Playwright transport — intercept + in-browser fetch.

Temuan (2026-06-14): curl_cffi ke `api.sofascore.com` kena 403 challenge karena
CF Bot Management terikat TLS fingerprint. Browser Sofascore justru pakai
`www.sofascore.com/api/v1/` sebagai API host → 200 semua dari dalam browser.

Strategi:
  A) INTERCEPT (otomatis): navigasi ke /event/{id} → Angular auto-fire AJAX
     → tangkap response sebelum DOM render. Endpoint yang auto-load:
       event, lineups, incidents, pregame-form, average-positions, odds/1/featured

  B) FETCH (on-demand): endpoint yang butuh klik tab dipanggil via
     page.evaluate(fetch(...)) dari dalam browser yang sudah warm-up.
     Endpoint via fetch: statistics, odds/1/all, h2h, h2h/events

Singleton: satu Playwright browser hidup per proses, reuse antar event.
Warm-up: satu kali load homepage → CF fingerprint terdaftar.

API host: `https://www.sofascore.com` (bukan api.sofascore.com).

Usage:
    import backend.scraper.sofascore_playwright as sf

    sf.init_session()

    data = sf.get_match_data(event_id=15526122)
    # data.keys(): event, lineups, incidents, pregame_form, statistics,
    #              odds_featured, odds_all, h2h, h2h_events, average_positions

    lineup   = sf.get_lineups(event_id)
    odds_all = sf.get_odds_all(event_id)
    h2h      = sf.get_h2h(event_id)
    stats    = sf.get_statistics(event_id)

    sf.close_session()
"""

import asyncio
import json
import logging
import os
import random
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_BASE = "https://www.sofascore.com"
_UA   = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"

_MIN_INTERVAL  = 1.5   # detik antar request (lebih agresif dari WhoScored — CF lebih ringan)
_NAV_WAIT_SEC  = 10    # detik tunggu intercept setelah navigate
_FETCH_TIMEOUT = 15_000  # ms timeout fetch() dalam browser


class SofascorePlaywrightError(Exception):
    """Challenge / timeout / browser error dari Sofascore Playwright transport."""


# ─── Auto-load endpoints (di-capture saat navigasi ke /event/{id}) ────────────
_AUTO_PATHS = {
    "event":              "/api/v1/event/{id}",
    "lineups":            "/api/v1/event/{id}/lineups",
    "incidents":          "/api/v1/event/{id}/incidents",
    "pregame_form":       "/api/v1/event/{id}/pregame-form",
    "average_positions":  "/api/v1/event/{id}/average-positions",
    "odds_featured":      "/api/v1/event/{id}/odds/1/featured",
    "managers":           "/api/v1/event/{id}/managers",
}

# Endpoint yang butuh klik tab (tidak auto-load)
# Catatan:
#   h2h_events → path pakai customId (slug), bukan numeric id.
#                customId di-resolve dari event data setelah intercept.
#   odds_all   → hanya tersedia untuk match PRE-MATCH / LIVE (bukan finished).
#                Path benar, tapi 403 untuk finished match = by design Sofascore.
_FETCH_PATHS = {
    "statistics":   "/api/v1/event/{id}/statistics",
    "odds_all":     "/api/v1/event/{id}/odds/1/all",
    "h2h":          "/api/v1/event/{id}/h2h",
    "h2h_events":   "/api/v1/event/{custom_id}/h2h/events",  # custom_id dari event.customId
}


# ─── Singleton Playwright state ───────────────────────────────────────────────
_pw      = None
_browser = None
_context = None
_page    = None
_loop    = None

_init_lock = threading.Lock()
_nav_lock  = threading.Lock()   # satu navigasi per saat
_last_ts   = 0.0


# ─── Async helpers ────────────────────────────────────────────────────────────

async def _async_init() -> None:
    global _pw, _browser, _context, _page

    import json
    from patchright.async_api import async_playwright

    logger.info("[SF-PW] Launching Patchright Chromium (CF warm-up)...")
    _pw = await async_playwright().start()
    _browser = await _pw.chromium.launch(headless=True)
    _context = await _browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        viewport={"width": 1366, "height": 768},
        locale="en-US",
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
    )

    # Optional: inject cookies exported from a real browser to bypass CF challenge.
    # Set env SOFASCORE_COOKIES to path of a JSON cookies file.
    cookie_path = (os.getenv("SOFASCORE_COOKIES") or "").strip()
    if cookie_path:
        try:
            with open(cookie_path, "r") as f:
                cookies = json.load(f)
            if cookies:
                # Normalize Cookie-Editor / Chrome formats to Playwright format.
                _same_site_map = {"no_restriction": "None", "lax": "Lax", "strict": "Strict"}
                normalized = []
                for c in cookies:
                    if not isinstance(c, dict):
                        continue
                    same_site = c.get("sameSite") or c.get("same_site")
                    same_site = _same_site_map.get(str(same_site).lower(), same_site)
                    if same_site and same_site not in ("None", "Lax", "Strict"):
                        same_site = same_site.capitalize()
                    expires = c.get("expires") or c.get("expirationDate")
                    nc = {
                        "name": c["name"],
                        "value": c["value"],
                        "domain": c["domain"],
                        "path": c.get("path", "/"),
                        "httpOnly": bool(c.get("httpOnly", False)),
                        "secure": bool(c.get("secure", True)),
                    }
                    if expires:
                        nc["expires"] = expires
                    if same_site:
                        nc["sameSite"] = same_site
                    normalized.append(nc)
                await _context.add_cookies(normalized)
                logger.info(f"[SF-PW] Loaded {len(normalized)} cookies from {cookie_path}")
        except Exception as e:
            logger.warning(f"[SF-PW] Failed to load cookies ({e}) — continuing without")

    _page = await _context.new_page()

    logger.info("[SF-PW] Warm-up: https://www.sofascore.com/ ...")
    await _page.goto(_BASE + "/", wait_until="domcontentloaded", timeout=60_000)
    title = await _page.title()
    logger.info(f"[SF-PW] Warm-up OK — title: {title}")
    await asyncio.sleep(2)


async def _async_close() -> None:
    global _pw, _browser, _context, _page
    try:
        if _page:    await _page.close()
        if _context: await _context.close()
        if _browser: await _browser.close()
        if _pw:      await _pw.stop()
    except Exception:
        pass
    _pw = _browser = _context = _page = None


async def _async_navigate_intercept(event_id: int, want: set[str]) -> dict[str, Any]:
    """
    Navigate ke /event/{id}, intercept semua auto-load response.
    want: set key dari _AUTO_PATHS yang diminta.
    """
    captured: dict[str, Any] = {}
    target_paths = {
        k: p.format(id=event_id)
        for k, p in _AUTO_PATHS.items()
        if k in want
    }
    # reverse map: path → key
    path_to_key = {v: k for k, v in target_paths.items()}

    async def on_response(response):
        from urllib.parse import urlparse
        path = urlparse(response.url).path
        key = path_to_key.get(path)
        if not key:
            return
        if response.status != 200:
            logger.debug(f"[SF-PW] {path} → {response.status} (skip)")
            return
        try:
            body = await response.text()
            data = json.loads(body)
            captured[key] = data
            logger.info(f"[SF-PW] Intercept OK: {key} ({len(body)}b)")
        except Exception as e:
            logger.warning(f"[SF-PW] Intercept parse {path}: {e}")

    _page.on("response", on_response)
    try:
        url = f"{_BASE}/event/{event_id}"
        logger.info(f"[SF-PW] Navigate → {url}")
        await _page.goto(url, wait_until="domcontentloaded", timeout=30_000)

        # Tunggu sampai semua yang mau di-capture datang (max _NAV_WAIT_SEC)
        deadline = time.monotonic() + _NAV_WAIT_SEC
        while time.monotonic() < deadline:
            if all(k in captured for k in want if k in _AUTO_PATHS):
                break
            await asyncio.sleep(0.4)
        await asyncio.sleep(1)  # buffer
    finally:
        _page.remove_listener("response", on_response)

    return captured


async def _async_fetch(path: str) -> dict | list | None:
    """fetch() satu endpoint dari dalam browser page (bypass CF fingerprint)."""
    global _last_ts
    now = time.monotonic()
    wait = _MIN_INTERVAL - (now - _last_ts)
    if wait > 0:
        await asyncio.sleep(wait + random.uniform(0.05, 0.25))
    _last_ts = time.monotonic()

    url = _BASE + path
    js = """
    async ([url, timeout]) => {
        const ctrl = new AbortController();
        const tid = setTimeout(() => ctrl.abort(), timeout);
        try {
            const r = await fetch(url, {
                method: 'GET',
                headers: {
                    'Accept': 'application/json, text/plain, */*',
                    'Referer': 'https://www.sofascore.com/',
                },
                credentials: 'include',
                signal: ctrl.signal,
            });
            clearTimeout(tid);
            const text = await r.text();
            return { status: r.status, text };
        } catch(e) {
            clearTimeout(tid);
            return { status: 0, text: String(e) };
        }
    }
    """
    result = await _page.evaluate(js, [url, _FETCH_TIMEOUT])
    status, text = result["status"], result["text"]

    if status == 0:
        logger.warning(f"[SF-PW] fetch network error: {text[:150]}")
        return None
    if status == 404:
        logger.debug(f"[SF-PW] {path} → 404 (tidak tersedia)")
        return None
    if status not in (200, 201):
        logger.warning(f"[SF-PW] {path} → {status}")
        return None
    try:
        return json.loads(text)
    except Exception:
        logger.warning(f"[SF-PW] {path} bukan JSON: {text[:150]}")
        return None


def _extract_custom_id(event_data: dict | None) -> str | None:
    """Ambil customId (slug) dari event data, mis. 'kOsokeb'. Dipakai untuk h2h/events."""
    if not event_data:
        return None
    ev = event_data.get("event") if isinstance(event_data, dict) and "event" in event_data else event_data
    return (ev or {}).get("customId")


async def _async_click_tab_intercept(event_id: int, keys: list[str], custom_id: str | None = None) -> dict[str, Any]:
    """
    Klik tab di halaman event yang sudah di-navigate, intercept AJAX response.
    Sofascore pakai React router + session token → endpoint tertentu hanya
    dipanggil Angular saat user pindah tab; manual fetch() gagal 403.

    Tab selectors & target endpoints (diverifikasi dari network trace):
      H2H tab     → /h2h + /h2h/events
      Stats tab   → /statistics
      Odds tab    → /odds/1/all
    """
    captured: dict[str, Any] = {}
    target_paths: dict[str, str] = {}
    for k in keys:
        if k not in _FETCH_PATHS:
            continue
        tmpl = _FETCH_PATHS[k]
        if "{custom_id}" in tmpl:
            if not custom_id:
                logger.debug(f"[SF-PW] Skip {k}: custom_id belum tersedia")
                continue
            target_paths[k] = tmpl.format(custom_id=custom_id, id=event_id)
        else:
            target_paths[k] = tmpl.format(id=event_id)
    path_to_key  = {v: k for k, v in target_paths.items()}

    if not target_paths:
        return captured

    async def on_response(response):
        from urllib.parse import urlparse
        path = urlparse(response.url).path
        key  = path_to_key.get(path)
        if not key:
            return
        if response.status != 200:
            logger.debug(f"[SF-PW] tab-intercept {path} → {response.status}")
            return
        try:
            body = await response.text()
            data = json.loads(body)
            captured[key] = data
            logger.info(f"[SF-PW] Tab-intercept OK: {key} ({len(body)}b)")
        except Exception as e:
            logger.warning(f"[SF-PW] Tab-intercept parse {path}: {e}")

    _page.on("response", on_response)

    # Map key → tab selector candidates (klik untuk trigger AJAX)
    # h2h_events di-capture bersamaan klik H2H tab (group = h2h)
    # odds_all perlu selector tab odds-comparison yang benar
    _tab_selectors = {
        "h2h":         ["button:has-text('H2H')", "a[href*='h2h']",
                        "a:has-text('H2H')", "a:has-text('Head')",
                        "[data-tabid='h2h']"],
        "h2h_events":  None,   # same click as h2h
        "statistics":  ["a[href*='statistics']", "a[href*='match-statistics']",
                        "button:has-text('Statistics')", "a:has-text('Statistics')",
                        "[data-tabid='statistics']"],
        "odds_all":    ["a[href*='odds-comparison']", "a[href*='odds']",
                        "button:has-text('Odds')", "a:has-text('Odds')",
                        "[data-tabid='odds']"],
    }

    # Tentukan kelompok tab (deduplikasi — h2h_events ikut H2H tab)
    tab_groups: dict[str, list[str]] = {}
    for key in keys:
        group = "h2h" if key == "h2h_events" else key
        tab_groups.setdefault(group, []).append(key)

    try:
        for group, group_keys in tab_groups.items():
            selectors = _tab_selectors.get(group)
            if not selectors:
                continue

            clicked = False
            for sel in selectors:
                try:
                    el = await _page.wait_for_selector(sel, timeout=4_000)
                    if el:
                        await el.click()
                        logger.info(f"[SF-PW] Klik tab '{group}' via: {sel}")
                        clicked = True
                        break
                except Exception:
                    continue

            if not clicked:
                logger.warning(f"[SF-PW] Tab '{group}' tidak ditemukan — skip")
                continue

            # Tunggu response dari endpoint grup ini
            want = set(group_keys)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if all(k in captured for k in want):
                    break
                await asyncio.sleep(0.4)
            await asyncio.sleep(0.5)

    finally:
        _page.remove_listener("response", on_response)

    return captured


async def _async_fetch_endpoints(event_id: int, keys: list[str], custom_id: str | None = None) -> dict[str, Any]:
    """
    Ambil endpoint yang tidak auto-load: klik tab di browser → intercept response.
    Fallback ke fetch() bila tab tidak ditemukan.
    """
    # Coba tab-click dulu (lebih reliable, punya session token)
    results = await _async_click_tab_intercept(event_id, keys, custom_id=custom_id)

    # Fallback fetch() untuk yang masih belum dapat
    missing = [k for k in keys if k not in results]
    for key in missing:
        if key not in _FETCH_PATHS:
            continue
        tmpl = _FETCH_PATHS[key]
        if "{custom_id}" in tmpl:
            if not custom_id:
                continue
            path = tmpl.format(custom_id=custom_id)
        else:
            path = tmpl.format(id=event_id)
        data = await _async_fetch(path)
        if data is not None:
            results[key] = data
            logger.info(f"[SF-PW] Fetch fallback OK: {key}")

    return results


# ─── Dedicated event loop ─────────────────────────────────────────────────────

def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop and _loop.is_running():
        return _loop

    ready = threading.Event()

    def _thread():
        global _loop
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
        ready.set()
        _loop.run_forever()

    t = threading.Thread(target=_thread, daemon=True, name="sf-pw-loop")
    t.start()
    ready.wait(timeout=5)
    return _loop


def _run(coro, timeout: int = 120) -> Any:
    fut = asyncio.run_coroutine_threadsafe(coro, _get_loop())
    return fut.result(timeout=timeout)


# ─── Public API ───────────────────────────────────────────────────────────────

def init_session() -> None:
    """Buka Playwright + warm-up Sofascore. No-op jika sudah init."""
    with _init_lock:
        if _page is not None:
            return
        _run(_async_init(), timeout=90)


def close_session() -> None:
    """Tutup browser. Panggil di akhir proses / batch."""
    with _init_lock:
        if _page is None:
            return
        _run(_async_close(), timeout=30)


def get_match_data(
    event_id: int,
    include: list[str] | None = None,
) -> dict[str, Any]:
    """
    Ambil semua data untuk satu event Sofascore.

    Args:
        event_id: Sofascore event ID (dari MatchLineup.sofascore_event_id)
        include: subset key yang diminta. Default = semua.
                 Keys: event, lineups, incidents, pregame_form, average_positions,
                       odds_featured, statistics, odds_all, h2h, h2h_events

    Return:
        dict key → parsed JSON. Key tidak ada = endpoint gagal / tidak tersedia.
    """
    init_session()

    all_keys = set(include) if include else set(_AUTO_PATHS) | set(_FETCH_PATHS)
    auto_keys = all_keys & set(_AUTO_PATHS)
    fetch_keys = list(all_keys & set(_FETCH_PATHS))

    with _nav_lock:
        # Intercept auto-load endpoints via navigasi
        intercepted = _run(_async_navigate_intercept(event_id, auto_keys))

        # Resolve customId dari event data (dipakai untuk h2h/events)
        custom_id = _extract_custom_id(intercepted.get("event"))
        if custom_id:
            logger.debug(f"[SF-PW] customId: {custom_id}")

        # Tab-click + fetch endpoint yang tidak auto-load
        if fetch_keys:
            fetched = _run(_async_fetch_endpoints(event_id, fetch_keys, custom_id=custom_id))
        else:
            fetched = {}

    result = {**intercepted, **fetched}
    logger.info(f"[SF-PW] event {event_id}: {list(result.keys())}")
    return result


# ─── Convenience single-endpoint getters ─────────────────────────────────────

def get_event(event_id: int) -> dict | None:
    """Event detail (tournament, teams, status, score)."""
    d = get_match_data(event_id, include=["event"])
    raw = d.get("event", {})
    return raw.get("event") or raw or None


def get_lineups(event_id: int) -> dict | None:
    """Lineups: confirmed, home.players, away.players, formation, missingPlayers."""
    d = get_match_data(event_id, include=["lineups"])
    return d.get("lineups")


def get_incidents(event_id: int) -> list | None:
    """Incidents: gol, kartu merah/kuning, substitusi."""
    d = get_match_data(event_id, include=["incidents"])
    raw = d.get("incidents", {})
    return raw.get("incidents") if isinstance(raw, dict) else raw


def get_statistics(event_id: int) -> list | None:
    """Match statistics (possession, shots, corners, dll). Needs fetch."""
    d = get_match_data(event_id, include=["statistics"])
    raw = d.get("statistics", {})
    return raw.get("statistics") if isinstance(raw, dict) else raw


def get_odds_all(event_id: int, provider_id: int = 1) -> dict | None:
    """Full odds dari semua market (1X2, AH, O/U, BTTS). Needs fetch."""
    d = get_match_data(event_id, include=["odds_all"])
    return d.get("odds_all")


def get_odds_featured(event_id: int) -> dict | None:
    """Featured odds (auto-load saat page navigate). Lebih cepat dari odds_all."""
    d = get_match_data(event_id, include=["odds_featured"])
    return d.get("odds_featured")


def get_h2h(event_id: int) -> dict | None:
    """H2H: teamDuel + previousEventHomeTeam/AwayTeam."""
    d = get_match_data(event_id, include=["h2h"])
    return d.get("h2h")


def get_h2h_events(event_id: int) -> list | None:
    """H2H match events list."""
    d = get_match_data(event_id, include=["h2h_events"])
    raw = d.get("h2h_events", {})
    return raw.get("events") if isinstance(raw, dict) else raw


def get_pregame_form(event_id: int) -> dict | None:
    """Pregame form: avgRating, position, form string kedua tim."""
    d = get_match_data(event_id, include=["pregame_form"])
    return d.get("pregame_form")


def fetch_raw(path: str) -> dict | list | None:
    """
    Low-level: fetch arbitrary Sofascore API path dari dalam browser.
    path: relatif ke www.sofascore.com, mis. "/api/v1/event/123/manager"
    """
    init_session()
    with _nav_lock:
        return _run(_async_fetch(path))
