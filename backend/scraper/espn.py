import re
import time
import logging
import json
from datetime import datetime, date, timedelta, timezone, UTC
from pathlib import Path
from zoneinfo import ZoneInfo

_WIB = ZoneInfo("Asia/Jakarta")

logger = logging.getLogger(__name__)

BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer"
STANDINGS_URL = "https://site.api.espn.com/apis/v2/sports/soccer"

# Normalisasi nama liga: alias → canonical name yang disimpan ke DB.
# Gunakan saat ESPN API atau user mengirim nama yang berbeda dari canonical.
_LEAGUE_CANONICAL = {
    "Japanese J.League": "J1 League",
}

# ESPN league slugs
LEAGUES = {
    # England
    "Premier League": "eng.1",
    "Championship":   "eng.2",
    "League One":     "eng.3",
    "League Two":     "eng.4",
    "FA Cup":         "eng.fa",
    "Carabao Cup":    "eng.league_cup",
    # Spain
    "La Liga":        "esp.1",
    "La Liga 2":      "esp.2",
    "Copa del Rey":   "esp.copa_del_rey",
    # Italy
    "Serie A":        "ita.1",
    "Serie B":        "ita.2",
    "Coppa Italia":   "ita.coppa_italia",
    # Germany
    "Bundesliga":     "ger.1",
    "2. Bundesliga":  "ger.2",
    "3. Liga":        "ger.3",
    "DFB-Pokal":      "ger.dfb_pokal",
    # France
    "Ligue 1":        "fra.1",
    "Ligue 2":        "fra.2",
    "Coupe de France":"fra.coupe_de_france",
    # Netherlands
    "Eredivisie":           "ned.1",
    "Eerste Divisie":       "ned.2",
    "KNVB Cup":             "ned.cup",
    # Portugal
    "Primeira Liga":        "por.1",
    "Liga Portugal 2":      "por.2",
    "Taça de Portugal":     "por.taca.portugal",
    # Turkey
    "Süper Lig":            "tur.1",
    "TFF First League":     "tur.2",
    "Turkish Cup":          "tur.cup",
    # Scotland
    "Scottish Premiership": "sco.1",
    "Scottish Championship":"sco.2",
    "Scottish Cup":         "sco.tennents",
    "Scottish League Cup":  "sco.cis",
    # Belgium
    "Pro League":           "bel.1",
    "Challenger Pro League":"bel.2",
    "Belgian Cup":          "bel.cup",
    # Russia
    "Russian Premier League":   "rus.1",
    "Russian National League":  "rus.2",
    "Russian Cup":              "rus.cup",
    # Greece
    "Super League":             "gre.1",
    "Super League 2":           "gre.2",
    "Greek Cup":                "gre.cup",
    # Austria
    "Austrian Bundesliga":      "aut.1",
    "Austrian 2. Liga":         "aut.2",
    "ÖFB Cup":                  "aut.cup",
    # Switzerland
    "Swiss Super League":       "sui.1",
    "Swiss Challenge League":   "sui.2",
    "Swiss Cup":                "sui.cup",
    # Croatia
    "HNL":                      "cro.1",
    "Croatian 1. NL":           "cro.2",
    "Croatian Cup":             "cro.cup",
    # Brazil
    "Brasileirão Série A":  "bra.1",
    "Brasileirão Série B":  "bra.2",
    "Copa do Brasil":       "bra.copa_do_brazil",   # ESPN pakai ejaan "brazil"
    # Argentina
    "Liga Profesional":     "arg.1",
    "Primera Nacional":     "arg.2",
    "Copa Argentina":       "arg.copa",
    # USA
    "MLS":                  "usa.1",
    "USL Championship":     "usa.usl.1",
    "US Open Cup":          "usa.open",
    # Mexico
    "Liga MX":              "mex.1",
    "Liga de Expansión MX": "mex.2",
    # Japan
    "J1 League":            "jpn.1",
    "J2 League":            "jpn.2",
    "Emperor's Cup":        "jpn.emp_cup",
    # South Korea
    "K League 1":           "kor.1",
    "K League 2":           "kor.2",
    "Korean FA Cup":        "kor.fa_cup",
    # Saudi Arabia
    "Saudi Pro League":     "ksa.1",
    "Saudi First Division": "ksa.2",
    "King's Cup":           "ksa.kings.cup",
    # Scandinavia — Denmark
    "Danish Superliga":     "den.1",
    "Danish 1st Division":  "den.2",
    "Danish Cup":           "den.cup",
    # Scandinavia — Sweden
    "Allsvenskan":          "swe.1",
    "Superettan":           "swe.2",
    "Swedish Cup":          "swe.cup",
    # Scandinavia — Norway
    "Eliteserien":          "nor.1",
    "Norwegian 1st Division": "nor.2",
    "Norwegian Cup":        "nor.cup",
    # Eastern Europe — Poland
    "Ekstraklasa":          "pol.1",
    "I Liga":               "pol.2",
    "Polish Cup":           "pol.cup",
    # Eastern Europe — Czech Republic
    "Fortuna Liga":         "cze.1",
    "Czech FNL":            "cze.2",
    "Czech Cup":            "cze.cup",
    # Eastern Europe — Romania
    "Romanian Superliga":   "rou.1",
    "Liga II":              "rou.2",
    "Romanian Cup":         "rou.cup",
    # Eastern Europe — Serbia
    "SuperLiga":            "srb.1",
    "Serbian First League": "srb.2",
    "Serbian Cup":          "srb.cup",
    # Middle East — UAE
    "Arabian Gulf League":  "uae.1",
    "UAE First Division":   "uae.2",
    "UAE League Cup":       "uae.cup",
    # Middle East — Qatar
    "Qatar Stars League":   "qat.1",
    "Qatar League 2":       "qat.2",
    "Amir Cup":             "qat.cup",
    # Middle East — Iran
    "Persian Gulf Pro League": "irn.1",
    "Azadegan League":      "irn.2",
    "Hazfi Cup":            "irn.cup",
    # China
    "Chinese Super League": "chn.1",
    "China League One":     "chn.2",
    "China League Two":     "chn.3",
    "Chinese FA Cup":       "chn.fa_cup",
    # Australia
    "A-League Men":         "aus.1",
    "Australia Cup":        "aus.cup",
    # India
    "ISL":                  "ind.1",
    "I-League":             "ind.2",
    # Thailand
    "Thai League 1":        "tha.1",
    "Thai League 2":        "tha.2",
    "Thai League 3":        "tha.3",
    "Thai League Cup":      "tha.cup",
    # South America — Colombia
    "Liga BetPlay":         "col.1",
    "Colombian Primera B":  "col.2",
    "Copa Colombia":        "col.copa",
    # South America — Chile
    "Chilean Primera División": "chi.1",
    "Chilean Primera B":    "chi.1.promotion.relegation",
    "Copa Chile":           "chi.copa_chi",
    # South America — Uruguay
    "Uruguayan Primera":    "uru.1",
    "Uruguayan Segunda":    "uru.2",
    "Copa Uruguay":         "uru.cup",
    # South America — Peru
    "Liga 1 Peru":          "per.1",
    "Liga 2 Peru":          "per.2",
    # Africa — Egypt
    "Egyptian Premier League": "egy.1",
    "Egypt Cup":            "egy.cup",
    # Africa — Morocco
    "Botola Pro":           "mar.1",
    "Botola Pro 2":         "mar.2",
    "Throne Cup":           "mar.cup",
    # Indonesia
    "Liga 1":         "idn.1",
    # Asia
    "Japanese J.League":          "jpn.1",
    "Chinese Super League":       "chn.1",
    "Indian Super League":        "ind.1",
    "Indian I-League":            "ind.2",
    "Australian A-League Men":    "aus.1",
    "Thai League 1":              "tha.1",
    "Israeli Premier League":     "isr.1",
    "Saudi Pro League":           "ksa.1",   # sau.1 MATI (400) — ksa.1 yang valid
    "Malaysian Super League":     "mys.1",
    "Singaporean Premier League": "sgp.1",
    # Russia
    "Russian Premier League":     "rus.1",
    # AFC
    "AFC Champions League Elite": "afc.champions",
    # North America — USA
    "MLS":                        "usa.1",
    "U.S. Open Cup":              "usa.open",
    # North America — Mexico
    "Mexican Liga BBVA MX":       "mex.1",
    "Mexican Liga de Expansión MX": "mex.2",
    # Central America & Caribbean
    "Costa Rican Primera Division":  "crc.1",
    "Salvadoran Primera Division":   "slv.1",
    "Jamaican Premier League":       "jam.1",
    # CONCACAF
    "Concacaf Champions Cup":     "concacaf.champions",
    "Concacaf League":            "concacaf.league",
    # South America
    "Argentine Liga Profesional de Fútbol": "arg.1",
    "Argentine Nacional B":                 "arg.2",
    "Brazilian Serie A":                    "bra.1",
    "Brazilian Serie B":                    "bra.2",
    "Chilean Primera División":             "chi.1",
    "Colombian Primera A":                  "col.1",
    "Peruvian Liga 1":                      "per.1",
    "Liga AUF Uruguaya":                    "uru.1",
    "Venezuelan Primera División":          "ven.1",
    "LigaPro Ecuador":                      "ecu.1",
    "Bolivian Liga Profesional":            "bol.1",
    "Paraguayan Primera División":          "par.1",
    # CONMEBOL
    "CONMEBOL Libertadores":    "conmebol.libertadores",
    "CONMEBOL Sudamericana":    "conmebol.sudamericana",
    # UEFA Club Competitions
    "Champions League": "uefa.champions",
    "Europa League":    "uefa.europa",
    "Conference League":"uefa.europa.conf",
}

