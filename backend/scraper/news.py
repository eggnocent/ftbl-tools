"""Berita pra-match untuk context brief (Opsi A peta BB×AI).

Dua sumber, keduanya HTTP murni (tanpa Playwright):
  1. Google News RSS per-TIM (primer) — kaya & berbahasa lokal (probe 2026-07-31:
     "Palmeiras" when:7d → 100 item pt-BR ber-timestamp).
  2. ESPN league news (sekunder) — feed per-LIGA, disaring mention nama tim;
     coverage timpang (arg.2 terbukti basi: artikel terbaru 2025) → pelengkap saja.

KONTRAK PIT (jangan dilonggarkan): hanya artikel ber-timestamp yang lolos, dan
hanya yang terbit SEBELUM kickoff. `match_date` disimpan WIB-naive sementara
timestamp berita UTC → kickoff dikonversi ke UTC (−7 jam) sebelum dibandingkan.
Kelas bug zona-waktu ini sudah pernah menggigit (bucket ET di refresh ESPN).
"""

from __future__ import annotations

import logging
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests

from backend.scraper.espn import BASE_URL as _ESPN_BASE
from backend.scraper.espn import LEAGUES as _ESPN_LEAGUES
from backend.scraper.espn import NT_COMPETITIONS as _ESPN_NT

logger = logging.getLogger(__name__)

_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
_TIMEOUT = 15
_WIB_UTC_OFFSET_H = 7          # match_date = WIB-naive; berita = UTC
_MAX_PER_TEAM = 12

# Lokal Google News per liga — best-effort untuk coverage bahasa lokal; sisanya
# jatuh ke en-US. Kunci = substring nama liga (bukan nama persis) supaya varian
# nama tidak bikin drift (pelajaran _XGA_LEAGUES: daftar nama persis = hutang).
_LOCALE_HINTS: list[tuple[str, tuple[str, str, str]]] = [
    ("brasileir", ("pt-BR", "BR", "BR:pt-419")),
    ("liga profesional", ("es-419", "AR", "AR:es-419")),
    ("primera nacional", ("es-419", "AR", "AR:es-419")),
    ("paraguay", ("es-419", "PY", "PY:es-419")),
    ("uruguay", ("es-419", "UY", "UY:es-419")),
    ("chile", ("es-419", "CL", "CL:es-419")),
    ("colombia", ("es-419", "CO", "CO:es-419")),
    ("betplay", ("es-419", "CO", "CO:es-419")),
    ("mex", ("es-419", "MX", "MX:es-419")),
    ("la liga", ("es-ES", "ES", "ES:es")),
    ("liga 1", ("id", "ID", "ID:id")),
    ("liga 2", ("id", "ID", "ID:id")),
    ("serie a", ("it", "IT", "IT:it")),
    ("serie b", ("it", "IT", "IT:it")),
    ("bundesliga", ("de", "DE", "DE:de")),
    ("ligue", ("fr", "FR", "FR:fr")),
    ("eredivisie", ("nl", "NL", "NL:nl")),
]
_DEFAULT_LOCALE = ("en-US", "US", "US:en")

# Kata kunci olahraga per bahasa, DITAMBAHKAN ke query. Bukti perlunya (probe
# 2026-07-31, Paraguay): '"Libertad" when:7d' → 4/5 artikel noise "libertad de
# expresión" (kata umum Spanyol); '"Libertad" fútbol when:7d' → 57 item semuanya
# bola. Nama tim ambigu tanpa kata kunci = fetch penuh sampah → LLM benar abstain
# tapi liga itu tak akan pernah dapat brief.
_SPORT_WORD = {"pt": "futebol", "es": "fútbol", "id": "sepak bola", "it": "calcio",
               "de": "Fußball", "fr": "football", "nl": "voetbal", "en": "football"}


def _locale_for(league: str | None) -> tuple[str, str, str]:
    lg = (league or "").lower()
    for key, loc in _LOCALE_HINTS:
        if key in lg:
            return loc
    return _DEFAULT_LOCALE


def _kickoff_utc(match_date_wib_naive: datetime) -> datetime:
    """WIB-naive → UTC-naive. Semua perbandingan PIT modul ini di ruang UTC-naive."""
    return match_date_wib_naive - timedelta(hours=_WIB_UTC_OFFSET_H)


def _parse_pub(value) -> datetime | None:
    """RFC822 (RSS) atau ISO (ESPN) → UTC-naive. Tanpa timestamp = tak lolos PIT."""
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s or "")
                   if not unicodedata.combining(c)).lower()


def _pit_filter(articles: list[dict], kickoff_utc: datetime, days_back: int) -> list[dict]:
    """Terbit < kickoff DAN ≥ kickoff − days_back. Artikel tanpa tanggal DIBUANG."""
    floor = kickoff_utc - timedelta(days=days_back)
    out = []
    for a in articles:
        pub = a.get("published")
        if pub is None or not (floor <= pub < kickoff_utc):
            continue
        out.append(a)
    out.sort(key=lambda a: a["published"], reverse=True)
    return out


