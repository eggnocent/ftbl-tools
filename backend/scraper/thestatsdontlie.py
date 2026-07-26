"""
Scraper xG stats dari thestatsdontlie.com.
Data diambil dari Google Sheets pubhtml yang di-embed di setiap halaman liga.
Tidak perlu Playwright — cukup requests + BeautifulSoup.

Kolom yang didapat:
  xg_per_match, xga_per_match  (overall)
  xg_home_pm, xga_home_pm      (home venue split)
  xg_away_pm, xga_away_pm      (away venue split)
  matches_played
"""

import logging
import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_URL = "https://www.thestatsdontlie.com"
_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}

# ESPN league name → URL slug di thestatsdontlie.com
# Format: (region, country, league-slug)
LEAGUE_URL_MAP: dict[str, tuple[str, str, str]] = {
    # ── England ──────────────────────────────────────────────────────────────
    "Premier League":           ("uk-ireland", "england", "premier-league"),
    "Championship":             ("uk-ireland", "england", "championship"),
    "League One":               ("uk-ireland", "england", "league-1"),
    "League Two":               ("uk-ireland", "england", "league-2"),
    # ── Scotland ──────────────────────────────────────────────────────────────
    "Scottish Premiership":     ("uk-ireland", "scotland", "premiership"),
    "Scottish Championship":    ("uk-ireland", "scotland", "championship"),
    # ── Spain ─────────────────────────────────────────────────────────────────
    "La Liga":                  ("europe", "spain", "la-liga"),
    "La Liga 2":                ("europe", "spain", "segunda-division"),
    # ── Italy ─────────────────────────────────────────────────────────────────
    "Serie A":                  ("europe", "italy", "serie-a"),
    "Serie B":                  ("europe", "italy", "serie-b"),
    # ── Germany ───────────────────────────────────────────────────────────────
    "Bundesliga":               ("europe", "germany", "bundesliga"),
    "2. Bundesliga":            ("europe", "germany", "2-bundesliga"),
    "3. Liga":                  ("europe", "germany", "3-liga"),
    # ── France ────────────────────────────────────────────────────────────────
    "Ligue 1":                  ("europe", "france", "ligue-1"),
    "Ligue 2":                  ("europe", "france", "ligue-2"),
    # ── Netherlands ───────────────────────────────────────────────────────────
    # Eredivisie tercover Understat — tidak perlu di TSDL
    "Eerste Divisie":           ("europe", "netherlands", "eerste-divisie"),
    # ── Portugal ──────────────────────────────────────────────────────────────
    "Primeira Liga":            ("europe", "portugal", "primeira-liga"),
    "Liga Portugal 2":          ("europe", "portugal", "liga-portugal-2"),
    # ── Turkey ────────────────────────────────────────────────────────────────
    "Süper Lig":                ("europe", "turkey", "super-lig"),
    "TFF First League":         ("europe", "turkey", "tff-1-lig"),
    # ── Belgium ───────────────────────────────────────────────────────────────
    "Pro League":               ("europe", "belgium", "pro-league"),
    "Challenger Pro League":    ("europe", "belgium", "challenger-pro-league"),
    # ── Russia ────────────────────────────────────────────────────────────────
    "Russian Premier League":   ("europe", "russia", "premier-league"),
    "Russian National League":  ("europe", "russia", "fnl"),
    # ── Greece ────────────────────────────────────────────────────────────────
    "Super League":             ("europe", "greece", "super-league"),
    # ── Austria ───────────────────────────────────────────────────────────────
    "Austrian Bundesliga":      ("europe", "austria", "bundesliga"),
    "Austrian 2. Liga":         ("europe", "austria", "2-liga"),
    # ── Switzerland ───────────────────────────────────────────────────────────
    "Swiss Super League":       ("europe", "switzerland", "super-league"),
    "Swiss Challenge League":   ("europe", "switzerland", "challenge-league"),
    # ── Croatia ───────────────────────────────────────────────────────────────
    # HNL: halaman TSDL ada tapi tidak embed data xG per tim (hanya standings)

    # ── Poland ────────────────────────────────────────────────────────────────
    "Ekstraklasa":              ("europe", "poland", "ekstraklasa"),
    "I Liga":                   ("europe", "poland", "i-liga"),
    # ── Czech Republic ────────────────────────────────────────────────────────
    "Fortuna Liga":             ("europe", "czech-republic", "1-liga"),
    "Czech FNL":                ("europe", "czech-republic", "fnl"),
    # ── Romania ───────────────────────────────────────────────────────────────
    "Romanian Superliga":       ("europe", "romania", "liga-i"),
    "Liga II":                  ("europe", "romania", "liga-ii"),
    # ── Serbia ────────────────────────────────────────────────────────────────
    # SuperLiga (Serbia): tidak ada di TSDL
    # ── Denmark ───────────────────────────────────────────────────────────────
    "Danish Superliga":         ("europe", "denmark", "superliga"),
    "Danish 1st Division":      ("europe", "denmark", "1st-division"),
    # ── Sweden ────────────────────────────────────────────────────────────────
    "Allsvenskan":              ("europe", "sweden", "allsvenskan"),
    "Superettan":               ("europe", "sweden", "superettan"),
    # ── Norway ────────────────────────────────────────────────────────────────
    "Eliteserien":              ("europe", "norway", "eliteserien"),
    "Norwegian 1st Division":   ("europe", "norway", "obos-ligaen"),
    # ── Ukraine ───────────────────────────────────────────────────────────────
    "Ukrainian Premier League": ("europe", "ukraine", "premier-league"),
    # ── Israel ────────────────────────────────────────────────────────────────
    # xG per tim tervalidasi 2026-07 (14/14 tim, 0.91-2.19). TSDL taruh di europe.
    "Israeli Premier League":   ("europe", "israel", "ligat-haal"),
    # ── Brazil ────────────────────────────────────────────────────────────────
    "Brasileirão Série A":      ("n-s-america", "brazil", "serie-a"),
    "Brasileirão Série B":      ("n-s-america", "brazil", "serie-b"),
    # ── Argentina ─────────────────────────────────────────────────────────────
    "Liga Profesional":         ("n-s-america", "argentina", "primera-division"),
    "Primera Nacional":         ("n-s-america", "argentina", "primera-nacional"),
    # ── USA ───────────────────────────────────────────────────────────────────
    "MLS":                      ("n-s-america", "usa", "mls"),
    # ── Mexico ────────────────────────────────────────────────────────────────
    "Liga MX":                  ("n-s-america", "mexico", "liga-mx"),
    # ── Colombia ──────────────────────────────────────────────────────────────
    "Liga BetPlay":             ("n-s-america", "colombia", "primera-a"),
    # ── Chile ─────────────────────────────────────────────────────────────────
    "Chilean Primera División": ("n-s-america", "chile", "primera-division"),
    # ── Uruguay ───────────────────────────────────────────────────────────────
    "Uruguayan Primera":        ("n-s-america", "uruguay", "liga-auf-uruguaya"),
    # ── Peru ──────────────────────────────────────────────────────────────────
    "Liga 1 Peru":              ("n-s-america", "peru", "liga-1"),
    # ── Ecuador ───────────────────────────────────────────────────────────────
    "LigaPro Ecuador":          ("n-s-america", "ecuador", "serie-a"),
    # ── Venezuela ─────────────────────────────────────────────────────────────
    # xG per tim tervalidasi 2026-07 (14/14 tim, 0.83-1.49). Sistem punya fixture
    # (Tier B) tapi xG kosong dari Sofascore → TSDL isi.
    "Venezuelan Primera División": ("n-s-america", "venezuela", "liga-futve"),
    # ── Saudi Arabia ──────────────────────────────────────────────────────────
    "Saudi Pro League":         ("rest-of-the-world", "saudi-arabia", "pro-league"),
    # ── Japan ─────────────────────────────────────────────────────────────────
    "J1 League":                ("rest-of-the-world", "japan", "j1-league"),
    "J2 League":                ("rest-of-the-world", "japan", "j2-league"),
    # ── China ─────────────────────────────────────────────────────────────────
    "Chinese Super League":     ("rest-of-the-world", "china", "super-league"),
    # ── South Korea ───────────────────────────────────────────────────────────
    # K League 1: halaman ada tapi tanpa tab xG per tim
    # ── Australia ─────────────────────────────────────────────────────────────
    "A-League Men":             ("rest-of-the-world", "australia", "a-league"),
    # ── India ─────────────────────────────────────────────────────────────────
    "ISL":                      ("rest-of-the-world", "india", "super-league"),
    # ── Indonesia ─────────────────────────────────────────────────────────────
    # Liga 1: halaman ada tapi tanpa tab xG per tim
    # ── Thailand ──────────────────────────────────────────────────────────────
    "Thai League 1":            ("rest-of-the-world", "thailand", "thai-league-1"),
    # ── Malaysia ──────────────────────────────────────────────────────────────
    # Malaysian Super League: halaman ada tapi tanpa tab xG per tim
    # ── Singapore ─────────────────────────────────────────────────────────────
    # Singaporean Premier League: halaman ada tapi tanpa tab xG per tim (validasi 2026-07)
    # ── Egypt ─────────────────────────────────────────────────────────────────
    "Egyptian Premier League":  ("rest-of-the-world", "egypt", "premier-league"),
    # ── Morocco ───────────────────────────────────────────────────────────────
    "Botola Pro":               ("rest-of-the-world", "morocco", "botola-pro"),
    # ── Qatar ─────────────────────────────────────────────────────────────────
    "Qatar Stars League":       ("rest-of-the-world", "qatar", "stars-league"),
    # ── Iran ──────────────────────────────────────────────────────────────────
    # Persian Gulf Pro League: halaman ada tapi tanpa tab xG per tim
}


