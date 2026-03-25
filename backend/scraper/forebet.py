"""
Forebet scraper via Playwright.
Mengambil prediksi matematis Forebet (1X2, O/U, BTTS, form, H2H, dll)
dari halaman match Forebet menggunakan browser context untuk bypass Cloudflare.
"""

import asyncio
import logging
import re
from datetime import datetime

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"


async def _make_browser_context(playwright):
    """Launch Firefox dan visit forebet.com untuk dapat CF clearance cookies."""
    browser = await playwright.firefox.launch(headless=True)
    context = await browser.new_context(
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 900},
        locale="en-US",
    )
    page = await context.new_page()
    try:
        await page.goto("https://www.forebet.com/", wait_until="domcontentloaded", timeout=90000)
        await asyncio.sleep(3)
    except Exception as e:
        logger.warning(f"[Forebet] Homepage load (non-critical): {e}")
        await asyncio.sleep(5)
    finally:
        await page.close()
    return browser, context


async def _scrape_async(url: str) -> dict:
    """Scrape halaman match Forebet dan return dict data prediksi."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, ctx = await _make_browser_context(p)
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=90000)
            await asyncio.sleep(3)
            data = await _extract_page_data(page)
            data["url"] = url
            logger.info(
                f"[Forebet] Scraped: 1X2={data.get('prob_home')}/{data.get('prob_draw')}/{data.get('prob_away')} "
                f"pred={data.get('prediction_1x2')} score={data.get('predicted_score')} "
                f"ou={data.get('prob_over25')} btts={data.get('prob_btts_yes')} "
                f"h2h={len(data.get('h2h', []))}"
            )
            return data
        except Exception as e:
            logger.error(f"[Forebet] Scrape error: {e}")
            return {"error": str(e)}
        finally:
            await page.close()
            await browser.close()


def scrape_forebet(url: str) -> dict:
    """Sync wrapper — scrape halaman match Forebet."""
    return asyncio.run(_scrape_async(url))


_JS_EXTRACT_LINKS = """
() => {
    const results = [];
    document.querySelectorAll('a[href*="/en/football/matches/"]').forEach(a => {
        const href = a.href;
        const parts = a.textContent.split('\\n')
            .map(s => s.trim()).filter(s => s.length > 0);
        if (parts.length >= 2) results.push({ href, parts });
    });
    const seen = new Set();
    return results.filter(r => {
        if (seen.has(r.href)) return false;
        seen.add(r.href);
        return true;
    });
}
"""


async def _extract_page_data(page) -> dict:
    """Extract prediction data dari halaman match yang sudah di-load."""
    full  = await page.evaluate("document.body.innerText")
    lines = full.splitlines()

    if "Just a moment" in full or "Checking your browser" in full:
        return {"error": "Cloudflare block"}

    data: dict = {"scraped_at": datetime.utcnow().isoformat()}

    # Extract 1X2: cari digit-sequence + prediksi + skor + avg_goals
    # Contoh: "273044X0-21.92" atau "7157921-33.60" (home bisa 1-2 digit)
    m = re.search(r"(\d{4,7})(1|X|2)(\d)\s*-\s*(\d)(\d+\.\d+)", full)
    if m:
        digits = m.group(1)
        pred   = m.group(2)
        score  = f"{m.group(3)}-{m.group(4)}"
        avg    = float(m.group(5))
        # Coba semua kemungkinan split digits → 3 grup yang sum-nya ~100
        parsed = False
        for i in range(1, len(digits) - 1):
            for j in range(i + 1, len(digits)):
                h, d, a = int(digits[:i]), int(digits[i:j]), int(digits[j:])
                if 1 <= h <= 99 and 1 <= d <= 99 and 1 <= a <= 99 and 90 <= h + d + a <= 110:
                    data["prob_home"]       = h
                    data["prob_draw"]       = d
                    data["prob_away"]       = a
                    data["prediction_1x2"]  = {"1": "Home", "X": "Draw", "2": "Away"}[pred]
                    data["predicted_score"] = score
                    data["avg_goals"]       = avg
                    parsed = True
                    break
            if parsed:
                break

    pcts = await page.query_selector_all("[class*='percent'], .fpercent")
    standalone = []
    for el in pcts:
        t = (await el.inner_text()).strip()
        if re.match(r"^\d+%$", t):
            standalone.append(int(t.replace("%", "")))
    if len(standalone) >= 2:
        data["prob_over25"]   = standalone[0]
        data["prob_btts_yes"] = standalone[1]
    if len(standalone) >= 3:
        data["prob_over15"]   = standalone[2]

    for tc in re.findall(r"\b(\d{1,2})°", full):
        t_val = int(tc)
        if 0 <= t_val <= 50:
            data["temperature_c"] = t_val
            break

    coef_m = re.search(r"\d°(\d+\.\d{2})", full)
    if coef_m:
        data["market_coef"] = float(coef_m.group(1))

    forms = re.findall(r"\b([WDL]{4,8})\b", full)
    if len(forms) >= 2:
        data["home_form"] = forms[0]
        data["away_form"] = forms[1]

    pos_m = re.findall(r"(\d+)(?:st|nd|rd|th)\s+place", full, re.IGNORECASE)
    if len(pos_m) >= 2:
        data["home_standing"] = int(pos_m[0])
        data["away_standing"] = int(pos_m[1])

    comp_codes = (
        "EPL|UCL|UEL|FA|EFL|CS|LL|SA|L1|BL|CL|EL|CONF|DFB|CC|"
        "SPL|ISA|LFP|BL2|NL|League Cup|Super Cup"
    )
    h2h_entries = []
    i = 0
    while i < len(lines) and len(h2h_entries) < 10:
        ln = lines[i].strip()
        if re.match(r"^\d{2}/\d{2}$", ln) and i + 4 < len(lines):
            try:
                year      = lines[i + 1].strip()
                home_line = lines[i + 2].strip()
                ht_line   = lines[i + 3].strip()
                away_line = lines[i + 4].strip()
                hm = re.match(r"(.+?)\s*(\d+)\s*-\s*(\d+)\s*$", home_line)
                am = re.match(rf"(.+?)\s+({comp_codes})\s*$", away_line)
                if hm and am and re.match(r"^\d{4}$", year):
                    h2h_entries.append({
                        "date":        f"{ln}/{year}",
                        "home_team":   hm.group(1).strip(),
                        "home_score":  int(hm.group(2)),
                        "away_score":  int(hm.group(3)),
                        "away_team":   am.group(1).strip(),
                        "competition": am.group(2),
                    })
                    i += 5
                    continue
            except (IndexError, ValueError):
                pass
        i += 1

    if h2h_entries:
        data["h2h"] = h2h_entries

    return data


async def _discover_page(page, date_str: str) -> list[dict]:
    """Navigate ke halaman tanggal Forebet dan extract semua match links."""
    from datetime import date as _date
    today = str(_date.today())
    if date_str == today:
        url = "https://www.forebet.com/en/football-tips-and-predictions-for-today"
    else:
        url = f"https://www.forebet.com/en/football-predictions/predictions-1x2/{date_str}"
    logger.info(f"[Forebet] Discovering {date_str}: {url}")
    await page.goto(url, wait_until="domcontentloaded", timeout=90000)
    await asyncio.sleep(4)

    body = await page.evaluate("document.body.innerText")
    if "Just a moment" in body or "Checking your browser" in body:
        logger.warning("[Forebet] Cloudflare block on date page")
        return []

    logger.info(f"[Forebet] Date page: {await page.title()}")

    # Scroll to bottom agar semua match lazy-loaded
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await asyncio.sleep(1)
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await asyncio.sleep(1)

    raw = await page.evaluate(_JS_EXTRACT_LINKS)

    matches = []
    for item in raw:
        parts = item["parts"]
        href  = item["href"]
        home  = parts[0] if len(parts) > 0 else ""
        away  = parts[1] if len(parts) > 1 else ""
        dt    = parts[2] if len(parts) > 2 else ""
        if home and away:
            matches.append({"href": href, "home": home, "away": away, "forebet_date": dt})

    logger.info(f"[Forebet] Discovered {len(matches)} matches for {date_str}")
    return matches


async def _auto_scrape_async(
    dates: list[str],
    on_match_found: callable,  # callback(fb_match, db_match_id) → bool (scrape or skip)
    on_scraped: callable,       # callback(db_match_id, data, fb_match, score)
    on_failed: callable,        # callback(db_match_id, error)
    get_db_matches: callable,   # callback(date_str) → list of match-like objects
    fuzzy_match: callable,      # callback(fb_home, fb_away, candidates) → (match, score)|None
) -> None:
    """
    Single browser session: discover semua tanggal, scrape semua match yang cocok.
    Callback-based agar routes.py bisa update progress tanpa coupling ke DB.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, ctx = await _make_browser_context(p)
        page = await ctx.new_page()
        try:
            for date_str in dates:
                fb_matches = await _discover_page(page, date_str)
                if not fb_matches:
                    continue

                candidates = get_db_matches(date_str)
                if not candidates:
                    logger.info(f"[Forebet] No DB matches for {date_str}")
                    continue

                for fb in fb_matches:
                    result = fuzzy_match(fb["home"], fb["away"], candidates)
                    if result is None:
                        continue

                    db_match, score = result
                    should_scrape = on_match_found(fb, db_match, score)
                    if not should_scrape:
                        continue

                    try:
                        await page.goto(fb["href"], wait_until="domcontentloaded", timeout=90000)
                        await asyncio.sleep(3)
                        data = await _extract_page_data(page)
                        data["url"] = fb["href"]
                        if "error" in data:
                            raise ValueError(data["error"])
                        on_scraped(db_match, data, fb, score)
                    except Exception as e:
                        logger.error(f"[Forebet] Scrape failed {fb['href']}: {e}")
                        on_failed(db_match, e)

        finally:
            await page.close()
            await browser.close()


def discover_forebet_matches(date_str: str) -> list[dict]:
    """
    Sync wrapper — discover semua match Forebet untuk tanggal tertentu.
    date_str format: "YYYY-MM-DD"
    Returns list of {href, home, away, forebet_date}
    """
    async def _run():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            browser, ctx = await _make_browser_context(p)
            page = await ctx.new_page()
            try:
                return await _discover_page(page, date_str)
            finally:
                await page.close()
                await browser.close()

    return asyncio.run(_run())
