"""
WhoScored scraper — Eksperimen Playwright Firefox + network interception.

Strategi:
1. Buka homepage WhoScored untuk warm-up cookies
2. Navigasi ke halaman statistik tim
3. Intercept semua JSON responses dari api.whoscored.com atau XHR internal
4. Klik tab Defensive/Offensive/Passing untuk trigger lebih banyak data
5. Fallback: coba extract JS global variables
6. Parse hasil ke format PlayerStats

Jika gagal (captured_json kosong / parser return []) → caller harus fallback ke Sofascore.
"""

import asyncio
import logging

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
)

# ─── Team ID mapping (WhoScored internal IDs) ─────────────────────────────────

# Format: "Team Name": (id, "country-team-slug")
# Slug diambil dari URL WhoScored: /teams/{id}/show/{slug}
WHOSCORED_TEAMS: dict[str, tuple[int, str]] = {
    # Premier League
    "AFC Bournemouth":         (183,   "england-bournemouth"),
    "Bournemouth":             (183,   "england-bournemouth"),
    "Arsenal":                 (13,    "england-arsenal"),
    "Aston Villa":             (17,    "england-aston-villa"),
    "Brentford":               (189,   "england-brentford"),
    "Brighton":                (127,   "england-brighton"),
    "Chelsea":                 (155,   "england-chelsea"),
    "Crystal Palace":          (170,   "england-crystal-palace"),
    "Everton":                 (30,    "england-everton"),
    "Fulham":                  (36,    "england-fulham"),
    "Liverpool":               (26,    "england-liverpool"),
    "Manchester City":         (167,   "england-manchester-city"),
    "Manchester United":       (32,    "england-manchester-united"),
    "Newcastle United":        (23,    "england-newcastle-united"),
    "Nottingham Forest":       (14,    "england-nottingham-forest"),
    "Tottenham Hotspur":       (65,    "england-tottenham-hotspur"),
    "West Ham United":         (37,    "england-west-ham-united"),
    "Wolverhampton Wanderers": (161,   "england-wolverhampton-wanderers"),
    "Wolverhampton":           (161,   "england-wolverhampton-wanderers"),
    # Championship
    "Birmingham City":         (157,   "england-birmingham"),
    "Blackburn Rovers":        (158,   "england-blackburn"),
    "Bristol City":            (182,   "england-bristol-city"),
    "Charlton Athletic":       (160,   "england-charlton"),
    "Coventry City":           (17,    "england-coventry"),
    "Derby County":            (20,    "england-derby"),
    "Hull City":               (214,   "england-hull"),
    "Ipswich Town":            (165,   "england-ipswich"),
    "Leicester City":          (14,    "england-leicester"),
    "Middlesbrough":           (21,    "england-middlesbrough"),
    "Millwall":                (192,   "england-millwall"),
    "Norwich City":            (168,   "england-norwich"),
    "Oxford United":           (197,   "england-oxford"),
    "Portsmouth":              (169,   "england-portsmouth"),
    "Preston North End":       (181,   "england-preston"),
    "Queens Park Rangers":     (171,   "england-queens-park-rangers"),
    "Sheffield United":        (163,   "england-sheffield-united"),
    "Sheffield Wednesday":     (25,    "england-sheffield-wednesday"),
    "Southampton":             (18,    "england-southampton"),
    "Stoke City":              (96,    "england-stoke"),
    "Swansea City":            (259,   "england-swansea"),
    "Watford":                 (27,    "england-watford"),
    "West Bromwich Albion":    (175,   "england-west-bromwich-albion"),
    "West Brom":               (175,   "england-west-bromwich-albion"),
    "Wrexham":                 (199,   "england-wrexham"),
    # League One
    "AFC Wimbledon":           (5955,  "england-afc-wimbledon"),
    "Barnsley":                (142,   "england-barnsley"),
    "Blackpool":               (93,    "england-blackpool"),
    "Bolton Wanderers":        (92,    "england-bolton"),
    "Bradford City":           (22,    "england-bradford"),
    "Burton Albion":           (1786,  "england-burton"),
    "Cardiff City":            (188,   "england-cardiff"),
    "Doncaster Rovers":        (910,   "england-doncaster"),
    "Exeter City":             (98,    "england-exeter"),
    "Huddersfield Town":       (166,   "england-huddersfield"),
    "Leyton Orient":           (97,    "england-leyton-orient"),
    "Lincoln City":            (203,   "england-lincoln-city"),
    "Luton Town":              (95,    "england-luton"),
    "Mansfield Town":          (99,    "england-mansfield"),
    "Northampton Town":        (316,   "england-northampton"),
    "Peterborough United":     (215,   "england-peterborough"),
    "Plymouth Argyle":         (212,   "england-plymouth"),
    "Port Vale":               (91,    "england-port-vale"),
    "Reading":                 (94,    "england-reading"),
    "Rotherham United":        (210,   "england-rotherham"),
    "Stevenage":               (990,   "england-stevenage"),
    "Stockport County":        (172,   "england-stockport-county"),
    "Wigan Athletic":          (194,   "england-wigan"),
    "Wycombe Wanderers":       (196,   "england-wycombe"),
    # League Two
    "Accrington Stanley":      (2157,  "england-accrington"),
    "Barnet":                  (206,   "england-barnet"),
    "Barrow":                  (1383,  "england-barrow"),
    "Barrow AFC":              (1383,  "england-barrow"),
    "Bristol Rovers":          (185,   "england-bristol-rovers"),
    "Bromley":                 (3940,  "england-bromley"),
    "Cambridge United":        (193,   "england-cambridge-u"),
    "Cheltenham Town":         (258,   "england-cheltenham"),
    "Chesterfield":            (180,   "england-chesterfield"),
    "Colchester United":       (195,   "england-colchester"),
    "Crawley Town":            (1994,  "england-crawley"),
    "Crewe Alexandra":         (176,   "england-crewe"),
    "Fleetwood Town":          (3936,  "england-fleetwood"),
    "Gillingham":              (191,   "england-gillingham"),
    "Grimsby Town":            (164,   "england-grimsby"),
    "Harrogate Town":          (1974,  "england-harrogate-town"),
    "Milton Keynes Dons":      (28,    "england-milton-keynes-dons"),
    "Newport County":          (1394,  "england-newport"),
    "Notts County":            (198,   "england-notts-co-"),
    "Oldham Athletic":         (190,   "england-oldham"),
    "Salford City":            (10616, "england-salford-city"),
    "Shrewsbury Town":         (207,   "england-shrewsbury"),
    "Swindon Town":            (159,   "england-swindon"),
    "Tranmere Rovers":         (141,   "england-tranmere"),
    "Walsall":                 (173,   "england-walsall"),
    # La Liga
    "Atletico Madrid":         (45,    "spain-atletico-madrid"),
    "Athletic Club":           (56,    "spain-athletic-club"),
    "Barcelona":               (174,   "spain-barcelona"),
    "Celta Vigo":              (31,    "spain-celta-vigo"),
    "Real Madrid":             (52,    "spain-real-madrid"),
    "Real Sociedad":           (214,   "spain-real-sociedad"),
    "Sevilla":                 (67,    "spain-sevilla"),
    "Valencia":                (278,   "spain-valencia"),
    "Villarreal":              (97,    "spain-villarreal"),
    # Bundesliga
    "Bayern Munich":           (159,   "germany-bayern-munich"),
    "Borussia Dortmund":       (95,    "germany-borussia-dortmund"),
    "Bayer Leverkusen":        (44,    "germany-bayer-leverkusen"),
    "RB Leipzig":              (338,   "germany-rb-leipzig"),
    # Serie A
    "Inter Milan":             (75,    "italy-inter-milan"),
    "Juventus":                (88,    "italy-juventus"),
    "AC Milan":                (79,    "italy-ac-milan"),
    "Napoli":                  (77,    "italy-napoli"),
    "Roma":                    (146,   "italy-roma"),
    "Lazio":                   (89,    "italy-lazio"),
    # Ligue 1
    "Paris Saint-Germain":     (304,   "france-paris-saint-germain"),
    "Marseille":               (131,   "france-marseille"),
    "Lyon":                    (58,    "france-lyon"),
}