def _build_url(league: str) -> str | None:
    entry = LEAGUE_URL_MAP.get(league)
    if not entry:
        return None
    region, country, slug = entry
    return f"{BASE_URL}/football/{region}/{country}/{slug}/xg/"


def _get_gsheet_urls(league_url: str) -> tuple[str | None, str | None]:
    """
    Fetch halaman TSDL, ekstrak dua iframe Google Sheets pubhtml URL:
    (xg_for_url, xga_url)

    Mendukung dua layout:
    1. Tab layout  — iframe ada di dalam div.tab-pane[aria-labelledby='fusion-tab-xgfor/xgagainst']
    2. Tabless     — iframe langsung di halaman tanpa tab (e.g. HNL, Liga 1, K League)
                    urutan: iframe pertama = xG For, kedua = xGA (difilter by height > 200)
    """
    try:
        r = requests.get(league_url, headers=_HEADERS, timeout=15)
        if r.status_code == 404 and league_url.endswith("/xg/"):
            # Coba base URL tanpa /xg/ subpage
            base = league_url[:-4]  # strip "/xg/"
            r = requests.get(base, headers=_HEADERS, timeout=15)
        r.raise_for_status()
    except Exception as e:
        logger.error("TSDL: gagal fetch %s: %s", league_url, e)
        return None, None

    soup = BeautifulSoup(r.text, "html.parser")

    # Peta id nav-tab → teks label ("xG For"/"xG Against"). Markup 2026: id tab
    # di-hash (fusion-tab-8b500dde...) — substring 'xgfor' di aria-labelledby tak
    # lagi jalan; teks link nav-nya yang tetap semantik.
    tab_text_by_id: dict[str, str] = {}
    for a in soup.find_all("a"):
        aid = a.get("id", "")
        if aid.startswith("fusion-tab-"):
            tab_text_by_id[aid] = a.get_text(strip=True).lower().replace(" ", "").replace("-", "")

    # Layout 1: tab-pane dengan aria-labelledby
    xg_for_url, xga_url = None, None
    for tab in soup.find_all("div", class_="tab-pane"):
        label = tab.get("aria-labelledby", "")
        iframe = tab.find("iframe")
        if not iframe:
            continue
        src = iframe.get("data-orig-src") or iframe.get("src", "")
        if not src or "spreadsheets" not in src:
            continue
        # Cocokkan via teks nav (markup baru) ATAU substring id (markup lama)
        text = tab_text_by_id.get(label, "")
        if "xgfor" in text or "xgfor" in label or "xg-for" in label:
            xg_for_url = src
        elif "xgagainst" in text or "xgagainst" in label or "xg-against" in label:
            xga_url = src

    if xg_for_url:
        return xg_for_url, xga_url

    # Layout 2: iframes langsung di halaman tanpa tab
    # Catatan markup 2026: height attr kini placeholder lazyload kecil (100-150px)
    # → filter height>200 lama membuang SEMUA iframe. Filter dipertahankan sebagai
    # preferensi (skip widget kecil bila ada yang besar), tapi bila hasilnya <2,
    # fallback ke semua iframe spreadsheets berurutan.
    all_sheets, tall_sheets = [], []
    for iframe in soup.find_all("iframe"):
        src = iframe.get("data-orig-src") or iframe.get("src", "")
        if not src or "spreadsheets" not in src:
            continue
        all_sheets.append(src)
        try:
            h = int(iframe.get("height", 0))
        except (ValueError, TypeError):
            h = 999
        if h > 200 or h == 0:
            tall_sheets.append(src)

    sheet_iframes = tall_sheets if len(tall_sheets) >= 2 else all_sheets
    if len(sheet_iframes) >= 2:
        return sheet_iframes[0], sheet_iframes[1]
    if len(sheet_iframes) == 1:
        return sheet_iframes[0], None

    return None, None


