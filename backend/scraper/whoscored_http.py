"""
WhoScored HTTP transport — Playwright intercept + page.evaluate(fetch).

Problem: WhoScored pakai Cloudflare Bot Management. Direct HTTP call ke
`/statisticsfeed/1/getteamstatistics` kena 403 / OddsChecker fingerprint
challenge. Satu-satunya cara yang terbukti kerja: request dikirim dari dalam
browser engine yang sama yang sudah warm-up Cloudflare.

Dua mode akses (pilih per-use-case):

A) **Intercept** (direkomendasikan untuk batch):
   - Navigate ke halaman stats → Angular auto-fire AJAX
   - Tangkap response via `page.on("response")`
   - Tidak perlu tahu endpoint persis; cocok untuk "load semua data sekaligus"

B) **page.evaluate(fetch)** (direkomendasikan untuk on-demand):
   - Warm-up homepage sekali → CF cookie terdaftar
   - `fetch()` via JS dari dalam browser page → melewati Cloudflare
   - ⚠️  OddsChecker fingerprint MUNGKIN block per-endpoint; gunakan mode A
     untuk endpoint yang di-block

Endpoint terkonfirmasi (dari network intercept 2026-06-14):
  GET /statisticsfeed/1/getteamstatistics
      ?category=summaryteam|defensiveteam|offensiveteam|passingteam
      &subcategory=all
      &statsAccumulationType=0
      &field=Overall|Home|Away
      &stageId={stageId}
      &sortBy=Rating
      &isCurrent=true

  Response: {"teamTableStats": [...], "paging": {...}, "statColumns": [...]}
  teamTableStats[i] fields: teamId, teamName, name, rating, apps, goal,
    shotsPerGame, aerialWonPerGame, possession, passSuccess, ...

Usage:
    from backend.scraper.whoscored_http import get_team_stats, WhoScoredChallengeError

    rows = get_team_stats(stage_id=22076)  # returns list of team dicts
"""

import asyncio
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)

_BASE = "https://www.whoscored.com"


def ws_proxy_config() -> dict[str, str] | None:
    """Proxy opsional (env WHOSCORED_PROXY) — escape hatch saat egress IP ke-flag.

    Format: http://[user:pass@]host:port / socks5://host:port. Default off.
    Dipakai oleh transport team stats, match context, dan discovery URL match.
    Kredensial dengan karakter khusus harus di-URL-encode.
    """
    raw = (os.getenv("WHOSCORED_PROXY") or "").strip()
    if not raw:
        return None
    try:
        u = urlsplit(raw)
        host, port = u.hostname, u.port
        if (
            u.scheme not in {"http", "https", "socks5"}
            or not host
            or any(char.isspace() for char in host)
            or port == 0
            or u.path not in {"", "/"}
            or u.query
            or u.fragment
        ):
            raise ValueError
    except ValueError:
        # Jangan sertakan URL mentah: berpotensi mengandung password proxy.
        raise ValueError(
            "WHOSCORED_PROXY must be an http://, https://, or socks5:// proxy URL "
            "with a host and optional valid port (no path, query, or fragment)."
        ) from None

    server_host = f"[{host}]" if ":" in host else host
    server = f"{u.scheme}://{server_host}"
    if port is not None:
        server += f":{port}"
    cfg = {"server": server}
    if u.username is not None:
        cfg["username"] = unquote(u.username)
        cfg["password"] = unquote(u.password or "")
    return cfg


_STATS_PATH = "/statisticsfeed/1/getteamstatistics"
_CATEGORIES = ["summaryteam", "defensiveteam", "offensiveteam", "passingteam"]

_MIN_INTERVAL = 2.5   # detik antar request
_PAGE_WAIT    = 10    # detik tunggu Angular AJAX setelah navigasi

# Tab sequence untuk full scrape: (label, click_text, expected_category, expected_against)
# Setiap tab click mengubah sortBy; scope (Overall/Home/Away) dikendalikan terpisah.
_TAB_SEQ = [
    ("defensive", "Defensive", "summaryteam", False),
    ("offensive", "Offensive", "summaryteam", False),
    ("xg",        "xG",       "xg-teamstats", False),
    ("xga",       "Against",  "xg-teamstats", True),
]

_JS_CLICK = """
(text) => {
    const el = Array.from(document.querySelectorAll('a,button'))
        .find(e => e.textContent.trim() === text);
    if (!el) return null;
    el.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
    return text;
}
"""

_JS_CLICK_OPTION = """
(text) => {
    const el = Array.from(document.querySelectorAll('a.option'))
        .find(e => e.textContent.trim() === text);
    if (!el) return null;
    el.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
    return text;
}
"""


class WhoScoredChallengeError(Exception):
    """WhoScored / Cloudflare block — perlu reinit atau fallback."""


# ─── Singleton Playwright state ───────────────────────────────────────────────
_pw      = None
_browser = None
_context = None
_page    = None
_loop    = None

_init_lock = threading.Lock()
_req_lock  = threading.Lock()
_last_ts   = 0.0


# ─── Async helpers ────────────────────────────────────────────────────────────

async def _async_init() -> None:
    global _pw, _browser, _context, _page

    from playwright.async_api import async_playwright
    from pathlib import Path

    logger.info("[WS-HTTP] Launching Playwright Firefox (CF warm-up)...")
    _pw = await async_playwright().start()
    _browser = await _pw.firefox.launch(headless=True, proxy=ws_proxy_config())
    # Pakai UA bawaan agar selalu sesuai dengan versi Firefox yang terpasang.
    _context = await _browser.new_context(
        viewport={"width": 1366, "height": 768},
        locale="en-US",
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
    )

    # Load saved cookies (session + CF cookies) kalau ada.
    # whoscored_cookies.json disimpan oleh scraper lain (whoscored.py) setelah
    # login manual / sesi berhasil. ct-cookie valid ~30 hari; __cf_bm 30 menit.
    cookie_file = Path(__file__).parents[2] / "whoscored_cookies.json"
    if cookie_file.exists():
        try:
            with cookie_file.open() as f:
                cookie_data = json.load(f)
            raw_cookies = cookie_data.get("cookies", cookie_data if isinstance(cookie_data, list) else [])
            # Playwright context.add_cookies() hanya butuh: name, value, domain, path
            pw_cookies = []
            for c in raw_cookies:
                if not c.get("name") or not c.get("value"):
                    continue
                entry: dict = {
                    "name":   c["name"],
                    "value":  c["value"],
                    "domain": c.get("domain", ".whoscored.com"),
                    "path":   c.get("path", "/"),
                }
                # expires: Playwright terima float UNIX timestamp
                if c.get("expires") and float(c["expires"]) > time.time():
                    entry["expires"] = float(c["expires"])
                if c.get("httpOnly"):
                    entry["httpOnly"] = True
                if c.get("secure"):
                    entry["secure"] = True
                pw_cookies.append(entry)
            if pw_cookies:
                await _context.add_cookies(pw_cookies)
                logger.info(f"[WS-HTTP] Loaded {len(pw_cookies)} cookies dari {cookie_file.name}")
        except Exception as e:
            logger.warning(f"[WS-HTTP] Gagal load cookies: {e}")

    _page = await _context.new_page()

    logger.info("[WS-HTTP] Warm-up: GET https://www.whoscored.com/ ...")
    await _page.goto(_BASE + "/", wait_until="domcontentloaded", timeout=60_000)
    logger.info(f"[WS-HTTP] Warm-up OK — title: {await _page.title()}")
    await asyncio.sleep(2)


async def _async_close() -> None:
    global _pw, _browser, _context, _page
    try:
        if _page:     await _page.close()
        if _context:  await _context.close()
        if _browser:  await _browser.close()
        if _pw:       await _pw.stop()
    except Exception:
        pass
    _pw = _browser = _context = _page = None