# ── Whitelist refresh: liga ber-tier data + semua cup (takeout 2026-07-17) ────
# Tier A = WhoScored xG (ws_*), Tier B = Sofascore stats (sc_*), Tier C = TSDL xG
# (data-driven dari kolom TeamStats, sama dgn _get_league_tier di routes.py).
# /scrape/espn/all & /scrape/espn/standings/all meng-iterate REFRESH_LEAGUES
# (= TIERED_LEAGUES + semua cup) — yang di-takeout: divisi 2/3 tanpa data tier
# dan 6 liga stats-tanpa-xG (Liga 1 idn, Malaysia, Singapura, I-League, Iran,
# Primera Nacional). Cup DIPERTAHANKAN (revisi user): fixture cup dibutuhkan,
# prediksi cup pakai stats liga induk by design. LEAGUES dict TETAP UTUH:
# scrape manual per-liga, UI, dan data historis liga lain tidak terpengaruh.
# Nama = nama kanonik yang dipakai TeamStats — alias dict lain utk slug sama
# (mis. "Japanese J.League"→jpn.1) sengaja TIDAK ikut: dulu alias ganda bikin
# 1 slug ke-scrape 2× per refresh dan fixture pecah ke dua label liga.
# Compatibility re-export. Both this leaf scraper module and the typed catalog
# interface read the same declarative registry, so existing imports retain the
# historical list-of-names shape without creating a core↔scraper dependency.
_TIER_A_CATALOG_PATH = Path(__file__).resolve().parents[1] / "tier_a_leagues.json"
with _TIER_A_CATALOG_PATH.open(encoding="utf-8") as _tier_a_catalog_file:
    _TIER_A_CATALOG_RECORDS = json.load(_tier_a_catalog_file)