# Backward compat: dict of id only (used by routes)
WHOSCORED_TEAM_IDS: dict[str, int] = {k: v[0] for k, v in WHOSCORED_TEAMS.items()}


def get_team_info(team_name: str) -> tuple[int, str] | None:
    """Lookup WhoScored (id, slug). Exact match dulu, lalu fuzzy."""
    if team_name in WHOSCORED_TEAMS:
        return WHOSCORED_TEAMS[team_name]
    tl = team_name.lower()
    for k, v in WHOSCORED_TEAMS.items():
        if tl in k.lower() or k.lower() in tl:
            return v
    return None


def get_team_id(team_name: str) -> int | None:
    """Lookup WhoScored team ID saja (backward compat)."""
    info = get_team_info(team_name)
    return info[0] if info else None


# ─── Async scraper ─────────────────────────────────────────────────────────────

async def _scrape_whoscored_async(team_id: int, team_slug: str) -> list[dict]:
    """
    Scrape player statistics untuk satu tim dari WhoScored.
    Strategi: navigasi ke /teams/{id}/show/{slug}, tunggu tabel AngularJS render.
    Returns list of player dicts, atau [] jika gagal.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()

        # ── Warm-up: homepage ──
        try:
            logger.info("[WhoScored] Navigating to homepage...")
            await page.goto("https://www.whoscored.com/", wait_until="load", timeout=60_000)
            await asyncio.sleep(2)
            logger.info(f"[WhoScored] Homepage title: {await page.title()}")
        except Exception as e:
            logger.warning(f"[WhoScored] Homepage: {e}")

        # ── Dismiss cookie consent (setelah homepage warm-up) ──
        for consent_sel in [
            "button:has-text('Accept All')",
            "button:has-text('Accept all')",
            "button:has-text('Accept Cookies')",
            "#CybotCookiebotDialogBodyButtonAccept",
            ".cookie-accept",
        ]:
            try:
                await page.click(consent_sel, timeout=3_000)
                logger.info(f"[WhoScored] Cookie consent dismissed: {consent_sel}")
                await asyncio.sleep(1)
                break
            except Exception:
                pass

        # ── Team show page — tabel squad stats ada di #team-squad-stats ──
        team_url = f"https://www.whoscored.com/teams/{team_id}/show/{team_slug}"
        try:
            logger.info(f"[WhoScored] Navigating to: {team_url}")
            await page.goto(team_url, wait_until="load", timeout=60_000)
            await asyncio.sleep(4)
            title = await page.title()
            logger.info(f"[WhoScored] Page title: {title} | URL: {page.url}")
        except Exception as e:
            logger.warning(f"[WhoScored] Navigate gagal: {e}")
            await browser.close()
            return []

        # ── Tunggu tabel AngularJS render ──
        try:
            await page.wait_for_selector("#top-player-stats-summary-grid tbody tr", timeout=30_000)
        except Exception:
            logger.warning("[WhoScored] Tabel summary tidak render")
            await browser.close()
            return []

        players = await _scrape_team_stats_from_page(page)
        await browser.close()

    logger.info(f"[WhoScored] team_id={team_id}: {len(players)} players parsed")
    return players


# ─── JS helper (shared by all extractors) ─────────────────────────────────────

_JS_EXTRACT = r"""(args) => {
    const [tableSel, fieldMap] = args;
    const table = document.querySelector(tableSel);
    if (!table) return {};
    const ths = Array.from(table.querySelectorAll('thead th'));
    const colMap = {};
    ths.forEach((th, i) => { const sn = th.getAttribute('data-stat-name'); if (sn) colMap[sn] = i; });
    const out = {};
    Array.from(table.querySelectorAll('tbody tr')).forEach(row => {
        const link = row.querySelector('a.player-link[href*="/players/"]');
        if (!link) return;
        const m = link.href.match(/\/players\/(\d+)\/show\//i);
        if (!m) return;
        const pid = parseInt(m[1]);
        const cells = Array.from(row.querySelectorAll('td')).map(td => td.textContent.trim().replace(/\s+/g, ' '));
        const stats = {};
        for (const [statName, field] of Object.entries(fieldMap)) {
            const idx = colMap[statName];
            if (idx === undefined || idx >= cells.length) { stats[field] = null; continue; }
            const v = cells[idx].trim();
            // Kosong atau "-" → simpan null (bukan skip)
            if (!v || v === '-' || v === 'N/A') { stats[field] = null; continue; }
            const n = parseFloat(v.split('(')[0].trim());
            stats[field] = isNaN(n) ? null : n;
        }
        // Selalu simpan row jika ada player link (meski semua null)
        out[pid] = stats;
    });
    return out;
}"""

# Tab configuration: each tab defines its stat_key, table selector, and field map.
# Rating key per tab: "Rating" → mapped to tab-specific field.
_TAB_CONFIGS = [
    {
        "tab_href":  "#team-squad-stats-summary",
        "tab_name":  "summary",
        "stat_key":  "summary",
        "table_sel": "#statistics-table-summary #top-player-stats-summary-grid",
        "field_map": {
            "Apps":              "appearances",
            "minsPlayed":        "minutes",
            "goal":              "goals",
            "assistTotal":       "assists",
            "yellowCard":        "yellow_cards",
            "redCard":           "red_cards",
            "shotsPerGame":      "shots_pg",
            "passSuccess":       "pass_accuracy",
            "aerialWonPerGame":  "aerial_won_pg",
            "manOfTheMatch":     "motm",
            "Rating":            "avg_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-defensive",
        "tab_name":  "defensive",
        "stat_key":  "defensive",
        "table_sel": "#statistics-table-defensive #top-player-stats-summary-grid",
        "field_map": {
            "Apps":                   "appearances",
            "minsPlayed":             "minutes",
            "tacklePerGame":          "tackles_pg",
            "interceptionPerGame":    "interceptions_pg",
            "foulsPerGame":           "fouls_pg",
            "clearancePerGame":       "clearances_pg",
            "outfielderBlockPerGame": "blocks_pg",
            "Rating":                 "def_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-offensive",
        "tab_name":  "offensive",
        "stat_key":  "offensive",
        "table_sel": "#statistics-table-offensive #top-player-stats-summary-grid",
        "field_map": {
            "Apps":                "appearances",
            "minsPlayed":          "minutes",
            "goal":                "goals",
            "assistTotal":         "assists",
            "shotsPerGame":        "shots_pg",
            "keyPassPerGame":      "key_passes_pg",
            "dribbleWonPerGame":   "dribbles_pg",
            "foulGivenPerGame":    "fouled_pg",
            "offsideGivenPerGame": "offsides_pg",
            "dispossessedPerGame": "dispossessed_pg",
            "turnoverPerGame":     "turnovers_pg",
            "Rating":              "off_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-passing",
        "tab_name":  "passing",
        "stat_key":  "passing",
        "table_sel": "#statistics-table-passing #top-player-stats-summary-grid",
        "field_map": {
            "Apps":                       "appearances",
            "minsPlayed":                 "minutes",
            "keyPassPerGame":             "key_passes_pg",
            "totalPassesPerGame":         "passes_pg",
            "passSuccess":                "pass_accuracy",
            "accurateCrossesPerGame":     "cross_accuracy",
            "accurateLongPassPerGame":    "long_balls_pg",
            "accurateThroughBallPerGame": "through_balls_pg",
            "Rating":                     "pass_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-xg",
        "tab_name":  "xg",
        "stat_key":  "xg",
        "table_sel": "#statistics-table-xg #top-player-stats-summary-grid",
        "field_map": {
            "Apps":        "appearances",
            "minsPlayed":  "minutes",
            "xG":          "xg_total",
            "goal":        "goals",
            "xGDiff":      "xg_diff",
            "xGPerNinety": "xg_pg",
            "totalShots":  "shots_total",
            "xGPerShot":   "xg_per_shot",
            "Rating":      "xg_rating",
        },
    },
]


async def _click_tab_and_wait(page, tab_href: str, stat_key: str):
    """Klik tab via MouseEvent bubbles agar AngularJS event handler aktif."""
    loading_sel = f"#statistics-table-{stat_key}-loading"
    # Semua tab pakai tabel ID yang sama: #top-player-stats-summary-grid
    # WhoScored hanya memindahkan tabel ke dalam container tab yang aktif
    grid_sel    = f"#statistics-table-{stat_key} #top-player-stats-summary-grid tbody tr"

    # Dismiss overlay lagi sebelum klik (overlay bisa re-appear)
    await _dismiss_overlays(page)

    # Dispatch real MouseEvent via JS — ini yang dikenali AngularJS
    clicked = await page.evaluate(f"""
        () => {{
            const el = document.querySelector('a[href="{tab_href}"]');
            if (!el) return false;
            el.dispatchEvent(new MouseEvent('click', {{bubbles: true, cancelable: true, view: window}}));
            return true;
        }}
    """)
    if clicked:
        logger.info(f"[WhoScored] Tab dispatched: {tab_href}")
    else:
        logger.warning(f"[WhoScored] Tab element not found: {tab_href}")
        return

    # Tunggu loading spinner hilang
    try:
        await page.wait_for_function(
            f'() => {{ const el = document.querySelector("{loading_sel}"); return !el || el.style.display === "none"; }}',
            timeout=20_000,
        )
    except Exception:
        pass

    # Tunggu baris tabel muncul
    try:
        await page.wait_for_selector(grid_sel, timeout=15_000)
        logger.info(f"[WhoScored] Grid {stat_key} ready")
    except Exception:
        logger.warning(f"[WhoScored] Grid {stat_key} belum muncul setelah 15s")
        # Debug: cari semua tabel/grid aktif di halaman
        debug = await page.evaluate("""
            () => {
                const info = {};
                // Semua table dengan id
                info.tables = Array.from(document.querySelectorAll('table[id]')).map(t => ({
                    id: t.id,
                    rows: t.querySelectorAll('tbody tr').length,
                    visible: t.offsetParent !== null,
                }));
                // Semua div[id] yang mengandung kata "stats" atau "squad"
                info.statsDivs = Array.from(document.querySelectorAll('div[id]'))
                    .filter(d => /stats|squad|player/i.test(d.id))
                    .map(d => ({
                        id: d.id,
                        display: window.getComputedStyle(d).display,
                        children: d.children.length,
                        tables: d.querySelectorAll('table').length,
                    }));
                return info;
            }
        """)
        logger.info(f"[WhoScored] PAGE DEBUG after {tab_href}: tables={debug.get('tables')} statsDivs={debug.get('statsDivs')}")

    await asyncio.sleep(0.5)


async def _click_field_and_wait(page, field_value: str, stat_key: str):
    """Toggle Overall/Home/Away via dispatchEvent agar AngularJS memprosesnya."""
    loading_sel = f"#statistics-table-{stat_key}-loading"
    try:
        clicked = await page.evaluate(f"""
            () => {{
                let el = document.querySelector('#statistics-mini-filter-{stat_key} dl#field a.option[data-value="{field_value}"]');
                if (!el) el = document.querySelector('dl#field a.option[data-value="{field_value}"]');
                if (!el) return false;
                el.dispatchEvent(new MouseEvent('click', {{bubbles: true, cancelable: true, view: window}}));
                return true;
            }}
        """)
        if not clicked:
            logger.debug(f"[WhoScored] Field option '{field_value}' not found for {stat_key}")
            return
        # Tunggu loading indicator selesai
        try:
            await page.wait_for_function(
                f'() => {{ const el = document.querySelector("{loading_sel}"); return !el || el.style.display === "none"; }}',
                timeout=15_000,
            )
        except Exception:
            pass
        await asyncio.sleep(1)  # Beri waktu AngularJS re-render tabel
    except Exception as e:
        logger.debug(f"[WhoScored] Field toggle {field_value} on {stat_key}: {e}")


async def _extract_rows(page, table_sel: str, field_map: dict) -> dict:
    """Extract stats dari tabel yang sedang aktif. Returns {int_pid: {field: val}}."""
    try:
        result = await page.evaluate(_JS_EXTRACT, [table_sel, field_map])
        return {int(k): v for k, v in (result or {}).items()}
    except Exception as e:
        logger.warning(f"[WhoScored] _extract_rows ({table_sel}): {e}")
        return {}


async def _extract_summary_players(page) -> list[dict]:
    """
    Extract Summary tab Overall — player metadata + stats.
    Returns list[dict] dengan player_id, player_name, age, position + Summary stats.
    """
    try:
        players = await page.evaluate(r"""
            () => {
                const table = document.querySelector('#top-player-stats-summary-grid');
                if (!table) return [];
                const ths = Array.from(table.querySelectorAll('thead th'));
                const colMap = {};
                ths.forEach((th, i) => { const sn = th.getAttribute('data-stat-name'); if (sn) colMap[sn] = i; });
                const _v = (cells, sn) => {
                    const idx = colMap[sn];
                    if (idx === undefined || idx >= cells.length) return null;
                    const v = cells[idx].trim();
                    if (!v || v === '-') return null;
                    const n = parseFloat(v.split('(')[0].trim());
                    return isNaN(n) ? null : n;
                };
                return Array.from(table.querySelectorAll('tbody tr')).map(row => {
                    const link = row.querySelector('a.player-link[href*="/players/"]');
                    if (!link) return null;
                    const m = link.href.match(/\/players\/(\d+)\/show\//i);
                    if (!m) return null;
                    const player_id = parseInt(m[1]);
                    const span = link.querySelector('span.iconize-icon-left');
                    const player_name = span
                        ? (span.childNodes[0] || {}).textContent?.trim() || link.textContent.trim()
                        : link.textContent.trim();
                    const metas = Array.from(row.querySelectorAll('.player-meta-data'))
                        .map(s => s.textContent.trim()).filter(s => s);
                    const age = metas[0] ? parseInt(metas[0]) : null;
                    const position = metas[1] ? metas[1].replace(/^,\s*/, '').trim() : null;
                    const cells = Array.from(row.querySelectorAll('td')).map(td => td.textContent.trim().replace(/\s+/g, ' '));
                    const appsIdx = colMap['Apps'];
                    const appsRaw = appsIdx !== undefined ? (cells[appsIdx] || '') : '';
                    const appearances = appsRaw ? parseInt(appsRaw) : null;
                    return {
                        player_id,
                        player_name,
                        age:           isNaN(age) ? null : age,
                        position,
                        appearances:   isNaN(appearances) ? null : appearances,
                        minutes:       _v(cells, 'minsPlayed'),
                        goals:         _v(cells, 'goal'),
                        assists:       _v(cells, 'assistTotal'),
                        yellow_cards:  _v(cells, 'yellowCard'),
                        red_cards:     _v(cells, 'redCard'),
                        shots_pg:      _v(cells, 'shotsPerGame'),
                        pass_accuracy: _v(cells, 'passSuccess'),
                        aerial_won_pg: _v(cells, 'aerialWonPerGame'),
                        motm:          _v(cells, 'manOfTheMatch'),
                        avg_rating:    _v(cells, 'Rating'),
                    };
                }).filter(r => r !== null);
            }
        """)
        logger.info(f"[WhoScored] Summary extracted {len(players)} players")
        return players or []
    except Exception as e:
        logger.warning(f"[WhoScored] _extract_summary_players: {e}")
        return []


async def _dismiss_overlays(page):
    """Sembunyikan overlay/iklan yang menghalangi klik tab."""
    try:
        await page.evaluate("""
            () => {
                // Sembunyikan elemen dengan class yang mengandung overlay pattern
                const selectors = [
                    '[class*="sc-np32r2"]',
                    '[class*="fDtvqm"]',
                    '.qc-cmp2-ui',
                    '#qc-cmp2-ui',
                    '.didomi-popup-container',
                    '#sp-cc',
                    '.evidon-banner',
                ];
                selectors.forEach(sel => {
                    document.querySelectorAll(sel).forEach(el => {
                        el.style.display = 'none';
                        el.style.visibility = 'hidden';
                        el.style.pointerEvents = 'none';
                    });
                });
                // Hapus semua elemen dengan position fixed/absolute yang menutupi halaman
                document.querySelectorAll('body > div, body > section').forEach(el => {
                    const style = window.getComputedStyle(el);
                    if (style.position === 'fixed' || style.zIndex > 1000) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width > window.innerWidth * 0.5 && rect.height > 100) {
                            el.style.display = 'none';
                        }
                    }
                });
            }
        """)
        logger.info("[WhoScored] Overlays dismissed")
    except Exception as e:
        logger.debug(f"[WhoScored] Dismiss overlays: {e}")


async def _scrape_team_stats_from_page(page) -> list[dict]:
    """
    Shared: extract semua tab (Summary/Defensive/Offensive/Passing/xG)
    untuk Overall + Home + Away.
    Halaman harus sudah di-load dan #top-player-stats-summary-grid sudah render.
    Returns list[dict] siap insert ke PlayerStats.
    """
    import json as _json

    # Dismiss overlay sebelum mulai scrape tab
    await _dismiss_overlays(page)

    # ── 0. Pastikan filter Summary = Overall sebelum extract metadata ──
    # WhoScored kadang default ke "Home" — klik explicit ke Overall
    await _click_field_and_wait(page, "Overall", "summary")

    # ── 1. Summary Overall — metadata + stats ──
    players = await _extract_summary_players(page)
    if not players:
        return []
    pid_map = {p["player_id"]: p for p in players if p.get("player_id")}

    # home/away accumulator: {pid: {tab_name: {field: val}}}
    home_acc: dict[int, dict] = {pid: {} for pid in pid_map}
    away_acc: dict[int, dict] = {pid: {} for pid in pid_map}

    # ── 2. Loop setiap tab: Overall → merge ke pid_map; Home/Away → accumulate ──
    for cfg in _TAB_CONFIGS:
        tab_href  = cfg["tab_href"]
        tab_name  = cfg["tab_name"]
        stat_key  = cfg["stat_key"]
        table_sel = cfg["table_sel"]
        field_map = cfg["field_map"]

        # Klik tab (aktifkan)
        await _click_tab_and_wait(page, tab_href, stat_key)

        for field_value in ("Overall", "Home", "Away"):
            await _click_field_and_wait(page, field_value, stat_key)
            rows = await _extract_rows(page, table_sel, field_map)
            logger.info(f"[WhoScored] {tab_name}/{field_value}: {len(rows)} players")

            for pid, stats in rows.items():
                if pid not in pid_map:
                    continue
                if field_value == "Overall" and tab_name != "summary":
                    # Summary Overall sudah diambil, skip duplikasi
                    pid_map[pid].update({k: v for k, v in stats.items() if v is not None})
                elif field_value == "Home":
                    home_acc[pid][tab_name] = stats
                elif field_value == "Away":
                    away_acc[pid][tab_name] = stats

        # Reset ke Overall sebelum tab berikutnya
        await _click_field_and_wait(page, "Overall", stat_key)

    # ── 3. Update flat home/away columns dari summary split ──
    for pid in pid_map:
        hs = home_acc[pid].get("summary", {})
        as_ = away_acc[pid].get("summary", {})
        if hs:
            pid_map[pid].update({
                "home_goals": hs.get("goals"), "home_rating": hs.get("avg_rating"),
                "home_appearances": hs.get("appearances"),
            })
        if as_:
            pid_map[pid].update({
                "away_goals": as_.get("goals"), "away_rating": as_.get("avg_rating"),
                "away_appearances": as_.get("appearances"),
            })

    # ── 4. Serialize home/away JSON ──
    for pid in pid_map:
        pid_map[pid]["home_stats"] = _json.dumps(home_acc.get(pid, {}), ensure_ascii=False)
        pid_map[pid]["away_stats"] = _json.dumps(away_acc.get(pid, {}), ensure_ascii=False)

    return players


# ─── Match URL scraper (Option A: manual URL input) ────────────────────────────

async def _scrape_from_match_url_async(match_url: str) -> dict[str, list[dict]]:
    """
    Navigasi ke WhoScored match preview page, klik .team-link home+away,
    scrape stats setiap tim. Returns {"home": [...], "away": [...]}.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()

        # ── Navigasi ke match preview page ──
        # Pakai "commit" (response diterima) bukan "load" (semua resource selesai)
        # karena WhoScored berat — kita cuma butuh a.team-link muncul
        logger.info(f"[WhoScored] Navigating to match URL: {match_url}")
        try:
            await page.goto(match_url, wait_until="commit", timeout=30_000)
        except Exception as e:
            logger.warning(f"[WhoScored] goto commit gagal ({e}), lanjut...")
        # Tunggu a.team-link muncul (max 30s setelah commit)
        try:
            await page.wait_for_selector("a.team-link", timeout=30_000)
        except Exception as e:
            logger.warning(f"[WhoScored] a.team-link tidak muncul: {e}")
            await browser.close()
            return {"home": [], "away": []}
        logger.info(f"[WhoScored] Match page ready: {await page.title()}")

        # ── Cari unique .team-link (home + away) via JS — deduplicate by href ──
        try:
            unique_links = await page.evaluate("""
                () => {
                    const seen = new Set();
                    const result = [];
                    for (const el of document.querySelectorAll('a.team-link')) {
                        const href = el.getAttribute('href');
                        if (href && !seen.has(href)) {
                            seen.add(href);
                            result.push({ text: el.textContent.trim(), href: el.href });
                        }
                    }
                    return result;
                }
            """)
            logger.info(f"[WhoScored] Unique team-links: {unique_links}")
        except Exception as e:
            logger.warning(f"[WhoScored] Tidak menemukan .team-link: {e}")
            await browser.close()
            return {"home": [], "away": []}

        if len(unique_links) < 2:
            logger.warning(f"[WhoScored] Hanya {len(unique_links)} unique team-link, perlu 2: {unique_links}")
            await browser.close()
            return {"home": [], "away": []}

        # Ekstrak URL kedua tim
        team_urls = []
        for link_info in unique_links[:2]:
            href = link_info["href"]
            if not href.startswith("http"):
                href = f"https://www.whoscored.com{href}"
            team_urls.append((link_info["text"], href))

        results = {}
        for label, (team_text, team_url) in zip(["home", "away"], team_urls):
            try:
                logger.info(f"[WhoScored] Navigating to {label} team: '{team_text}' → {team_url}")
                try:
                    await page.goto(team_url, wait_until="commit", timeout=30_000)
                except Exception as e:
                    logger.warning(f"[WhoScored] {label} goto commit gagal ({e}), lanjut...")
                # Tunggu tabel muncul (AngularJS render) — tidak perlu full page load
                # Tunggu dua tahap:
                # 1. #team-squad-stats (div statis, muncul cepat)
                # 2. tbody tr di dalam tabel summary (AngularJS render — lebih lambat)
                try:
                    await page.wait_for_selector("#team-squad-stats", timeout=30_000)
                except Exception:
                    logger.warning(f"[WhoScored] {label}: #team-squad-stats tidak muncul")
                    results[label] = []
                    continue
                try:
                    await page.wait_for_selector(
                        "#top-player-stats-summary-grid tbody tr",
                        timeout=30_000,
                    )
                except Exception:
                    logger.warning(f"[WhoScored] {label}: tabel summary belum render setelah 30s")
                    results[label] = []
                    continue
                logger.info(f"[WhoScored] {label} team page ready: {await page.title()}")
                players = await _scrape_team_stats_from_page(page)
                logger.info(f"[WhoScored] {label}: {len(players)} players")
                results[label] = players

            except Exception as e:
                logger.warning(f"[WhoScored] Error scraping {label} team '{team_text}': {e}")
                results[label] = []

        await browser.close()
        return results


