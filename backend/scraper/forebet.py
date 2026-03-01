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
        await page.goto("https://www.forebet.com/", wait_until="load", timeout=45000)
    except Exception as e:
        logger.warning(f"[Forebet] Homepage load (non-critical): {e}")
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
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(2)

            full  = await page.evaluate("document.body.innerText")
            lines = full.splitlines()

            # CF block check
            if "Just a moment" in full or "Checking your browser" in full:
                logger.warning("[Forebet] Cloudflare block detected")
                return {"error": "Cloudflare block"}

            data: dict = {"url": url, "scraped_at": datetime.utcnow().isoformat()}

            # ─── 1X2 probabilities ───────────────────────────────────────────
            # Format text: "323730X2 - 23.118°3.80"
            # NNNNNN(1|X|2)N - N<avg>
            m = re.search(r"(\d{2})(\d{2})(\d{2})(1|X|2)(\d)\s*-\s*(\d)(\d+\.\d+)", full)
            if m:
                data["prob_home"]       = int(m.group(1))
                data["prob_draw"]       = int(m.group(2))
                data["prob_away"]       = int(m.group(3))
                data["prediction_1x2"]  = {"1": "Home", "X": "Draw", "2": "Away"}[m.group(4)]
                data["predicted_score"] = f"{m.group(5)}-{m.group(6)}"
                data["avg_goals"]       = float(m.group(7))

            # ─── Over/Under 2.5 & BTTS (standalone % elements) ──────────────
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

            # ─── Temperature: 1-2 digit, masuk akal (<60°) ──────────────────
            for tc in re.findall(r"\b(\d{1,2})°", full):
                t_val = int(tc)
                if 0 <= t_val <= 50:
                    data["temperature_c"] = t_val
                    break

            # ─── Bookmaker coef (odds untuk prediksi, setelah °) ─────────────
            coef_m = re.search(r"\d°(\d+\.\d{2})", full)
            if coef_m:
                data["market_coef"] = float(coef_m.group(1))

            # ─── Form (W/D/L string, 4-8 chars) ─────────────────────────────
            forms = re.findall(r"\b([WDL]{4,8})\b", full)
            if len(forms) >= 2:
                data["home_form"] = forms[0]
                data["away_form"] = forms[1]

            # ─── League standings ────────────────────────────────────────────
            pos_m = re.findall(r"(\d+)(?:st|nd|rd|th)\s+place", full, re.IGNORECASE)
            if len(pos_m) >= 2:
                data["home_standing"] = int(pos_m[0])
                data["away_standing"] = int(pos_m[1])

            # ─── H2H (multi-line format) ─────────────────────────────────────
            # Format per entry:
            #   "DD/MM"
            #   "YYYY"
            #   " HomeTeamN - N"
            #   "(ht - ht)"
            #   " AwayTeam COMP"
            h2h_entries = []
            comp_codes = (
                "EPL|UCL|UEL|FA|EFL|CS|LL|SA|L1|BL|CL|EL|CONF|DFB|CC|"
                "SPL|ISA|LFP|BL2|NL|League Cup|Super Cup"
            )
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

                        if hm and am and re.match(r"^\d{{4}}$", year):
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