TIER_A_LEAGUES = [record["name"] for record in _TIER_A_CATALOG_RECORDS]
TIER_B_LEAGUES = [
    # Tier B — Sofascore stats (33)
    "Liga Profesional", "A-League Men", "Austrian Bundesliga",
    "Brasileirão Série B", "Chilean Primera División", "Chinese Super League",
    "Liga BetPlay", "HNL", "Fortuna Liga", "Danish Superliga",
    "LigaPro Ecuador", "Egyptian Premier League", "La Liga 2", "Ligue 2",
    "Super League", "ISL", "Israeli Premier League", "Serie B", "J1 League",
    "K League 1", "Eerste Divisie", "Eliteserien", "Liga 1 Peru",
    "Ekstraklasa", "Qatar Stars League", "Romanian Superliga",
    "Saudi Pro League", "SuperLiga", "Swiss Super League", "Allsvenskan",
    "Thai League 1", "Arabian Gulf League", "Venezuelan Primera División",
    # Promosi 2026-07-20: venue-xG + var_goals lengkap dari agregat match-stats
    # Sofascore (18/18 tim, 72 match-stats ber-xG). Sempat ke-takeout 07-17 karena
    # klasifikasi saat itu memakai xg_per_match (TSDL/overall) yang NULL —
    # blind-spot yang sama dgn Uruguayan Primera.
    "Liga 1",
]
TIER_C_LEAGUES = [
    # Tier C — TSDL xG only (1)
    "Uruguayan Primera",
]
TIERED_LEAGUES = TIER_A_LEAGUES + TIER_B_LEAGUES + TIER_C_LEAGUES

# Kompetisi cup/knockout — tidak punya standings tradisional
CUP_LEAGUES = {
    "FA Cup", "Carabao Cup",
    "Copa del Rey",
    "DFB-Pokal",
    "Coupe de France",
    "KNVB Cup",
    "Taça de Portugal",
    "Turkish Cup",
    "Scottish Cup", "Scottish League Cup",
    "Belgian Cup",
    "Russian Cup", "Greek Cup", "ÖFB Cup", "Swiss Cup", "Croatian Cup",
    "Coppa Italia",
    "Copa do Brasil", "Copa Argentina", "US Open Cup",
    "Emperor's Cup", "Korean FA Cup", "King's Cup",
    "Danish Cup", "Swedish Cup", "Norwegian Cup",
    "Polish Cup", "Czech Cup", "Romanian Cup", "Serbian Cup",
    "UAE League Cup", "Amir Cup", "Hazfi Cup",
    "Chinese FA Cup",
    "Australia Cup",
    "Thai League Cup",
    "Copa Colombia", "Copa Chile", "Copa Uruguay",
    "Egypt Cup", "Throne Cup",
    "Champions League", "Europa League", "Conference League",
    "CONMEBOL Libertadores", "CONMEBOL Sudamericana",
    "AFC Champions League Elite",
    # CONCACAF cups
    "U.S. Open Cup", "Concacaf Champions Cup", "Concacaf League",
}

# ── Slug ESPN yang MATI (HTTP 400) — diverifikasi 2026-08-05 ─────────────────
# Bukan error transient dan bukan efek migrasi curl_cffi: 400 muncul dengan
# maupun tanpa parameter `dates`, dan konsisten di kedua edge Akamai. Artinya
# ESPN memang tak melayani slug ini (sebagian negaranya tak ada sama sekali di
# daftar resmi `sports.core.api.espn.com/v2/sports/soccer/leagues`).
#
# Di-skip di HULU supaya `/scrape/espn/all` tak menembaknya ~2-3× per liga tiap
# run. Entry-nya TIDAK dihapus dari LEAGUES: menyimpannya merekam bahwa liga itu
# MEMANG diinginkan, sehingga kalau ESPN menyajikannya lagi tinggal dicabut dari
# set ini — sedangkan menghapus dari LEAGUES membuat niat itu hilang tanpa jejak.
#
# Sudah DIPERBAIKI (jangan dimasukkan lagi ke sini): sau.1→ksa.1, usa.usl→
# usa.usl.1, por.taça→por.taca.portugal, ksa.cup→ksa.kings.cup, sco.cup→
# sco.tennents, sco.league_cup→sco.cis, bra.copa_do_brasil→bra.copa_do_brazil,
# col.cup→col.copa, chl.*→chi.*.
#
# Cara audit ulang: probe semua slug LEAGUES+NT_COMPETITIONS ke /scoreboard;
# yang != 200 adalah kandidat. Daftar resmi ESPN berguna untuk mencari pengganti,
# TAPI bukan otoritas kelayakan — beberapa slug (mis. idn.1) tak ada di daftar
# itu namun endpoint-nya tetap 200.
_ESPN_DEAD_SLUGS = {
    "aus.cup",                    # Australia Cup
    "aut.cup",                    # ÖFB Cup
    "bel.2",                      # Challenger Pro League
    "bel.cup",                    # Belgian Cup
    "chn.2",                      # China League One
    "chn.3",                      # China League Two
    "chn.fa_cup",                 # Chinese FA Cup
    "cro.1",                      # HNL
    "cro.2",                      # Croatian 1. NL
    "cro.cup",                    # Croatian Cup
    "cze.2",                      # Czech FNL
    "cze.cup",                    # Czech Cup
    "den.cup",                    # Danish Cup
    "egy.1",                      # Egyptian Premier League
    "egy.cup",                    # Egypt Cup
    "ger.3",                      # 3. Liga
    "gre.2",                      # Super League 2
    "gre.cup",                    # Greek Cup
    "irn.1",                      # Persian Gulf Pro League
    "irn.2",                      # Azadegan League
    "irn.cup",                    # Hazfi Cup
    "jpn.2",                      # J2 League
    "jpn.emp_cup",                # Emperor's Cup
    "kor.1",                      # K League 1
    "kor.2",                      # K League 2
    "kor.fa_cup",                 # Korean FA Cup
    "ksa.2",                      # Saudi First Division
    "mar.1",                      # Botola Pro
    "mar.2",                      # Botola Pro 2
    "mar.cup",                    # Throne Cup
    "nor.cup",                    # Norwegian Cup
    "pol.1",                      # Ekstraklasa
    "pol.2",                      # I Liga
    "pol.cup",                    # Polish Cup
    "por.2",                      # Liga Portugal 2
    "qat.1",                      # Qatar Stars League
    "qat.2",                      # Qatar League 2
    "qat.cup",                    # Amir Cup
    "rou.2",                      # Liga II
    "rou.cup",                    # Romanian Cup
    "rus.2",                      # Russian National League
    "rus.cup",                    # Russian Cup
    "srb.1",                      # SuperLiga
    "srb.2",                      # Serbian First League
    "srb.cup",                    # Serbian Cup
    "sui.cup",                    # Swiss Cup
    "swe.cup",                    # Swedish Cup
    "tha.2",                      # Thai League 2
    "tha.3",                      # Thai League 3
    "tha.cup",                    # Thai League Cup
    "tur.cup",                    # Turkish Cup
    "uae.1",                      # Arabian Gulf League
    "uae.2",                      # UAE First Division
    "uae.cup",                    # UAE League Cup
    "uru.cup",                    # Copa Uruguay
}