def _parse_gsheet(url: str) -> dict[str, dict]:
    """
    Fetch Google Sheets pubhtml dan parse tabel.
    Return dict: team_name → {home_g, home_xg, away_g, away_xg, overall_g, overall_xg}

    Struktur kolom per row:
      [row, empty, home_team, G, S/C, TxG, xG, empty,
             away_team, G, S/C, TxG, xG, empty,
             overall_team, G, S/C, TxG, xG, empty]

    Tiap section (Home/Away/Overall) diurutkan BERBEDA — parse independen per kolom.
    """
    try:
        r = requests.get(url, headers=_HEADERS, timeout=15)
        r.raise_for_status()
    except Exception as e:
        logger.error("TSDL: gagal fetch gsheet %s: %s", url, e)
        return {}

    soup = BeautifulSoup(r.text, "html.parser")

    _SKIP = {"Home", "Away", "Overall", "G", "S", "C", "TxG", "xG", "TxGA", "xGA", ""}

    def _f(val: str) -> float | None:
        try:
            return round(float(val), 3)
        except (ValueError, TypeError):
            return None

    def _i(val: str) -> int | None:
        try:
            return int(val)
        except (ValueError, TypeError):
            return None

    # Section layout: (team_col, g_col, xg_col, section_name)
    SECTIONS = [
        (2,  3,  6,  "home"),
        (8,  9,  12, "away"),
        (14, 15, 18, "overall"),
    ]

    results: dict[str, dict] = {}

    for row in soup.find_all("tr"):
        cells = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
        if len(cells) < 19:
            continue

        for team_col, g_col, xg_col, section in SECTIONS:
            team = cells[team_col] if len(cells) > team_col else ""
            if not team or team in _SKIP:
                continue
            if team not in results:
                results[team] = {}
            results[team][f"{section}_g"]  = _i(cells[g_col])
            results[team][f"{section}_xg"] = _f(cells[xg_col])

    return results