# Artikel SEO tipster: "X vs Y Prediction, Betting Tips & Odds", "Bet Builder Tip",
# "Pronósticos…". Terukur 16,5% dari 814 judul di 43 match / 22 liga.
#
# Dibuang di HULU, bukan diserahkan ke LLM, karena dua alasan berbeda:
# (1) isinya PREDIKSI PIHAK LAIN — memasukkannya ke prompt model kita berarti
#     menganchor prediksi kita ke tebakan tipster, kelas kesalahan yang sama dengan
#     mixed-anchor bias yang sudah ditutup untuk anchor EU;
# (2) ia jadi bahan halusinasi: judul preview tak memuat fakta apa pun, tapi
#     kehadirannya membuat model merasa punya "artikel tentang laga ini" lalu
#     mengisi detail dari pengetahuan parametriknya (terukur: schema tanpa field
#     `src` mengarang cedera pemain di 3/3 run dari kumpulan judul yang nol
#     menyebut pemain itu).
# Aman untuk desain judul-saja: preview yang memuat team news pun tak bisa dipanen
# dari judulnya. Kalau nanti body artikel ikut diambil, tinjau ulang filter ini.
_TIPSTER_RE = re.compile(
    r"\b(prediction|predictions|betting tips?|bet builder|"
    r"tips? (&|and) odds|picks?\b|how to watch|where to watch|live stream|"
    r"acca|accumulator|pronosticos?|pronósticos?|pronostics?|prognose|apuestas|"
    r"expert analysis|preview,? how)\b", re.I)


def _drop_tipster(articles: list[dict]) -> list[dict]:
    return [a for a in articles if not _TIPSTER_RE.search(a.get("title") or "")]


def _dedup(articles: list[dict]) -> list[dict]:
    seen, out = set(), []
    for a in articles:
        key = _strip_accents(a.get("title") or "")[:80]
        if key and key not in seen:
            seen.add(key)
            out.append(a)
    return out


def fetch_google_news(team: str, league: str | None = None,
                      days_back: int = 7) -> list[dict]:
    hl, gl, ceid = _locale_for(league)
    sport = _SPORT_WORD.get(hl.split("-")[0], "football")
    q = quote(f'"{team}" {sport} when:{days_back}d')
    url = f"https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={quote(ceid)}"
    try:
        r = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except Exception as e:
        logger.warning(f"[News] Google RSS gagal utk '{team}': {type(e).__name__}: {e}")
        return []
    out = []
    for item in root.findall(".//item"):
        out.append({
            "title": (item.findtext("title") or "").strip(),
            "source": (item.findtext("source") or "").strip() or "google-news",
            "published": _parse_pub(item.findtext("pubDate")),
            "url": (item.findtext("link") or "").strip(),
        })
    return out


def fetch_espn_league_news(league: str, home: str, away: str) -> list[dict]:
    slug = _ESPN_LEAGUES.get(league) or _ESPN_NT.get(league)
    if not slug:
        return []
    try:
        r = requests.get(f"{_ESPN_BASE}/{slug}/news", params={"limit": 50},
                         headers=_HEADERS, timeout=_TIMEOUT)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.warning(f"[News] ESPN news gagal utk '{league}': {type(e).__name__}: {e}")
        return []
    h, a = _strip_accents(home), _strip_accents(away)
    out = []
    for art in data.get("articles") or []:
        text = _strip_accents(f"{art.get('headline','')} {art.get('description','')}")
        if h not in text and a not in text:
            continue
        out.append({
            "title": (art.get("headline") or "").strip(),
            "source": "espn",
            "published": _parse_pub(art.get("published")),
            "url": ((art.get("links") or {}).get("web") or {}).get("href", ""),
        })
    return out


def fetch_match_news(home: str, away: str, league: str | None,
                     kickoff_wib_naive: datetime, days_back: int = 7) -> dict:
    """Berita per-sisi utk satu match, PIT-filtered & deduped & capped.

    Return: {"home": [...], "away": [...], "kickoff_utc": iso, "days_back": n}
    Tiap artikel: {title, source, published(datetime UTC-naive), url}.
    """
    ko_utc = _kickoff_utc(kickoff_wib_naive)
    espn = fetch_espn_league_news(league, home, away) if league else []

    dropped = [0]

    def _side(team: str) -> list[dict]:
        arts = fetch_google_news(team, league, days_back)
        team_n = _strip_accents(team)
        arts += [e for e in espn if team_n in _strip_accents(e["title"])]
        pit = _dedup(_pit_filter(arts, ko_utc, days_back))
        clean = _drop_tipster(pit)
        dropped[0] += len(pit) - len(clean)
        return clean[:_MAX_PER_TEAM]

    home_arts, away_arts = _side(home), _side(away)
    logger.info(f"[News] {home} vs {away}: {len(home_arts)}/{len(away_arts)} artikel "
                f"lolos PIT (window {days_back}d < KO), {dropped[0]} SEO tipster dibuang")
    return {"home": home_arts, "away": away_arts, "tipster_dropped": dropped[0],
            "kickoff_utc": ko_utc.isoformat(), "days_back": days_back}