# ── Daftar liga yang di-refresh /scrape/espn/all (lihat komentar TIERED_LEAGUES) ──
# = liga ber-tier + SEMUA cup di LEAGUES. "U.S. Open Cup" di-skip (alias slug
# usa.open — kanonik "US Open Cup", nama dgn match terbanyak di DB).
# Cup ber-slug MATI disaring di sini (bukan cuma di-skip saat runtime): daftar ini
# adalah "apa yang kita refresh", jadi mencantumkan cup yang PASTI 400 membuatnya
# berbohong tentang cakupan. Liga TIER yang slug-nya mati SENGAJA dibiarkan — tier
# adalah klasifikasi KUALITAS DATA, bukan ketersediaan scrape; mengeluarkannya akan
# mencampur dua hal berbeda dan menghapus jejak bahwa liga itu memang diinginkan.
REFRESH_LEAGUES = TIERED_LEAGUES + [
    n for n in LEAGUES
    if n in CUP_LEAGUES and n != "U.S. Open Cup"
    and LEAGUES[n] not in _ESPN_DEAD_SLUGS
]

# Pengelompokan per negara (untuk UI)
LEAGUES_BY_COUNTRY = {
    "England":     ["Premier League", "Championship", "League One", "League Two", "FA Cup", "Carabao Cup"],
    "Spain":       ["La Liga", "La Liga 2", "Copa del Rey"],
    "Italy":       ["Serie A", "Serie B", "Coppa Italia"],
    "Germany":     ["Bundesliga", "2. Bundesliga", "3. Liga", "DFB-Pokal"],
    "France":      ["Ligue 1", "Ligue 2", "Coupe de France"],
    "Netherlands": ["Eredivisie", "Eerste Divisie", "KNVB Cup"],
    "Portugal":    ["Primeira Liga", "Liga Portugal 2", "Taça de Portugal"],
    "Turkey":      ["Süper Lig", "TFF First League", "Turkish Cup"],
    "Scotland":    ["Scottish Premiership", "Scottish Championship", "Scottish Cup", "Scottish League Cup"],
    "Belgium":     ["Pro League", "Challenger Pro League", "Belgian Cup"],
    "Russia":      ["Russian Premier League", "Russian National League", "Russian Cup"],
    "Greece":      ["Super League", "Super League 2", "Greek Cup"],
    "Austria":     ["Austrian Bundesliga", "Austrian 2. Liga", "ÖFB Cup"],
    "Switzerland": ["Swiss Super League", "Swiss Challenge League", "Swiss Cup"],
    "Croatia":       ["HNL", "Croatian 1. NL", "Croatian Cup"],
    "Denmark":       ["Danish Superliga", "Danish 1st Division", "Danish Cup"],
    "Sweden":        ["Allsvenskan", "Superettan", "Swedish Cup"],
    "Norway":        ["Eliteserien", "Norwegian 1st Division", "Norwegian Cup"],
    "Poland":        ["Ekstraklasa", "I Liga", "Polish Cup"],
    "Czech Republic":["Fortuna Liga", "Czech FNL", "Czech Cup"],
    "Romania":       ["Romanian Superliga", "Liga II", "Romanian Cup"],
    "Serbia":        ["SuperLiga", "Serbian First League", "Serbian Cup"],
    "UAE":           ["Arabian Gulf League", "UAE First Division", "UAE League Cup"],
    "Qatar":         ["Qatar Stars League", "Qatar League 2", "Amir Cup"],
    "Iran":          ["Persian Gulf Pro League", "Azadegan League", "Hazfi Cup"],
    "China":         ["Chinese Super League", "China League One", "China League Two", "Chinese FA Cup"],
    "Australia":     ["A-League Men", "Australia Cup"],
    "India":         ["ISL", "I-League"],
    "Thailand":      ["Thai League 1", "Thai League 2", "Thai League 3", "Thai League Cup"],
    "Brazil":        ["Brasileirão Série A", "Brasileirão Série B", "Copa do Brasil"],
    "Argentina":     ["Liga Profesional", "Primera Nacional", "Copa Argentina"],
    "Colombia":      ["Liga BetPlay", "Colombian Primera B", "Copa Colombia"],
    "Chile":         ["Chilean Primera División", "Chilean Primera B", "Copa Chile"],
    "Uruguay":       ["Uruguayan Primera", "Uruguayan Segunda", "Copa Uruguay"],
    "Peru":          ["Liga 1 Peru", "Liga 2 Peru"],
    "USA":           ["MLS", "USL Championship", "US Open Cup"],
    "Mexico":        ["Liga MX", "Liga de Expansión MX"],
    "Japan":         ["J1 League", "J2 League", "Emperor's Cup"],
    "South Korea":   ["K League 1", "K League 2", "Korean FA Cup"],
    "Saudi Arabia":  ["Saudi Pro League", "Saudi First Division", "King's Cup"],
    "Egypt":         ["Egyptian Premier League", "Egypt Cup"],
    "Morocco":       ["Botola Pro", "Botola Pro 2", "Throne Cup"],
    "Indonesia":     ["Liga 1", "Liga 2"],
    "UEFA":          ["Champions League", "Europa League", "Conference League"],
    # International
    "International": [
        "FIFA World Cup",
        "UEFA WC Qualifiers",
        "CONMEBOL WC Qualifiers",
        "CONCACAF WC Qualifiers",
        "AFC WC Qualifiers",
        "CAF WC Qualifiers",
        "UEFA Nations League",
        "CONCACAF Nations League",
        "FIFA Friendlies",
        "Copa America",
        "EURO",
        "Africa Cup of Nations",
        "AFC Asian Cup",
    ],
}