async def _async_fetch_js(url: str) -> tuple[int, str]:
    """
    Fetch via Angular's $http service (XHR) — matches exactly what WhoScored's
    AngularJS app sends, including XSRF token and Accept headers.
    Falls back to native XHR if Angular injector is unavailable.
    """
    global _last_ts
    now = time.monotonic()
    wait = _MIN_INTERVAL - (now - _last_ts)
    if wait > 0:
        await asyncio.sleep(wait + random.uniform(0.1, 0.4))
    _last_ts = time.monotonic()

    # Strategy 1: Angular $http via injector — uses same XHR path as the app
    js_angular = """
    ([url]) => new Promise(function(resolve) {
        try {
            var injector = null;
            // Try multiple anchor points for the AngularJS injector
            var candidates = [document.body, document.documentElement,
                              document.querySelector('[ng-app]'),
                              document.querySelector('[data-ng-app]'),
                              document.querySelector('[ng-controller]')];
            for (var i = 0; i < candidates.length; i++) {
                if (candidates[i]) {
                    try {
                        var inj = angular.element(candidates[i]).injector();
                        if (inj) { injector = inj; break; }
                    } catch(e2) {}
                }
            }
            if (!injector) {
                resolve({ status: 0, text: 'NO_ANGULAR_INJECTOR' });
                return;
            }
            var $http = injector.get('$http');
            $http({ method: 'GET', url: url })
                .then(
                    function(r) {
                        var text;
                        if (typeof r.data === 'string') {
                            text = r.data;
                        } else {
                            try { text = JSON.stringify(r.data); } catch(e) { text = String(r.data); }
                        }
                        resolve({ status: r.status, text: text });
                    },
                    function(err) {
                        var body = '';
                        if (err.data) {
                            try { body = typeof err.data === 'string' ? err.data : JSON.stringify(err.data); } catch(e) {}
                        }
                        resolve({ status: err.status || 0, text: body || ('HTTP_ERROR ' + err.status) });
                    }
                );
        } catch(e) {
            resolve({ status: 0, text: 'Angular error: ' + String(e) });
        }
    })
    """

    result = await _page.evaluate(js_angular, [url])
    status, text = result["status"], result["text"]

    # Fallback: native XHR (matches Angular's transport better than fetch)
    if status == 0 and "NO_ANGULAR_INJECTOR" in text:
        logger.debug(f"[WS-HTTP] Angular injector not found, falling back to XHR for {url}")
        js_xhr = """
        ([url]) => new Promise(function(resolve) {
            try {
                var xhr = new XMLHttpRequest();
                xhr.open('GET', url, true);
                xhr.setRequestHeader('Accept', 'application/json, text/plain, */*');
                xhr.withCredentials = true;
                xhr.onreadystatechange = function() {
                    if (xhr.readyState === 4) {
                        resolve({ status: xhr.status, text: xhr.responseText });
                    }
                };
                xhr.onerror = function() { resolve({ status: 0, text: 'XHR_ERROR' }); };
                xhr.send();
            } catch(e) {
                resolve({ status: 0, text: 'XHR_THROW: ' + String(e) });
            }
        })
        """
        result = await _page.evaluate(js_xhr, [url])
        status, text = result["status"], result["text"]

    return status, text


async def _async_dismiss_overlays(page) -> None:
    """Dismiss cookie consent / CF overlay. Best-effort."""
    for sel in ["button:has-text('Accept')", "#onetrust-accept-btn-handler", ".fc-button-label"]:
        try:
            el = await page.wait_for_selector(sel, timeout=2_000)
            if el:
                await el.click()
                return
        except Exception:
            pass
    # Force-remove common overlay class
    try:
        await page.evaluate(
            "() => { document.querySelectorAll('div[class*=\"fDtvqm\"]').forEach(e=>e.remove()); }"
        )
    except Exception:
        pass