def scrape_xg_stats(league: str) -> list[dict]:
    """
    Scrape xG + xGA per tim untuk satu liga dari thestatsdontlie.com.
    Return list of dict dengan field TeamStats:
      team_name, league, season, matches_played,
      xg_per_match, xga_per_match,
      xg_home_pm, xga_home_pm, xg_away_pm, xga_away_pm
    Return [] jika liga tidak tersedia atau scrape gagal.
    """
    url = _build_url(league)
    if not url:
        logger.warning("TSDL: league '%s' tidak ada di LEAGUE_URL_MAP", league)
        return []

    logger.info("TSDL: scraping %s → %s", league, url)

    xg_for_url, xga_url = _get_gsheet_urls(url)
    if not xg_for_url:
        logger.error("TSDL: iframe xG For tidak ditemukan untuk %s", league)
        return []

    xg_data  = _parse_gsheet(xg_for_url)
    xga_data = _parse_gsheet(xga_url) if xga_url else {}

    # Gabungkan semua team names
    all_teams = set(xg_data.keys()) | set(xga_data.keys())
    results = []

    n_zero_mp = 0
    for team in all_teams:
        xg  = xg_data.get(team, {})
        xga = xga_data.get(team, {})

        overall_g = xg.get("overall_g") or xga.get("overall_g")

        # Sheet baru di-reset ke musim berikut → mp=0 dgn xG=0.0 (BUKAN None).
        # Writer downstream hanya skip None → 0.0 akan menimpa/menolkan stats.
        # Skip baris tanpa match sama sekali.
        if not overall_g:
            n_zero_mp += 1
            continue

        results.append({
            "team_name":      team,
            "league":         league,
            "season":         "2025/26",
            "matches_played": overall_g,
            # Overall xG
            "xg_per_match":   xg.get("overall_xg"),
            "xga_per_match":  xga.get("overall_xg"),
            # Venue splits
            "xg_home_pm":     xg.get("home_xg"),
            "xga_home_pm":    xga.get("home_xg"),
            "xg_away_pm":     xg.get("away_xg"),
            "xga_away_pm":    xga.get("away_xg"),
        })

    if n_zero_mp:
        logger.warning("TSDL: %s — %d tim di-skip (mp=0, sheet kemungkinan baru reset musim)",
                       league, n_zero_mp)
    logger.info("TSDL: %d tim untuk %s", len(results), league)
    return results