# Kompetisi timnas — dipakai untuk fixture scraping + stats computation
NT_COMPETITIONS: dict[str, str] = {
    "FIFA World Cup":           "fifa.world",
    "UEFA WC Qualifiers":       "fifa.worldq.uefa",
    "CONMEBOL WC Qualifiers":   "fifa.worldq.conmebol",
    "CONCACAF WC Qualifiers":   "fifa.worldq.concacaf",
    "AFC WC Qualifiers":        "fifa.worldq.afc",
    "CAF WC Qualifiers":        "fifa.worldq.caf",
    "UEFA Nations League":      "uefa.nations",
    "CONCACAF Nations League":  "concacaf.nations.league",
    "FIFA Friendlies":          "fifa.friendly",
    "Copa America":             "conmebol.america",
    "EURO":                     "uefa.euro",
    "Africa Cup of Nations":    "caf.nations",
    "AFC Asian Cup":            "afc.asian.cup",
}


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

REQUEST_DELAY = 0.5

# Connect timeout sengaja pendek: SYN yang di-drop NAT VM harus gagal cepat lalu
# di-retry, bukan menggantung 30 detik. Read timeout tetap longgar.
_CONNECT_TIMEOUT = 5
_READ_TIMEOUT = 30

# TLS impersonation — WAJIB sejak 2026-08-05. ESPN di belakang Akamai, dan Akamai
# mem-fingerprint TLS/HTTP2 stack, BUKAN header: `requests`/urllib3 dibalas
# `403 AkamaiGHost "Access Denied"` (body ber-Reference # + errors.edgesuite.net)
# di SETIAP request yang koneksinya berhasil, sementara curl_cffi impersonate
# chrome124 dengan URL & header yang SAMA PERSIS dibalas 200 + JSON valid.
# Diuji per-edge Akamai (184.86.250.18 & 23.50.232.192): dua-duanya menolak
# `requests` → bukan node rusak, melainkan kebijakan. Ganti UA/header tak menolong
# karena yang dibaca bukan header. Pola & alasan sama persis dengan migrasi
# Sofascore ke `sofascore_http.py`.
_IMPERSONATE = "chrome124"

# Retry di level aplikasi karena curl_cffi tak punya adapter Retry ala urllib3.
# Tetap dibutuhkan: jaringan VM ini men-drop SYN ke CDN luar (~50-60% ke edge ESPN,
# terukur 3/5 gagal), jadi kegagalan koneksi itu NORMAL dan harus di-retry, bukan
# ditafsirkan sebagai "ESPN mati".
_MAX_ATTEMPTS = 4
_RETRY_BACKOFF = 1.0          # 0s, 1s, 2s, 4s
_RETRY_STATUS = (429, 500, 502, 503, 504)


class _Retryable(Exception):
    """Status yang layak dicoba lagi (5xx/429) — dibedakan dari 4xx permanen."""


def _make_session():
    """Session curl_cffi ber-keep-alive + TLS impersonation Chrome.

    Keep-alive tetap penting terlepas dari impersonation: tanpa session tiap `_get`
    membuka TCP baru dan di jaringan lossy ini SYN sering hilang → satu scrape penuh
    (~161 liga × 3 endpoint) menghabiskan puluhan menit di connect yang gagal.
    Terukur di mesin ini: 12 request tanpa session = 7 sukses / 63,5 detik;
    dengan session = 12 sukses / 1,7 detik.
    """
    from curl_cffi.requests import Session
    sess = Session()
    sess.headers.update(HEADERS)
    return sess


_SESSION = _make_session()


def _get(url: str, params: dict | None = None) -> dict | None:
    last = None
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            resp = _SESSION.get(
                url, params=params, impersonate=_IMPERSONATE,
                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT),
            )
            if resp.status_code == 403:
                # JANGAN retry: 403 di sini = Akamai menolak fingerprint kita, dan
                # menembak ulang dengan fingerprint yang sama hanya memperparah.
                # Kalau ini muncul lagi, artinya impersonation sudah tak cukup —
                # naikkan versi `_IMPERSONATE`, bukan tambah retry.
                logger.error(
                    f"ESPN 403 (Akamai menolak TLS fingerprint) [{url}] — "
                    f"impersonate={_IMPERSONATE} sudah tak cukup, perlu versi lebih baru"
                )
                return None
            if resp.status_code in _RETRY_STATUS:
                last = f"HTTP {resp.status_code}"
                raise _Retryable(last)
            if 400 <= resp.status_code < 500:
                # 4xx SELAIN yang di _RETRY_STATUS = permanen (mis. 400 slug tak
                # dikenal ESPN). Menembak ulang tak akan mengubah jawabannya, dan
                # backoff 0+1+2+4 detik × puluhan slug mati membakar menit-menit
                # percuma di `/scrape/espn/all` — terukur ~8 detik per slug mati.
                logger.error(f"ESPN {resp.status_code} (permanen, tak di-retry) [{url}]")
                return None
            resp.raise_for_status()
            time.sleep(REQUEST_DELAY)
            return resp.json()
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            if attempt < _MAX_ATTEMPTS:
                time.sleep(_RETRY_BACKOFF * (2 ** (attempt - 1)))
                continue
    logger.error(f"ESPN request failed [{url}] setelah {_MAX_ATTEMPTS} percobaan: {last}")
    return None