async def _async_discover_stats_url(region_id: int, tournament_id: int, season_id: int) -> str | None:
    """
    Navigate ke halaman turnamen dan temukan link TeamStatistics.
    Dipanggil saat URL /TeamStatistics langsung di-redirect (mis. stage ID per-group tidak valid).

    Returns:
        Full URL ke TeamStatistics kalau ketemu, None kalau tidak.
    """
    tour_url = f"{_BASE}/Regions/{region_id}/Tournaments/{tournament_id}/Seasons/{season_id}/"
    logger.info(f"[WS-HTTP] Discovering stats URL via tournament page: {tour_url}")
    try:
        await _page.goto(tour_url, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(3)
        await _async_dismiss_overlays(_page)

        links: list[str] = await _page.evaluate("""
        () => Array.from(document.querySelectorAll('a'))
                  .map(a => a.href)
                  .filter(h => h.toLowerCase().includes('teamstatistics'))
        """)
        if links:
            logger.info(f"[WS-HTTP] Discovered TeamStatistics URLs: {links[:3]}")
            return links[0]

        # Coba klik tab Statistics / Team Stats jika ada
        clicked = await _page.evaluate("""
        () => {
            const keywords = ['statistics', 'team stats', 'team statistics'];
            const el = Array.from(document.querySelectorAll('a,button,li'))
                .find(e => keywords.some(k => e.textContent.trim().toLowerCase().includes(k)));
            if (!el) return null;
            el.click();
            return el.textContent.trim();
        }
        """)
        if clicked:
            logger.info(f"[WS-HTTP] Clicked tab '{clicked}', waiting for Angular route...")
            await asyncio.sleep(3)
            final = _page.url
            if "teamstatistics" in final.lower():
                logger.info(f"[WS-HTTP] Navigated to: {final}")
                return final
    except Exception as e:
        logger.warning(f"[WS-HTTP] Discovery error: {e}")
    return None


async def _async_scrape_tabs(
    stats_url: str,
    scopes: list[str] = ("Overall", "Home", "Away"),
) -> dict[str, dict[str, list]]:
    """
    Navigate ke stats page + klik tabs Overall → capture URL → replay field=Home/Away.

    Strategi:
    1. Navigate sekali → auto-fires Summary/Overall
    2. Klik setiap tab (Defensive/Offensive/xG/xGA) → capture URL + data Overall
    3. Untuk Home/Away: replay setiap URL yang ter-capture dengan `field=Home/Away`
       via page.evaluate(fetch(...)) — headers (model-last-mode, x-requested-with,
       cookies) di-carry otomatis dari sesi browser yang sama; NO special token needed.

    Returns:
        {scope: {tab_label: teams_list}}
        scope ∈ ("Overall","Home","Away")
        tab_label ∈ ("summary","defensive","offensive","xg","xga")
    """
    result: dict[str, dict[str, list]] = {s: {} for s in scopes}
    _overall_urls: dict[str, str] = {}   # lbl → URL yang dipakai Angular (field=Overall)
    _req_headers: dict = {}              # headers dari request xG (dipakai ulang)
    _captured: set = set()              # set of (scope, lbl) yang sudah di-isi

    def _label_from_url(url: str, teams: list) -> str | None:
        qs = url.split("?", 1)[1] if "?" in url else ""
        params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
        cat = params.get("category", "")
        if cat == "xg-teamstats":
            return "xga" if params.get("against", "") in ("true", "1") else "xg"
        sortby = params.get("sortBy", "")
        if sortby == "tacklePerGame":
            return "defensive"
        if sortby == "shotsPerGame" and teams and "shotOnTargetPerGame" in teams[0]:
            return "offensive"
        if cat in ("summaryteam", "") and params.get("field", "Overall") != "":
            return "summary"
        return None

    # ── Step 1: Navigate + intercept Overall requests ─────────────────────────
    logger.info(f"[WS-HTTP] Navigate → {stats_url}")

    async def on_req(req):
        if "statisticsfeed" not in req.url.lower():
            return
        if "field=Overall" in req.url or "field=" not in req.url:
            headers = await req.all_headers()
            _req_headers.update({
                k: v for k, v in headers.items()
                if k.lower() not in (":method", ":path", ":scheme", ":authority", "content-length")
            })

    async def on_resp(r):
        if "/statisticsfeed/" not in r.url.lower():
            return
        try:
            body = await r.text()
            d = json.loads(body)
            teams = d.get("teamTableStats")
            if not isinstance(teams, list) or not teams:
                return
            lbl = _label_from_url(r.url, teams)
            if not lbl:
                return
            qs = r.url.split("?", 1)[1] if "?" in r.url else ""
            params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            fld = params.get("field", "Overall")
            scope = fld if fld in ("Overall", "Home", "Away") else "Overall"
            key = (scope, lbl)
            if key not in _captured:
                result.setdefault(scope, {})[lbl] = teams
                _captured.add(key)
                if scope == "Overall":
                    _overall_urls[lbl] = r.url
                logger.info(f"[WS-HTTP] Captured {lbl}/{scope}: {len(teams)} teams")
        except Exception as e:
            logger.debug(f"[WS-HTTP] on_resp err: {e}")

    _page.on("request", on_req)
    _page.on("response", on_resp)

    try:
        await _page.goto(stats_url, wait_until="domcontentloaded", timeout=30_000)

        # Redirect detection: jika URL berubah dan tidak punya /teamstatistics →
        # stage ID invalid atau page di-redirect ke livescores.
        final_url = _page.url.lower()
        if "teamstatistics" not in final_url:
            raise WhoScoredChallengeError(
                f"[WS-HTTP] Redirect terdeteksi: '{stats_url}' → '{_page.url}'. "
                "Stage ID tidak punya halaman TeamStatistics. "
                "Coba discover_team_stats_stage() untuk cari stage ID yang benar."
            )

        await asyncio.sleep(2)
        await _async_dismiss_overlays(_page)

        # Tunggu Summary/Overall auto-load
        for _ in range(20):
            await asyncio.sleep(0.5)
            if ("Overall", "summary") in _captured:
                break

        if ("Overall", "summary") not in _captured:
            logger.warning("[WS-HTTP] Summary/Overall tidak ter-capture — bail out")
            return result

        # Klik tiap tab untuk ambil data Overall
        for lbl, click_text, _, _ in _TAB_SEQ:
            if ("Overall", lbl) in _captured:
                continue
            ok = await _page.evaluate(_JS_CLICK, click_text)
            if not ok:
                logger.warning(f"[WS-HTTP] Tab '{click_text}' click miss")
                continue
            for _ in range(12):
                await asyncio.sleep(0.5)
                if ("Overall", lbl) in _captured:
                    break
            if ("Overall", lbl) not in _captured:
                logger.warning(f"[WS-HTTP] No capture: {lbl}/Overall")

        # ── Step 2: Replay URLs untuk Home/Away ───────────────────────────────
        non_overall = [s for s in scopes if s != "Overall"]
        if not non_overall or not _overall_urls:
            return result

        logger.info(f"[WS-HTTP] Replay for scopes {non_overall} ({len(_overall_urls)} tab URLs)")

        # JS fetch helper yang re-use headers dari request Angular asli
        _JS_FETCH_URL = """
        async ([url, headers]) => {
            try {
                const r = await fetch(url, {
                    credentials: 'include',
                    headers: headers
                });
                const text = await r.text();
                return {status: r.status, text: text};
            } catch(e) {
                return {status: 0, text: String(e)};
            }
        }
        """

        # Susun semua label (termasuk summary yang mungkin pakai URL berbeda)
        # Summary URL: re-construct dari tab URLs kalau tidak ter-capture saat navigate
        all_lbls_to_replay = list(_overall_urls.keys())
        if "summary" not in _overall_urls:
            # Gunakan URL xg sebagai template untuk reconstruct
            pass

        for scope in non_overall:
            # Snapshot: request Angular yang telat (mis. xg/Overall) bisa menambah
            # entri ke `_overall_urls` saat replay berjalan → iterasi langsung
            # memicu "dictionary changed size during iteration".
            for lbl, url_overall in list(_overall_urls.items()):
                if (scope, lbl) in _captured:
                    continue
                url_scoped = url_overall.replace("field=Overall", f"field={scope}")
                if "field=Overall" not in url_overall:
                    # Inject field param
                    sep = "&" if "?" in url_scoped else "?"
                    url_scoped = url_scoped + f"{sep}field={scope}"
                await asyncio.sleep(random.uniform(0.8, 1.5))
                try:
                    res = await _page.evaluate(_JS_FETCH_URL, [url_scoped, _req_headers])
                    if res["status"] == 200:
                        d = json.loads(res["text"])
                        teams = d.get("teamTableStats", [])
                        if teams:
                            result.setdefault(scope, {})[lbl] = teams
                            _captured.add((scope, lbl))
                            logger.info(f"[WS-HTTP] Replayed {lbl}/{scope}: {len(teams)} teams")
                        else:
                            logger.warning(f"[WS-HTTP] Replay {lbl}/{scope}: empty teamTableStats")
                    else:
                        logger.warning(f"[WS-HTTP] Replay {lbl}/{scope}: HTTP {res['status']}")
                except Exception as e:
                    logger.warning(f"[WS-HTTP] Replay {lbl}/{scope} err: {e}")

    finally:
        _page.remove_listener("request", on_req)
        _page.remove_listener("response", on_resp)

    return result


async def _async_intercept_navigate(stats_url: str, categories: list[str]) -> dict[str, list]:
    """
    Navigate ke stats page, intercept semua AJAX response dari /statisticsfeed/.
    Return dict: category → teamTableStats list.
    """
    captured: dict[str, list] = {}

    async def on_response(response):
        url = response.url
        if "/statisticsfeed/" not in url.lower():
            return
        # Identifikasi category dari URL
        cat = None
        for c in _CATEGORIES:
            if c in url.lower():
                cat = c
                break
        if cat is None:
            cat = url.split("category=")[-1].split("&")[0] if "category=" in url else "unknown"
        try:
            body = await response.text()
            data = json.loads(body)
            teams = data.get("teamTableStats", [])
            if teams:
                captured[cat] = teams
                logger.info(f"[WS-HTTP] Intercept {cat}: {len(teams)} teams")
        except Exception as e:
            logger.warning(f"[WS-HTTP] Intercept parse error {url}: {e}")

    _page.on("response", on_response)
    try:
        logger.info(f"[WS-HTTP] Navigate → {stats_url}")
        await _page.goto(stats_url, wait_until="domcontentloaded", timeout=30_000)
        # Tunggu Angular AJAX selesai (summary dulu, lalu scroll/trigger lainnya)
        deadline = time.monotonic() + _PAGE_WAIT
        while time.monotonic() < deadline and "summaryteam" not in captured:
            await asyncio.sleep(0.5)
        await asyncio.sleep(2)  # beri waktu extra AJAX lain
    finally:
        _page.remove_listener("response", on_response)

    return captured


# ─── Dedicated event loop ─────────────────────────────────────────────────────

def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop and _loop.is_running():
        return _loop
    ready = threading.Event()

    def _run():
        global _loop
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
        ready.set()
        _loop.run_forever()

    t = threading.Thread(target=_run, daemon=True, name="ws-http-loop")
    t.start()
    ready.wait(timeout=5)
    return _loop


def _run_async(coro, timeout: int = 90) -> Any:
    fut = asyncio.run_coroutine_threadsafe(coro, _get_loop())
    return fut.result(timeout=timeout)


# ─── Public API ───────────────────────────────────────────────────────────────

def init_session() -> None:
    """Buka Playwright + warm-up CF. No-op jika sudah init."""
    with _init_lock:
        if _page is not None:
            return
        _run_async(_async_init())


def close_session() -> None:
    """Tutup browser. Panggil di akhir proses."""
    with _init_lock:
        if _page is None:
            return
        _run_async(_async_close())


def get_team_stats(
    stage_id: int,
    region_id: int = 252,
    tournament_id: int = 2,
    season_id: int = 9618,
    categories: list[str] | None = None,
    field: str = "Overall",
) -> dict[str, list]:
    """
    Ambil team statistics dari WhoScored via page navigate + intercept.

    Args:
        stage_id: WhoScored stageId (berubah tiap musim, misal PL 24/25 = 22076)
        region_id, tournament_id, season_id: URL components untuk stats page
        categories: subset dari ["summaryteam","defensiveteam","offensiveteam","passingteam"]
                    Default = semua (cukup intercept summary karena Angular load semua sekaligus)
        field: "Overall" | "Home" | "Away"

    Return:
        dict category → list of team dicts
        Contoh: {"summaryteam": [{"teamId": 167, "teamName": "Manchester City", ...}, ...]}

    Raise:
        WhoScoredChallengeError  jika blocked / timeout
    """
    init_session()

    cats = categories or _CATEGORIES
    stats_url = (
        f"{_BASE}/Regions/{region_id}/Tournaments/{tournament_id}"
        f"/Seasons/{season_id}/Stages/{stage_id}/TeamStatistics"
    )

    with _req_lock:
        result = _run_async(_async_intercept_navigate(stats_url, cats))

    if not result:
        raise WhoScoredChallengeError(
            f"[WS-HTTP] Tidak ada data ter-intercept dari stageId={stage_id}. "
            "Kemungkinan stageId kadaluarsa atau CF block."
        )
    return result


def discover_team_stats_stage(
    region_id: int,
    tournament_id: int,
    season_id: int,
) -> str | None:
    """
    Navigate ke halaman turnamen dan temukan URL TeamStatistics yang valid.
    Gunakan ini kalau stage_id langsung tidak diketahui (mis. WC 2026 grup).

    Returns:
        Full URL ke halaman TeamStatistics, atau None kalau tidak ditemukan.

    Example:
        url = discover_team_stats_stage(region_id=252, tournament_id=68, season_id=10888)
        # → "https://www.whoscored.com/Regions/252/Tournaments/68/Seasons/10888/Stages/23XXX/TeamStatistics"
    """
    init_session()
    with _req_lock:
        return _run_async(
            _async_discover_stats_url(region_id, tournament_id, season_id),
            timeout=60,
        )


def get_team_stats_full(
    stage_id: int,
    region_id: int = 252,
    tournament_id: int = 2,
    season_id: int = 9618,
    scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
    stats_url: str | None = None,
) -> dict[str, dict[str, list]]:
    """
    Full scrape: semua tab + semua scopes dari halaman TeamStatistics.

    Args:
        stage_id, region_id, tournament_id, season_id: WhoScored URL params
        scopes: subset dari ("Overall","Home","Away")

    Returns:
        {scope: {tab_label: teams_list}}
        tab_label ∈ ("summary","defensive","offensive","xg","xga")

    Raises:
        WhoScoredChallengeError  jika halaman blocked
    """
    init_session()
    stats_url = stats_url or (
        f"{_BASE}/Regions/{region_id}/Tournaments/{tournament_id}"
        f"/Seasons/{season_id}/Stages/{stage_id}/TeamStatistics"
    )
    with _req_lock:
        # 3 scopes × 5 tabs × ~3s each + navigations = ~60-90s per scope → 300s safe
        result = _run_async(_async_scrape_tabs(stats_url, list(scopes)), timeout=300)

    if not any(result[s] for s in scopes):
        raise WhoScoredChallengeError(
            f"[WS-HTTP] Full scrape: tidak ada data. stageId={stage_id}"
        )
    return result


# ─── Per-team xG venue splits (dari team page) ───────────────────────────────

def _build_team_slug(team_name: str, team_region: str) -> str:
    """
    Build WhoScored team URL slug.
    Contoh: teamName='Arsenal', teamRegionName='England' → 'england-arsenal'
            teamName='Bayern Munich', teamRegionName='Germany' → 'germany-fc-bayernmunich'
    """
    def _norm(s: str) -> str:
        s = s.lower()
        s = re.sub(r"['\.\&]", "", s)   # hapus apostrof, titik, ampersand
        s = re.sub(r"[^a-z0-9]+", "-", s)
        return s.strip("-")
    return f"{_norm(team_region)}-{_norm(team_name)}"


_XG_SECTION_ID = "top-team-stats-xg"

# JS: klik element DALAM section tertentu berdasarkan text
_JS_CLICK_IN_SECTION = """
([sectionId, text]) => {
    const sec = document.getElementById(sectionId);
    if (!sec) return null;
    const el = Array.from(sec.querySelectorAll('a,button'))
        .find(e => e.textContent.trim() === text);
    if (!el) return null;
    el.click();
    return text;
}
"""

# JS: klik anchor berdasarkan href fragment
_JS_CLICK_ANCHOR = """
(fragment) => {
    const el = document.querySelector('a[href*="' + fragment + '"]');
    if (!el) return null;
    el.click();
    return fragment;
}
"""


async def _async_scrape_team_page_xg(
    team_id: int,
    slug: str,
    tournament_name: str | None,
    scopes: list[str],
) -> dict[str, dict]:
    """
    Navigate ke team page, scrape xG/xGA dari section #top-team-stats-xg.

    Tiap capture = list rows (per-tournament). Filter ke tournament_name jika diberikan.
    Returns:
        {scope: {"xg": row_dict|None, "xga": row_dict|None}}
    """
    result: dict[str, dict] = {s: {"xg": None, "xga": None} for s in scopes}
    _captured: dict[tuple, list] = {}  # (field, against) → list of rows

    team_url = f"{_BASE}/teams/{team_id}/show/{slug}"
    logger.info(f"[WS-HTTP] Team xG [{team_id}] → {team_url}")

    async def on_resp(r):
        if "statisticsfeed" not in r.url.lower():
            return
        try:
            body = await r.text()
            d = json.loads(body)
            teams = d.get("teamTableStats")
            if not isinstance(teams, list):
                return
            qs = r.url.split("?", 1)[1] if "?" in r.url else ""
            params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            cat     = params.get("category", "")
            field   = params.get("field", "Overall")
            against = params.get("against", "") in ("true", "1")
            if cat != "xg-teamstats":
                return
            key = (field, against)
            if key not in _captured:
                _captured[key] = teams
                logger.debug(f"[WS-HTTP] xG capture team={team_id} field={field} against={against} rows={len(teams)}")
        except Exception as e:
            logger.debug(f"[WS-HTTP] xG on_resp err: {e}")

    _page.on("response", on_resp)

    try:
        await _page.goto(team_url, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(2)
        await _async_dismiss_overlays(_page)
        await asyncio.sleep(2)

        # Click xG section tab → fires xG/Overall
        await _page.evaluate(_JS_CLICK_ANCHOR, _XG_SECTION_ID)
        for _ in range(14):
            await asyncio.sleep(0.5)
            if ("Overall", False) in _captured:
                break

        if ("Overall", False) not in _captured:
            logger.warning(f"[WS-HTTP] Team {team_id}: xG/Overall tidak ter-capture")
            return result

        # Scope clicks dari dalam section
        for scope in scopes:
            if scope == "Overall":
                # Sudah ter-capture saat klik tab
                pass
            else:
                ok = await _page.evaluate(_JS_CLICK_IN_SECTION, [_XG_SECTION_ID, scope])
                if not ok:
                    logger.warning(f"[WS-HTTP] Team {team_id}: '{scope}' click miss di xG section")
                    continue
                for _ in range(10):
                    await asyncio.sleep(0.5)
                    if (scope, False) in _captured:
                        break

            # Click Against dalam section
            await _page.evaluate(_JS_CLICK_IN_SECTION, [_XG_SECTION_ID, "Against"])
            for _ in range(10):
                await asyncio.sleep(0.5)
                if (scope, True) in _captured:
                    break

            # Assign result
            xg_rows  = _captured.get((scope, False), [])
            xga_rows = _captured.get((scope, True),  [])
            result[scope]["xg"]  = _filter_tournament_row(xg_rows,  tournament_name)
            result[scope]["xga"] = _filter_tournament_row(xga_rows, tournament_name)

            # Reset: klik "For" dulu (switch back) lalu klik Overall (agar scope berikutnya bisa)
            await _page.evaluate(_JS_CLICK_IN_SECTION, [_XG_SECTION_ID, "For"])
            await asyncio.sleep(0.5)
            if scope != scopes[-1]:
                await _page.evaluate(_JS_CLICK_IN_SECTION, [_XG_SECTION_ID, "Overall"])
                await asyncio.sleep(1)

        # Handle Overall if not yet assigned
        if "Overall" in scopes and result["Overall"]["xg"] is None:
            xg_rows  = _captured.get(("Overall", False), [])
            xga_rows = _captured.get(("Overall", True),  [])
            result["Overall"]["xg"]  = _filter_tournament_row(xg_rows,  tournament_name)
            result["Overall"]["xga"] = _filter_tournament_row(xga_rows, tournament_name)

    finally:
        _page.remove_listener("response", on_resp)

    return result


def _filter_tournament_row(rows: list[dict], tournament_name: str | None) -> dict | None:
    """
    Ambil satu row dari list. Filter by tournamentName jika diberikan.
    Fallback: baris dengan apps terbanyak (kompetisi utama).
    """
    if not rows:
        return None
    if tournament_name:
        exact = next((r for r in rows if r.get("tournamentName", "").lower() == tournament_name.lower()), None)
        if exact:
            return exact
        # Fuzzy: substring match
        name_l = tournament_name.lower()
        fuzzy = next((r for r in rows if name_l in r.get("tournamentName", "").lower()
                      or r.get("tournamentName", "").lower() in name_l), None)
        if fuzzy:
            return fuzzy
    # Default: row dengan apps terbanyak
    return max(rows, key=lambda r: r.get("apps", 0))


def get_team_xg_splits(
    team_id: int,
    slug: str,
    tournament_name: str | None = None,
    scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
) -> dict[str, dict]:
    """
    Ambil xG/xGA venue split dari WhoScored team page.

    Args:
        team_id:         WhoScored teamId
        slug:            URL slug (mis. 'england-arsenal'); lihat _build_team_slug()
        tournament_name: Filter baris ke kompetisi ini (mis. 'Premier League')
        scopes:          Subset dari ("Overall","Home","Away")

    Returns:
        {scope: {"xg": row_or_None, "xga": row_or_None}}
        row berisi field: apps, xG (total), goalExcOwn, totalShots, xGDiff, xGPerShot
    """
    init_session()
    with _req_lock:
        return _run_async(
            _async_scrape_team_page_xg(team_id, slug, tournament_name, list(scopes)),
            timeout=120,
        )


def ws_fetch(path: str, params: dict | None = None) -> dict | None:
    """
    Low-level: fetch() satu endpoint via page.evaluate dalam browser.
    Gunakan untuk endpoint yang Angular tidak auto-trigger.

    Note: /statisticsfeed/ butuh OddsChecker fingerprint → gunakan get_team_stats()
    yang pakai intercept (lebih reliable). ws_fetch() lebih cocok untuk endpoint lain.
    """
    init_session()
    from urllib.parse import urlencode
    url = _BASE + path
    if params:
        qs = urlencode({k: v for k, v in params.items() if v != ""})
        if qs:
            url += "?" + qs

    with _req_lock:
        status, text = _run_async(_async_fetch_js(url))

    if status == 0:
        logger.warning(f"[WS-HTTP] ws_fetch network error: {text[:200]}")
        return None
    if status in (403, 503):
        raise WhoScoredChallengeError(f"[WS-HTTP] {status} pada {path}")
    if status != 200:
        logger.warning(f"[WS-HTTP] {path} → {status}")
        return None
    try:
        return json.loads(text)
    except Exception:
        logger.warning(f"[WS-HTTP] {path} bukan JSON: {text[:200]}")
        return None
# ─── Detailed tab scraper ─────────────────────────────────────────────────────

_RATE_MODE_MAP = {
    "0": "per_game",
    "1": "per90",
    "4": "every_x_minute",
    "2": "total",
}

_JS_CLICK_FIELD = """
(scope) => {
    const els = Array.from(document.querySelectorAll('a.option.field-option.clickable'));
    const el = els.find(e => e.textContent.trim() === scope);
    if (!el) return null;
    el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
    return scope;
}
"""

_JS_DISPATCH_CHANGE = """
(id) => {
    const s = document.getElementById(id);
    if (s) s.dispatchEvent(new Event('change', {bubbles: true}));
}
"""

_JS_READ_SUBCATEGORY = """
() => {
    const sel = document.getElementById('subcategory');
    if (!sel || sel.disabled || sel.options.length === 0) return {enabled: false, options: []};
    return {
        enabled: true,
        options: Array.from(sel.options).map(o => ({value: o.value, text: o.text.trim()}))
    };
}
"""

_JS_READ_CATEGORIES = """
() => {
    const sel = document.getElementById('category');
    if (!sel) return [];
    const result = [];
    for (const og of sel.querySelectorAll('optgroup')) {
        const group = og.getAttribute('label') || '';
        for (const opt of og.querySelectorAll('option')) {
            result.push({value: opt.value, text: opt.text.trim(), group: group});
        }
    }
    for (const opt of sel.querySelectorAll('option')) {
        if (!opt.closest('optgroup')) {
            result.push({value: opt.value, text: opt.text.trim(), group: ''});
        }
    }
    return result;
}
"""

_JS_CLICK_DETAILED_TAB = """
() => {
    const el = Array.from(document.querySelectorAll('a,li,button'))
        .find(e => e.textContent.trim() === 'Detailed');
    if (!el) return null;
    el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
    return 'Detailed';
}
"""


async def _async_discover_detailed_categories(page) -> list[dict]:
    """Read #category select options. Returns [{value, text, group}]."""
    cats = await page.evaluate(_JS_READ_CATEGORIES)
    if not cats:
        logger.warning("[WS-HTTP] #category select not found or empty")
    return cats


async def _async_discover_subcategories(page, category_value: str) -> list[dict]:
    """
    After setting #category to category_value, read #subcategory options.
    Uses select_option ONLY (no dispatchEvent — dispatchEvent interferes with Angular).
    If select is disabled or has no options: return [{"value": "default", "text": "Default"}].
    """
    await page.select_option("#category", value=category_value)
    await asyncio.sleep(0.8)  # Let Angular update #subcategory after the change

    result = await page.evaluate(_JS_READ_SUBCATEGORY)
    if not result.get("enabled") or not result.get("options"):
        return [{"value": "default", "text": "Default", "enabled": False}]
    return [{"value": o["value"], "text": o["text"], "enabled": True} for o in result["options"]]


async def _async_scrape_detailed_tab(
    stats_url: str,
    scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
    skip_keys: set[str] | None = None,
    on_result: Callable[[dict], None] | None = None,
) -> dict:
    """
    Full scrape of Detailed tab on WhoScored TeamStatistics page.

    Strategy:
    1. Navigate to stats_url, check redirect
    2. Click 'Detailed' tab
    3. Discover categories from #category select (dynamic discovery)
    4. For each scope x category x subcategory x rate_mode:
       a. Set scope by clicking .option.field-option element
       b. Set #category via select_option + dispatchEvent('change')
       c. Discover subcategories for this category
       d. Set #subcategory if enabled
       e. Set #statsAccumulationType
       f. Capture AJAX response (timeout 4s per combination)
       g. Record as OK/EMPTY/FAILED with status
       h. If key is in skip_keys, skip AJAX call entirely
       i. Call on_result(record) immediately after each combination
    5. Return structured result

    Args:
        stats_url:   Full TeamStatistics URL to navigate to.
        scopes:      Venue scopes to iterate over.
        skip_keys:   Set of "{scope}_{category}_{subfilter}_{rate_mode}" keys to skip.
                     If None, no combinations are skipped.
        on_result:   Callable invoked immediately after each combination with the
                     record dict (same format as items in "records"). Use for
                     per-combination incremental cache writes.

    Returns:
        {
            "categories": [{value, text, group}],
            "records": [
                {
                    "scope": str,
                    "category_group": str,
                    "category": str,
                    "subfilter": str,
                    "rate_mode": str,
                    "acc_type": str,
                    "teams": list,
                    "parse_status": "OK"|"EMPTY"|"FAILED"|"SKIPPED",
                    "error_message": null | str,
                    "request_url": str,
                }
            ]
        }

    Raises WhoScoredChallengeError if redirect or Detailed tab not found.
    """
    records: list[dict] = []
    _categories: list[dict] = []

    logger.info(f"[WS-HTTP] Detailed scrape → {stats_url}")

    # ── Step 1: Navigate ──────────────────────────────────────────────────────
    await _page.goto(stats_url, wait_until="domcontentloaded", timeout=30_000)
    final_url = _page.url.lower()
    if "teamstatistics" not in final_url:
        raise WhoScoredChallengeError(
            f"[WS-HTTP] Redirect detected: '{stats_url}' → '{_page.url}'. "
            "stageId may be invalid or Cloudflare block."
        )

    await asyncio.sleep(2)
    await _async_dismiss_overlays(_page)
    # Wait for OddsChecker fingerprint (verify-client.js) to complete and set ocfp cookie.
    # Without this, Angular's auto-fire AJAX works but manual select_option triggers may
    # get partial fingerprint coverage. Empirically 6–8s is sufficient after page load.
    logger.info("[WS-HTTP] Waiting 7s for OddsChecker fingerprint...")
    await asyncio.sleep(7)

    # ── Step 2: Click Detailed tab (Playwright native click — AngularJS needs real events) ──
    _detailed_clicked = False
    try:
        loc = _page.locator('li:has-text("Detailed")').first
        await loc.click(timeout=6_000)
        _detailed_clicked = True
    except Exception as e:
        logger.debug(f"[WS-HTTP] Playwright click on 'Detailed' li failed: {e}")

    if not _detailed_clicked:
        # fallback: JS click (may not work for AngularJS but try anyway)
        ok = await _page.evaluate(_JS_CLICK_DETAILED_TAB)
        if not ok:
            raise WhoScoredChallengeError(
                "[WS-HTTP] 'Detailed' tab not found — page may not have loaded fully."
            )

    logger.info("[WS-HTTP] Clicked 'Detailed' tab, waiting for Angular to render...")

    # ── Step 3: Discover categories (poll up to 15s for #category to appear) ──
    _categories = []
    for _attempt in range(15):
        await asyncio.sleep(1)
        _categories = await _async_discover_detailed_categories(_page)
        if _categories:
            break
        logger.debug(f"[WS-HTTP] #category not ready yet ({_attempt+1}/15)...")

    if not _categories:
        raise WhoScoredChallengeError(
            "[WS-HTTP] No categories found in Detailed tab #category select after 15s"
        )

    logger.info(
        f"[WS-HTTP] Discovered {len(_categories)} categories: "
        f"{[c['value'] for c in _categories]}"
    )

    # ── Step 4a: Discover subcategories for all categories (DOM, one-time pass) ──
    logger.info("[WS-HTTP] Discovering subcategories for all categories (DOM)...")
    _subcat_map: dict[str, list[dict]] = {}
    for cat_info in _categories:
        cat_val  = cat_info["value"]
        subcats  = await _async_discover_subcategories(_page, cat_val)
        _subcat_map[cat_val] = subcats
        logger.debug(f"[WS-HTTP] {cat_val}: subcats={[s['value'] for s in subcats]}")

    # ── Metric classification + derivation helpers ────────────────────────────
    #
    # KEY FINDING: WhoScored Detailed tab statsAccumulationType is CLIENT-SIDE only.
    # Server always returns per_game (acc=0) raw float values — never rounded UI text.
    # We derive the other 3 rate modes from raw values:
    #   per90           = per_game  (team_90min_assumption: minsPlayed/apps = 90 exactly)
    #   total           = per_game × team.apps    [count fields only; per-team apps used]
    #   every_x_minute  = 90 ÷ per_game           [count fields with per_game > 0 only]
    # Non-count fields (percentage/ratio/rating/derived_share) are set to None in
    # total/every_x_minute records and tracked in ratio_total_skipped_count.

    _METADATA_KEYS = frozenset({
        "name", "teamId", "teamName", "teamRegionName", "seasonId", "seasonName",
        "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
        "tournamentRegionName", "regionCode", "tournamentName",
        "rating", "ranking", "apps", "minsPlayed",
    })

    # Fields that are inherently ratings (no derivation meaningful)
    _RATING_FIELDS = frozenset({"rating", "ranking"})

    # Suffixes that indicate a percentage or ratio field.
    # IMPORTANT: use only PascalCase / all-caps variants — do NOT include lowercase "rate"
    # or "ratio" as bare suffixes, because WhoScored uses "Accurate"/"Inaccurate" (ending
    # in "rate") for count fields like passLongBallAccurate.  Lowercase suffix matching
    # would cause false-positive "percentage" classification for those count fields.
    _PCT_SUFFIXES = (
        "Pct", "pct",
        "Percent", "percent", "Percentage", "percentage",
        "Rate",                  # capital-R only — avoids matching "...Accurate"
        "Ratio",                 # capital-R only
    )

    # Mutable audit accumulator — updated by every _derive_records call
    _audit: dict = {
        "native_server_records":               0,  # per_game records (raw server data)
        "derived_records":                     0,  # per90 + total + every_x_minute records
        "skipped_derivations":                 0,  # combos where derivation was impossible
        "zero_rate_every_x_minute_null_count": 0,  # count fields set to None (per_game = 0)
        "ratio_total_skipped_count":           0,  # non-count fields skipped in total + exm
        "non_count_fields_found":              [],  # list of (scope,cat,sub,field,type)
    }

    def _classify_field(name: str, sample_val) -> str:
        """
        Return metric_type for a stat field:
          count          – absolute event counts (safe to scale × apps or ÷ per_game)
          percentage     – already a percentage (0–100); do NOT scale
          ratio          – decimal fraction (0–1); do NOT scale
          rating         – rating/ranking; do NOT scale
          derived_share  – explicitly tagged shares (added post-processing)

        Rule: suffix-based using _PCT_SUFFIXES (PascalCase only).
        "Rate" / "Ratio" suffixes do NOT match lowercase-ending count fields
        like passLongBallAccurate / passLongBallInaccurate.
        Value-range (0–1) used to distinguish ratio from percentage within matched suffixes.
        """
        if name in _RATING_FIELDS:
            return "rating"
        for suf in _PCT_SUFFIXES:
            if name.endswith(suf):
                if isinstance(sample_val, (int, float)) and 0.0 <= float(sample_val) <= 1.0:
                    return "ratio"
                return "percentage"
        return "count"

    def _derive_records(
        scope: str,
        cat_info: dict,
        subcat: dict,
        parse_status: str,
        error_message: str | None,
        req_url: str,
        teams_pg: list,
        raw_server_json: dict | None,
    ) -> list[dict]:
        """
        From ONE raw per_game AJAX response, emit 4 rate_mode records.

        Derivation rules (applied per field, based on metric_type):
          per_game       → native server floats; is_derived=False
          per90          → same floats as per_game; method=per90_from_per_game_team_90min_assumption
                           (WhoScored team stats: minsPlayed / apps = 90.0 exactly)
          total          → count fields: raw × team.apps (per-team apps from server row);
                           fallback to global apps_val if team.apps missing;
                           non-count fields → None
          every_x_minute → count fields: 90 ÷ raw (None if raw = 0); non-count → None

        Audit counters in _audit are updated in-place (mutable dict closure).
        raw_server_json is attached only to the per_game record (derived records omit it).
        """
        cat_value  = cat_info["value"]
        cat_group  = cat_info.get("group", "")
        subcat_val = subcat["value"]

        _base = dict(
            scope=scope,
            category_group=cat_group,
            category=cat_value,
            subfilter=subcat_val,
            server_rate_mode="per_game",
            parse_status=parse_status,
            error_message=error_message,
            request_url=req_url,
        )

        if parse_status != "OK" or not teams_pg:
            _audit["native_server_records"] += 1
            _audit["skipped_derivations"]   += 3
            records_out = []
            for rm in ("per_game", "per90", "every_x_minute", "total"):
                is_drv = rm != "per_game"
                records_out.append({
                    **_base,
                    "rate_mode":         rm,
                    "is_derived":        is_drv,
                    "derived_from":      "per_game" if is_drv else None,
                    "derivation_method": {
                        "per_game":       "native",
                        "per90":          "per90_from_per_game_team_90min_assumption",
                        "total":          "count×team_apps",
                        "every_x_minute": "90÷count_per_field",
                    }[rm],
                    "derivation_status": "failed",
                    "apps":              None,
                    "field_types":       {},
                    "teams":             [],
                    "raw_server_json":   raw_server_json if not is_drv else None,
                })
            return records_out

        # ── Classify all stat fields from first team row ──────────────────────
        sample = teams_pg[0]
        field_types: dict[str, str] = {}
        for k, v in sample.items():
            if k not in _METADATA_KEYS:
                field_types[k] = _classify_field(k, v)

        non_count_fields = [f for f, t in field_types.items() if t != "count"]

        # Track non-count fields for audit transparency
        for f in non_count_fields:
            _audit["non_count_fields_found"].append(
                (scope, cat_value, subcat_val, f, field_types[f])
            )

        # ── Global fallback apps (first team with valid apps in this combo) ───
        # Used only when a specific team row lacks an apps value.
        apps_fallback: float | None = None
        for t in teams_pg:
            v = t.get("apps")
            if isinstance(v, (int, float)) and v > 0:
                apps_fallback = float(v)
                break

        # ── Build total team list (count fields × team.apps) ─────────────────
        # Use each team's own apps from the server response (teams in a partial season
        # or late entrants may have played fewer matches than others).
        # valid_apps_per_metric is currently uniform (one apps value per team row),
        # but the per-team lookup makes this correct for heterogeneous apps situations.
        teams_total: list[dict] = []
        for t in teams_pg:
            team_apps = t.get("apps")
            if not (isinstance(team_apps, (int, float)) and team_apps > 0):
                team_apps = apps_fallback
            row: dict = {}
            for k, v in t.items():
                if k in _METADATA_KEYS:
                    row[k] = v
                elif field_types.get(k) == "count":
                    row[k] = (float(v) * float(team_apps)) if (isinstance(v, (int, float)) and team_apps) else None
                else:
                    row[k] = None   # non-count: total has no meaning
            teams_total.append(row)

        # Increment once per combo (unique non-count fields, not per-team)
        _audit["ratio_total_skipped_count"] += len(non_count_fields)

        # ── Build every_x_minute team list (90 ÷ count per_game) ─────────────
        zero_null_count = 0
        teams_exm: list[dict] = []
        for t in teams_pg:
            row = {}
            for k, v in t.items():
                if k in _METADATA_KEYS:
                    row[k] = v
                elif field_types.get(k) == "count":
                    if isinstance(v, (int, float)) and v > 0:
                        row[k] = 90.0 / float(v)
                    else:
                        row[k] = None   # per_game = 0 → interval undefined
                        if isinstance(v, (int, float)) and v == 0:
                            zero_null_count += 1
                else:
                    row[k] = None   # non-count: every_x_minute has no meaning
            teams_exm.append(row)

        _audit["zero_rate_every_x_minute_null_count"] += zero_null_count
        _audit["ratio_total_skipped_count"]           += len(non_count_fields)  # also for exm

        # ── Derivation status per rate_mode ──────────────────────────────────────
        def _status(rm: str) -> str:
            if rm in ("per_game", "per90"):
                return "ok"
            if rm == "total":
                if not apps_fallback:
                    return "failed"
                if non_count_fields:
                    return "partial"
                return "ok"
            if rm == "every_x_minute":
                if non_count_fields or zero_null_count:
                    return "partial"
                return "ok"
            return "ok"

        _deriv_method = {
            "per_game":       "native",
            # per90: WhoScored team rows satisfy minsPlayed/apps = 90.0 exactly,
            # so per_90min = per_game with no scaling required.
            "per90":          "per90_from_per_game_team_90min_assumption",
            "total":          "count×team_apps",        # per-team apps from server row
            "every_x_minute": "90÷count_per_field",     # None where count = 0
        }
        _teams_map = {
            "per_game":       teams_pg,
            "per90":          teams_pg,   # same raw server floats; no scaling
            "total":          teams_total,
            "every_x_minute": teams_exm,
        }

        _audit["native_server_records"] += 1
        _audit["derived_records"]       += 3

        records_out = []
        for rm in ("per_game", "per90", "every_x_minute", "total"):
            is_drv = rm != "per_game"
            records_out.append({
                **_base,
                "rate_mode":         rm,
                "is_derived":        is_drv,
                "derived_from":      "per_game" if is_drv else None,
                "derivation_method": _deriv_method[rm],
                "derivation_status": _status(rm),
                "apps":              apps_fallback,   # global fallback; per-team used in teams_total
                "field_types":       field_types,
                "teams":             _teams_map[rm],
                "raw_server_json":   raw_server_json if not is_drv else None,
            })
        return records_out

    def _emit_skip(
        scope: str,
        cat_info: dict,
        subcat: dict,
        recs: list,
        cb,
    ) -> None:
        """Append 4 SKIPPED records (all rate modes) for a cached combination."""
        cat_value  = cat_info["value"]
        cat_group  = cat_info.get("group", "")
        subcat_val = subcat["value"]
        _base_skip = dict(
            scope=scope, category_group=cat_group, category=cat_value,
            subfilter=subcat_val, server_rate_mode="per_game",
            apps=None, field_types={}, teams=[],
            parse_status="SKIPPED", error_message=None, request_url="",
            raw_server_json=None,
        )
        for rm in ("per_game", "per90", "every_x_minute", "total"):
            is_drv = rm != "per_game"
            rec = {
                **_base_skip,
                "rate_mode":         rm,
                "is_derived":        is_drv,
                "derived_from":      "per_game" if is_drv else None,
                "derivation_method": {
                    "per_game": "native", "per90": "identity",
                    "total": "count×apps", "every_x_minute": "90÷count_per_field",
                }[rm],
                "derivation_status": "skipped",
            }
            recs.append(rec)
            if cb is not None:
                try:
                    cb(rec)
                except Exception as _e:
                    logger.debug(f"[WS-HTTP] on_result (skip) error: {_e}")

    def _handle_result(
        result: tuple[str, bytes] | None,
        scope: str,
        cat_info: dict,
        subcat: dict,
        recs: list,
        cb,
    ) -> None:
        """
        Parse a captured (url, raw_bytes) AJAX result and emit 4 rate-mode records.
        Passes raw decoded JSON to _derive_records for audit attachment.
        """
        raw_server_json: dict | None = None
        if result is not None:
            req_url, resp_body = result
            body_text = resp_body.decode("utf-8", errors="replace")
            try:
                raw_server_json = json.loads(body_text)
                teams_raw = raw_server_json.get("teamTableStats")
                if isinstance(teams_raw, list) and teams_raw:
                    parse_status  = "OK"
                    error_message = None
                    teams_data    = teams_raw
                else:
                    parse_status  = "EMPTY"
                    error_message = "teamTableStats empty or absent"
                    teams_data    = []
            except Exception as e:
                parse_status  = "FAILED"
                error_message = f"JSON parse error: {e} | body[:80]={body_text[:80]}"
                teams_data    = []
        else:
            req_url       = ""
            parse_status  = "FAILED"
            error_message = "Timeout: no AJAX response within 6s"
            teams_data    = []

        cat_val = cat_info["value"]
        sub_val = subcat["value"]
        new_recs = _derive_records(
            scope, cat_info, subcat,
            parse_status, error_message, req_url,
            teams_data, raw_server_json,
        )
        for rec in new_recs:
            recs.append(rec)
            if cb is not None:
                try:
                    cb(rec)
                except Exception as _cb_exc:
                    logger.debug(f"[WS-HTTP] on_result error: {_cb_exc}")
        if parse_status == "OK":
            logger.info(
                f"[WS-HTTP] OK {scope}/{cat_val}/{sub_val}: {len(teams_data)} teams"
            )
        else:
            logger.warning(
                f"[WS-HTTP] {parse_status} {scope}/{cat_val}/{sub_val} — {error_message}"
            )

    logger.info(
        f"[WS-HTTP] Starting AJAX interception. "
        f"scopes={scopes}, categories={len(_categories)}"
    )

    # ── Step 4b: AJAX interception via category/subcategory select_option ────────
    # KEY FINDING (confirmed by diagnostic): WhoScored Detailed tab is NOT AngularJS.
    # The statsAccumulationType (rate_mode) dropdown changes are PURE CLIENT-SIDE —
    # no new AJAX fires when rate_mode changes.  Category and subcategory changes DO
    # fire AJAX (with acc=0 always).  We capture ONE AJAX per cat×sub, then derive
    # the other 3 rate modes programmatically (total/per90/every_x_minute).

    _ajax_queue: "asyncio.Queue[tuple[str, int, bytes]]" = asyncio.Queue()

    async def _capture_stats_response(response):
        if "getteamstatistics" in response.url:
            try:
                body = await response.body()
                await _ajax_queue.put((response.url, response.status, body))
            except Exception:
                pass

    _page.on("response", _capture_stats_response)

    async def _drain_queue():
        """Discard all pending AJAX responses (stale from previous dropdown change)."""
        while not _ajax_queue.empty():
            try:
                _ajax_queue.get_nowait()
            except Exception:
                break

    async def _wait_for_ajax(
        expected_cat: str,
        expected_acc: str,
        expected_sub: str | None = None,
        timeout: float = 6.0,
    ) -> tuple[str, bytes] | None:
        """
        Wait for an AJAX response matching expected combination.
        Returns (url, body_bytes) or None on timeout.
        Verifies category + statsAccumulationType in URL; also subcategory if expected_sub given.
        Discards stale responses from previous changes and keeps looping until deadline.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                resp_url, resp_status, resp_body = await asyncio.wait_for(
                    _ajax_queue.get(), timeout=min(remaining, 1.5)
                )
                ok = (
                    f"category={expected_cat}" in resp_url
                    and f"statsAccumulationType={expected_acc}" in resp_url
                )
                if ok and expected_sub is not None:
                    ok = f"subcategory={expected_sub}" in resp_url
                if ok:
                    return resp_url, resp_body
                logger.debug(
                    f"[WS-HTTP] Discarded stale response "
                    f"(expected cat={expected_cat} sub={expected_sub} acc={expected_acc}): {resp_url[:100]}"
                )
            except asyncio.TimeoutError:
                pass  # mini-timeout expired; check outer deadline and keep looping
        return None

    async def _timed_drain(label: str = "", wait_s: float = 3.0):
        """
        Wait up to wait_s for the FIRST AJAX response (auto-fire after dropdown change)
        then drain any remaining.  More reliable than sleep+sync-drain because it
        waits for response.body() to resolve before discarding.
        """
        try:
            url, _, _ = await asyncio.wait_for(_ajax_queue.get(), timeout=wait_s)
            logger.debug(f"[WS-HTTP] timed_drain consumed auto-fire{' ('+label+')' if label else ''}: {url[:80]}")
        except asyncio.TimeoutError:
            logger.debug(f"[WS-HTTP] timed_drain: no auto-fire within {wait_s}s{' ('+label+')' if label else ''}")
        await _drain_queue()  # clear any additional responses that piled up

    # ── Step 5: Iterate scope × category × subcategory (ONE AJAX each) ───────────
    # Drain Detailed tab auto-fire (shots/zones from the tab click itself)
    await _timed_drain("Detailed tab auto-fire", wait_s=3.0)

    _current_cat: str | None = None
    _current_sub: str | None = None

    for scope in scopes:
        logger.info(f"[WS-HTTP] Setting scope: {scope}")

        # Click scope field button (Overall/Home/Away)
        scope_clicked = await _page.evaluate("""
        (scope) => {
            const selectors = [
                'a.option', '.field-option', 'button.option',
                'li.option', 'a[data-field]', '.stat-field-option'
            ];
            for (const sel of selectors) {
                const el = Array.from(document.querySelectorAll(sel))
                    .find(e => e.textContent.trim() === scope);
                if (el) { el.click(); return sel + ':' + scope; }
            }
            return null;
        }
        """, scope)
        if scope_clicked:
            logger.debug(f"[WS-HTTP] Clicked scope button: {scope_clicked}")
            await _timed_drain(f"scope={scope}")
        else:
            if scope != "Overall":
                logger.warning(f"[WS-HTTP] Could not find scope button for '{scope}'")
            await _drain_queue()

        # Reset _current_cat: after scope change Angular may have reset category to default.
        # Setting to None forces an explicit select_option on the first category in this scope.
        _current_cat = None
        _current_sub = None

        for cat_info in _categories:
            cat_value = cat_info["value"]
            cat_group = cat_info.get("group", "")
            subcats   = _subcat_map.get(cat_value, [{"value": "default", "enabled": False}])

            logger.info(f"[WS-HTTP] Category: {cat_value} ({cat_group}), "
                        f"{len(subcats)} subcat(s)")

            # ── First subcat: captured via category-change auto-fire ──────────
            first_sub  = subcats[0]
            first_val  = first_sub["value"]
            combo_key0 = f"{scope}_{cat_value}_{first_val}_per_game"

            if skip_keys and combo_key0 in skip_keys:
                # Skip this subcat but still trigger the category change so Angular
                # is in the right state for subsequent subcat changes.
                if _current_cat != cat_value:
                    await _page.select_option("#category", value=cat_value)
                    await _timed_drain(f"skip-cat={cat_value}")
                    _current_cat = cat_value
                    _current_sub = first_val  # Angular resets to first/default sub on cat change
                _emit_skip(scope, cat_info, first_sub, records, on_result)
            else:
                if _current_cat != cat_value:
                    await _page.select_option("#category", value=cat_value)
                    _current_cat = cat_value
                    _current_sub = first_val  # Angular resets subcat to its first/default

                    # Capture the auto-fire AJAX for cat/first_sub/per_game.
                    # For disabled subcategory (e.g. tackles): actual sub in URL = Angular's
                    # internal default (e.g. "success") — skip sub verification.
                    # For enabled subcategory (e.g. shots/zones): verify expected_sub.
                    exp_sub = first_val if first_sub.get("enabled") else None
                    result  = await _wait_for_ajax(cat_value, "0", expected_sub=exp_sub, timeout=6.0)
                    _handle_result(result, scope, cat_info, first_sub, records, on_result)
                else:
                    # Same category as before (shouldn't happen in normal loop, but handle)
                    # No AJAX would fire — mark as FAILED
                    _handle_result(None, scope, cat_info, first_sub, records, on_result)

            # ── Subsequent subcategories (index 1+, dropdown enabled) ─────────
            for subcat in subcats[1:]:
                if not subcat.get("enabled", False):
                    continue
                subcat_val = subcat["value"]
                combo_key  = f"{scope}_{cat_value}_{subcat_val}_per_game"

                if skip_keys and combo_key in skip_keys:
                    # Still change sub for state consistency, then skip
                    try:
                        await _page.select_option("#subcategory", value=subcat_val)
                        await _timed_drain(f"skip-sub={subcat_val}")
                        _current_sub = subcat_val
                    except Exception:
                        pass
                    _emit_skip(scope, cat_info, subcat, records, on_result)
                    continue

                try:
                    await _page.select_option("#subcategory", value=subcat_val)
                    _current_sub = subcat_val
                except Exception as e:
                    logger.warning(f"[WS-HTTP] select_option #subcategory={subcat_val} failed: {e}")
                    _handle_result(None, scope, cat_info, subcat, records, on_result)
                    continue

                result = await _wait_for_ajax(
                    cat_value, "0", expected_sub=subcat_val, timeout=6.0
                )
                _handle_result(result, scope, cat_info, subcat, records, on_result)

    try:
        _page.remove_listener("response", _capture_stats_response)
    except Exception:
        pass

    ok_count = sum(1 for r in records if r["parse_status"] == "OK" and not r["is_derived"])
    logger.info(
        f"[WS-HTTP] Detailed scrape done: {ok_count}/{ok_count} combinations OK"
    )

    return {
        "categories": _categories,
        "records":    records,
        "audit":      dict(_audit),
    }


def get_detailed_stats_full(
    stage_id: int,
    region_id: int = 252,
    tournament_id: int = 2,
    season_id: int = 10743,
    scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
    skip_keys: set[str] | None = None,
    on_result: Callable[[dict], None] | None = None,
    stats_url: str | None = None,
) -> dict:
    """
    Full scrape of WhoScored Detailed tab (Defensive/Offensive/Passing categories).

    Args:
        stage_id:      WhoScored stageId.
        region_id:     WhoScored region ID.
        tournament_id: WhoScored tournament ID.
        season_id:     WhoScored season ID.
        scopes:        Venue scopes to iterate.
        skip_keys:     Set of "{scope}_{category}_{subfilter}_{rate_mode}" keys
                       that should be skipped (already cached). Passed through
                       to _async_scrape_detailed_tab.
        on_result:     Callable invoked immediately after each combination with
                       the record dict. Use for incremental cache writes.

    Returns same structure as _async_scrape_detailed_tab:
        {
            "categories": [{value, text, group}],
            "records": [...]
        }

    Raises WhoScoredChallengeError if blocked or 0 non-skipped records captured.
    """
    init_session()
    stats_url = stats_url or (
        f"{_BASE}/Regions/{region_id}/Tournaments/{tournament_id}"
        f"/Seasons/{season_id}/Stages/{stage_id}/TeamStatistics"
    )
    with _req_lock:
        # 3 scopes × 16 cats × ~35s/cat + subcategory overhead ≈ 2500s
        result = _run_async(
            _async_scrape_detailed_tab(stats_url, scopes, skip_keys=skip_keys, on_result=on_result),
            timeout=4000,
        )

    all_records = result.get("records", [])
    total    = len([r for r in all_records if r["parse_status"] != "SKIPPED"])
    ok       = sum(1 for r in all_records if r["parse_status"] == "OK")
    skipped  = sum(1 for r in all_records if r["parse_status"] == "SKIPPED")
    if total == 0 and skipped == 0:
        raise WhoScoredChallengeError(
            f"[WS-HTTP] Detailed scrape: 0 records. stageId={stage_id}"
        )
    logger.info(
        f"[WS-HTTP] Detailed scrape done: {ok}/{total} combinations OK"
        + (f" ({skipped} skipped by cache)" if skipped else "")
    )
    return result


# ─────────────────────────────────────────────────────────────────────────────

def ws_fetch(path: str, params: dict | None = None) -> dict | None:
    """
    Low-level: fetch() satu endpoint via page.evaluate dalam browser.
    Gunakan untuk endpoint yang Angular tidak auto-trigger.

    Note: /statisticsfeed/ butuh OddsChecker fingerprint → gunakan get_team_stats()
    yang pakai intercept (lebih reliable). ws_fetch() lebih cocok untuk endpoint lain.
    """
    init_session()
    from urllib.parse import urlencode
    url = _BASE + path
    if params:
        qs = urlencode({k: v for k, v in params.items() if v != ""})
        if qs:
            url += "?" + qs

    with _req_lock:
        status, text = _run_async(_async_fetch_js(url))

    if status == 0:
        logger.warning(f"[WS-HTTP] ws_fetch network error: {text[:200]}")
        return None
    if status in (403, 503):
        raise WhoScoredChallengeError(f"[WS-HTTP] {status} pada {path}")
    if status != 200:
        logger.warning(f"[WS-HTTP] {path} → {status}")
        return None
    try:
        return json.loads(text)
    except Exception:
        logger.warning(f"[WS-HTTP] {path} bukan JSON: {text[:200]}")
        return None