def scrape_from_match_url(match_url: str) -> dict[str, list[dict]]:
    """
    Sync wrapper untuk scrape WhoScored dari match preview URL.
    Returns {"home": [...], "away": [...]} — bisa kosong jika gagal.
    """
    logger.info(f"[WhoScored] scrape_from_match_url: {match_url}")
    try:
        return asyncio.run(_scrape_from_match_url_async(match_url))
    except Exception as e:
        logger.warning(f"[WhoScored] scrape_from_match_url gagal: {e}")
        return {"home": [], "away": []}


# ─── Sync wrapper ──────────────────────────────────────────────────────────────

def scrape_whoscored_team(team_name: str) -> list[dict]:
    """
    Sync wrapper. Returns list player dicts, atau [] jika gagal.
    Caller harus fallback ke Sofascore jika return [].
    """
    info = get_team_info(team_name)
    if not info:
        logger.info(f"[WhoScored] Team '{team_name}' tidak ada di mapping — skip")
        return []

    team_id, team_slug = info
    logger.info(f"[WhoScored] Scraping team '{team_name}' (id={team_id}, slug={team_slug})...")
    try:
        return asyncio.run(_scrape_whoscored_async(team_id, team_slug))
    except Exception as e:
        logger.warning(f"[WhoScored] Scraping failed untuk '{team_name}': {e}")
        return []