# ─── Fixtures ─────────────────────────────────────────────────────────────────

def scrape_fixtures(league_name: str, days_ahead: int = 45) -> list[dict]:
    """
    Ambil upcoming fixtures dari ESPN untuk satu liga atau kompetisi timnas.

    `days_ahead` 14 → 45 (2026-08-01). Window lama memotong jadwal di tengah
    pekan kompetisi: Russian Premier League punya 17 fixture di DB sementara
    ESPN sanggup mengembalikan 63 (terukur, fungsi ini, hanya window yang beda).
    Melebarkan window TIDAK menambah jumlah request — tetap satu GET per liga,
    hanya rentang `?dates=` yang beda, dan `limit=500` masih jauh dari terisi.

    Batasnya 45 dan bukan 60+ karena fixture jauh ke depan sering dijadwal
    ulang, sementara belum ada jalur yang memperbarui `match_date` yang bergeser
    — dan menulis ulang kolom itu mengubah semantik PIT prediksi serta window
    form, jadi bukan perubahan sepele.
    """
    slug = LEAGUES.get(league_name) or NT_COMPETITIONS.get(league_name)
    if not slug:
        logger.error(f"League '{league_name}' tidak ditemukan")
        return []
    if slug in _ESPN_DEAD_SLUGS:
        # Slug terverifikasi 400 permanen — skip di hulu, jangan bakar request.
        logger.info(f"ESPN: '{league_name}' ({slug}) tak dilayani ESPN — skip")
        return []


    today = date.today()
    end = today + timedelta(days=days_ahead)
    date_range = f"{today.strftime('%Y%m%d')}-{end.strftime('%Y%m%d')}"

    data = _get(f"{BASE_URL}/{slug}/scoreboard", params={"dates": date_range, "limit": 500})
    if not data:
        return []

    results = []
    for event in data.get("events", []):
        parsed = _parse_event(event, league_name)
        if parsed:
            results.append(parsed)

    logger.info(f"ESPN: {len(results)} fixtures dari {league_name}")
    return results


def scrape_past_results(league_name: str, days_back: int = 30) -> list[dict]:
    """
    Ambil hasil pertandingan yang sudah selesai.
    """
    slug = LEAGUES.get(league_name) or NT_COMPETITIONS.get(league_name)
    if not slug:
        return []
    if slug in _ESPN_DEAD_SLUGS:
        # Slug terverifikasi 400 permanen — skip di hulu, jangan bakar request.
        logger.info(f"ESPN: '{league_name}' ({slug}) tak dilayani ESPN — skip")
        return []


    today = date.today()
    start = today - timedelta(days=days_back)
    date_range = f"{start.strftime('%Y%m%d')}-{today.strftime('%Y%m%d')}"

    data = _get(f"{BASE_URL}/{slug}/scoreboard", params={"dates": date_range, "limit": 500})
    if not data:
        return []

    results = []
    for event in data.get("events", []):
        parsed = _parse_event(event, league_name)
        if parsed and parsed["status"] == "finished":
            results.append(parsed)

    logger.info(f"ESPN: {len(results)} past results dari {league_name}")
    return results


def scrape_nt_team_stats(competition_name: str, days_back: int = 365) -> dict[str, dict]:
    """
    Hitung rata-rata goals per match untuk semua timnas dalam satu kompetisi.
    Dipakai sebagai pengganti xG (tidak tersedia untuk timnas).

    Returns:
        {team_display_name: {
            "avg_goals_for": float, "avg_goals_against": float,
            "gf_home_pm": float, "ga_home_pm": float,
            "gf_away_pm": float, "ga_away_pm": float,
            "matches_played": int, "form": str
        }}
    """
    slug = NT_COMPETITIONS.get(competition_name)
    if not slug:
        logger.error(f"NT competition '{competition_name}' tidak ditemukan")
        return {}

    today = date.today()
    start = today - timedelta(days=days_back)
    date_range = f"{start.strftime('%Y%m%d')}-{today.strftime('%Y%m%d')}"

    data = _get(f"{BASE_URL}/{slug}/scoreboard", params={"dates": date_range, "limit": 200})
    if not data:
        return {}

    # Akumulasi hasil per tim
    team_data: dict[str, list[dict]] = {}

    for event in data.get("events", []):
        comp = event.get("competitions", [{}])[0]
        status_name = comp.get("status", {}).get("type", {}).get("name", "")
        if "FINAL" not in status_name.upper() and "FULL_TIME" not in status_name.upper():
            continue

        teams = comp.get("competitors", [])
        if len(teams) < 2:
            continue

        for t in teams:
            team_name = t.get("team", {}).get("displayName", "")
            if not team_name:
                continue
            try:
                gf = int(t.get("score") or 0)
            except (TypeError, ValueError):
                continue
            opp = next((x for x in teams if x != t), {})
            try:
                ga = int(opp.get("score") or 0)
            except (TypeError, ValueError):
                continue
            is_home = t.get("homeAway") == "home"
            result_char = "W" if gf > ga else ("D" if gf == ga else "L")

            team_data.setdefault(team_name, []).append({
                "gf": gf, "ga": ga,
                "is_home": is_home,
                "result": result_char,
            })

    stats: dict[str, dict] = {}
    for team, matches in team_data.items():
        if not matches:
            continue
        total = len(matches)
        avg_gf = round(sum(m["gf"] for m in matches) / total, 2)
        avg_ga = round(sum(m["ga"] for m in matches) / total, 2)
        form = "".join(m["result"] for m in matches[-5:])

        home_m = [m for m in matches if m["is_home"]]
        away_m = [m for m in matches if not m["is_home"]]

        stats[team] = {
            "avg_goals_for":     avg_gf,
            "avg_goals_against": avg_ga,
            "matches_played":    total,
            "form":              form,
            "gf_home_pm": round(sum(m["gf"] for m in home_m) / len(home_m), 2) if home_m else avg_gf,
            "ga_home_pm": round(sum(m["ga"] for m in home_m) / len(home_m), 2) if home_m else avg_ga,
            "gf_away_pm": round(sum(m["gf"] for m in away_m) / len(away_m), 2) if away_m else avg_gf,
            "ga_away_pm": round(sum(m["ga"] for m in away_m) / len(away_m), 2) if away_m else avg_ga,
        }

    logger.info(f"NT stats computed: {len(stats)} tim dari {competition_name} ({total} matches scanned)")
    return stats


# ─── Standings ────────────────────────────────────────────────────────────────

def scrape_standings(league_name: str) -> list[dict]:
    """
    Ambil klasemen liga dari ESPN.
    """
    league_name = _LEAGUE_CANONICAL.get(league_name, league_name)
    slug = LEAGUES.get(league_name)
    if not slug:
        return []
    if slug in _ESPN_DEAD_SLUGS:
        # Slug terverifikasi 400 permanen — skip di hulu, jangan bakar request.
        logger.info(f"ESPN: '{league_name}' ({slug}) tak dilayani ESPN — skip")
        return []


    data = _get(f"{STANDINGS_URL}/{slug}/standings")
    if not data:
        return []

    # Kumpulkan entries dari SEMUA children groups (beberapa liga punya 2+ grup)
    # Tiap child bisa punya nama grup (e.g. "Group East"/"Group West" di J1 League)
    grouped_entries: list[tuple[str | None, dict]] = []
    children = data.get("children", [])
    if children:
        for child in children:
            gname = child.get("name") or None
            for entry in child.get("standings", {}).get("entries", []):
                grouped_entries.append((gname, entry))
    else:
        for entry in data.get("standings", {}).get("entries", []):
            grouped_entries.append((None, entry))

    results = []
    for group_name, entry in grouped_entries:
        team = entry.get("team", {})
        stats = {s["name"]: s.get("value") for s in entry.get("stats", [])}

        results.append({
            "league": league_name,
            "league_id": slug,
            "season": _current_season(league_name),
            "team_name": team.get("displayName", ""),
            "espn_team_id": team.get("id"),
            "group_name": group_name,
            "position": int(stats.get("rank") or 0),
            "matches_played": int(stats.get("gamesPlayed") or 0),
            "wins": int(stats.get("wins") or 0),
            "draws": int(stats.get("ties") or 0),
            "losses": int(stats.get("losses") or 0),
            "goals_for": int(stats.get("pointsFor") or 0),
            "goals_against": int(stats.get("pointsAgainst") or 0),
            "goal_difference": int(stats.get("pointDifferential") or 0),
            "points": int(stats.get("points") or 0),
        })

    logger.info(f"ESPN: {len(results)} standings dari {league_name}")
    return results


# ─── Team Recent Form ──────────────────────────────────────────────────────────

def scrape_team_recent(league_name: str, team_name: str, days_back: int = 60) -> list[dict]:
    """
    Ambil hasil terbaru tim tertentu dari ESPN.
    """
    past = scrape_past_results(league_name, days_back=days_back)
    return [
        m for m in past
        if m["home_team"] == team_name or m["away_team"] == team_name
    ]


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _parse_event(event: dict, league_name: str) -> dict | None:
    league_name = _LEAGUE_CANONICAL.get(league_name, league_name)
    comp = event.get("competitions", [{}])[0]
    competitors = comp.get("competitors", [])

    home = next((t for t in competitors if t.get("homeAway") == "home"), None)
    away = next((t for t in competitors if t.get("homeAway") == "away"), None)

    if not home or not away:
        return None

    home_name = home.get("team", {}).get("displayName", "")
    away_name = away.get("team", {}).get("displayName", "")

    if not home_name or not away_name:
        return None

    date_str = event.get("date", "")
    match_date = _parse_iso(date_str)

    # `state == "post"` HANYA berarti "jendela waktunya sudah lewat" — di dalamnya ada
    # STATUS_FINAL, STATUS_POSTPONED, STATUS_CANCELED, STATUS_ABANDONED, STATUS_FORFEIT.
    # Versi lama memetakan semuanya jadi `finished` lalu ikut menulis skor, sehingga laga
    # DITUNDA tersimpan sebagai hasil 0-0 sungguhan (terukur 2026-08-05: 12 baris, 7 di
    # antaranya satu matchday Venezuela). Kerusakannya bukan cuma tampilan: 0-0 palsu itu
    # ikut dihitung `form_calculator`, MLE `dc_ratings`, streak, dan H2H sebagai imbang.
    #
    # Penentu `finished` adalah flag `completed`, BUKAN daftar nama status — daftar nama
    # yang harus diingat manusia adalah kelas bug yang sama dengan `_XGA_LEAGUES`.
    # Kosakata status mengikuti yang SUDAH dipakai jalur Sofascore (`_STATUS_MAP`):
    # scheduled | live | finished | postponed | cancelled. Dua scraper untuk hal yang
    # sama harus memakai satu kosakata.
    _st_type = comp.get("status", {}).get("type", {}) or {}
    status_state = _st_type.get("state", "")
    _completed = bool(_st_type.get("completed"))
    _st_name = str(_st_type.get("name") or _st_type.get("description") or "").upper()

    if status_state == "post":
        if _completed:
            status = "finished"
        elif "POSTPONE" in _st_name or "DELAY" in _st_name:
            status = "postponed"
        else:
            # CANCELED/ABANDONED/FORFEIT/SUSPENDED — dan status baru yang belum kita
            # kenal. Default-nya SENGAJA bukan `finished`: laga tanpa `completed` tak
            # boleh masuk korpus sebagai hasil, jadi arah gagalnya aman.
            status = "cancelled"
    else:
        status = "scheduled"

    home_score = None
    away_score = None
    if _completed:
        # Skor HANYA ditulis saat benar-benar selesai. Laga ditunda/batal mengembalikan
        # score "0" dari ESPN — menuliskannya melahirkan hasil 0-0 yang tak pernah terjadi.
        try:
            home_score = int(home.get("score", 0))
            away_score = int(away.get("score", 0))
        except (ValueError, TypeError):
            pass

    return {
        "espn_id": str(event.get("id", "")),
        "home_team": home_name,
        "away_team": away_name,
        "home_team_espn_id": home.get("team", {}).get("id"),
        "away_team_espn_id": away.get("team", {}).get("id"),
        "match_date": match_date,
        "league": league_name,
        "league_id": LEAGUES.get(league_name, ""),
        "season": _current_season(league_name),
        "status": status,
        "home_score": home_score,
        "away_score": away_score,
    }


def _parse_iso(date_str: str) -> datetime | None:
    if not date_str:
        return None
    try:
        utc_dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        return utc_dt.astimezone(_WIB).replace(tzinfo=None)
    except ValueError:
        return None


_CALENDAR_YEAR_LEAGUES = {
    # Indonesia
    "Liga 1",
    # Scandinavia
    "Eliteserien", "Allsvenskan",
    # South America (semua pakai kalender tahun)
    "Argentine Liga Profesional de Fútbol", "Argentine Nacional B",
    "Liga Profesional",        # nama kanonik arg.1 (dipakai TIERED_LEAGUES)
    "Brazilian Serie A", "Brazilian Serie B",
    "Brasileirão Série B",   # nama display Sofascore
    "Copa Argentina",
    "Chilean Primera División", "Colombian Primera A", "Colombian Primera B",
    "Liga BetPlay",            # nama kanonik col.1 (dipakai TIERED_LEAGUES)
    "Peruvian Liga 1", "Liga 1 Peru",
    "Liga AUF Uruguaya", "Uruguayan Primera",
    "Venezuelan Primera División", "LigaPro Ecuador",
    "Bolivian Liga Profesional", "Paraguayan Primera División",
    # Asia (calendar year)
    "Japanese J.League", "J1 League", "Chinese Super League",
    "K League 1", "Thai League 1", "Malaysian Super League",
    "Singaporean Premier League",
    "I-League", "Indian I-League", "Indian Super League",
    # North & Central America (calendar year)
    "Mexican Liga BBVA MX", "Mexican Liga de Expansión MX",
    "Costa Rican Primera Division", "Salvadoran Primera Division",
    "Jamaican Premier League", "Concacaf League",
} | {
    record["name"]
    for record in _TIER_A_CATALOG_RECORDS
    if record["season_mode"] == "calendar"
}


def _current_season(league_name: str = "") -> str:
    now = datetime.utcnow()
    # Beberapa liga pakai kalender tahun (bukan split musim Eropa)
    if league_name in _CALENDAR_YEAR_LEAGUES:
        return str(now.year)
    if now.month >= 7:
        return f"{now.year}-{now.year + 1}"
    return f"{now.year - 1}-{now.year}"


def canonical_season(league_name: str = "") -> str:
    """Season key kanonik untuk satu liga — SATU sumber kebenaran.

    Dipakai semua writer TeamStats agar season string konsisten lintas sumber
    (Understat/FotMob/Sofascore/TSDL) → upsert by (team, league, season) tidak
    pecah jadi baris ganda. Format: liga Eropa "YYYY-YYYY", liga kalender "YYYY".
    """
    return _current_season(league_name)


def _parse_season_start_year(season_name: str) -> int | None:
    """Tahun-MULAI dari nama season sumber (mis. Sofascore).

    "25/26" / "Serie B 25/26" → 2025 ; "2026" / "Eliteserien 2026" → 2026.
    None bila tak ter-parse.
    """
    if not season_name:
        return None
    m = re.search(r"\b(\d{2})/(\d{2})\b", season_name)
    if m:
        y = int(m.group(1))
        return (2000 + y) if y <= 50 else (1900 + y)
    m = re.search(r"\b(20\d{2}|19\d{2})\b", season_name)
    if m:
        return int(m.group(1))
    return None


def canonical_season_from_name(league_name: str, season_name: str) -> str | None:
    """Konversi nama season SUMBER → format canonical DB, hormati kalender/Eropa.

    Beda dari canonical_season() yang selalu musim BERJALAN (dari tanggal hari
    ini): fungsi ini memetakan season DATA yang sebenarnya di-scrape. Perlu
    karena season-detect scraper bisa memilih musim LALU saat musim berjalan
    belum kickoff (mis. Serie B 25/26 saat 26/27 belum mulai) — blind-stamp
    canonical_season() akan melabeli data musim-lalu itu sebagai musim berjalan
    → baris ganda "bohong" (mp musim penuh di label musim yg 0 game).

    Format identik canonical_season (Eropa "YYYY-YYYY", kalender "YYYY") supaya
    tetap merge dgn sumber lain (Understat/TSDL). None bila nama tak ter-parse.
    """
    y = _parse_season_start_year(season_name)
    if y is None:
        return None
    if league_name in _CALENDAR_YEAR_LEAGUES:
        return str(y)
    return f"{y}-{y + 1}"


def season_date_bounds(season: str) -> tuple[datetime, datetime]:
    """Window tanggal (start, end) untuk satu canonical season string.

    - Liga Eropa "YYYY-YYYY" → 1 Jul tahun-1 s/d 30 Jun tahun-2.
    - Liga kalender "YYYY"    → 1 Jan s/d 31 Des tahun itu.
    Dipakai untuk memfilter Match per musim saat agregasi (mis. compute-xg)
    agar tidak mencampur dua musim.
    """
    if "-" in season:
        y1, y2 = season.split("-")
        return datetime(int(y1), 7, 1), datetime(int(y2), 6, 30, 23, 59, 59)
    y = int(season)
    return datetime(y, 1, 1), datetime(y, 12, 31, 23, 59, 59)
