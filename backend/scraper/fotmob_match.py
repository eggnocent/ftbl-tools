"""
FotMob match scraper — fallback lineup + team-form saat Sofascore lineup ke-flag.

Dua tahap:
  1. resolve_match_id(home, away, date)  — HTTP ke apigw.fotmob.com/searchapi/suggest
     (TERBUKA, tanpa x-mas signing) → matchId via fuzzy nama + cek tanggal. Ringan.
  2. scrape_match(match_id)              — plain HTTP curl_cffi GET /match/{id} →
     parse __NEXT_DATA__ (SSR inline, sudah ada di byte pertama — TANPA browser;
     /api/matchDetails XHR di-sign/404 jadi jangan dikejar). Fallback Playwright
     hanya bila HTML tak ber-__NEXT_DATA__ (mis. bot challenge — belum pernah terjadi).
     Ambil content.lineup (formasi+XI) + matchFacts.teamForm (5-terakhir per tim).

Catatan:
- lineup bisa "predicted" (jauh dari KO) atau "confirmed" (~1 jam sebelum). Dua-duanya
  berguna sbg fallback.
- content.h2h sering kosong utk NT (belum pernah ketemu) → kita pakai teamForm
  (form per tim) utk isi home_form/away_form, BUKAN h2h-meetings.
- Output di-selaraskan dgn format sofascore._parse_lineups + scrape_h2h.
"""
import asyncio
import json
import logging
import re
from datetime import datetime

import requests

from backend.scraper.team_alias import search_terms, team_fuzzy

logger = logging.getLogger(__name__)

_SUGGEST = "https://apigw.fotmob.com/searchapi/suggest"
_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0",
            "Origin": "https://www.fotmob.com"}
_UA = _HEADERS["User-Agent"]


def _fold(s: str) -> str:
    """Buang diakritik: 'Peñarol' → 'Penarol'."""
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def _ffuzzy(a: str, b: str) -> float:
    """team_fuzzy yang tahan-aksen. FotMob sering menulis nama TANPA diakritik
    ('Club Atletico Penarol') sementara ESPN pakai aksen ('Peñarol') → substring
    boost tak kena dan skor anjlok 0.92→0.43 (fixture Peñarol–Cerro Largo total
    1.43, meleset dari ambang 1.5 padahal fixture-nya BENAR)."""
    return max(team_fuzzy(a, b), team_fuzzy(_fold(a), _fold(b)))


def resolve_fotmob_team_ids_via_fixture(
    home: str, away: str, match_date: datetime | None = None
) -> dict | None:
    """Resolve KEDUA fotmob team-id dari satu fixture via `matchSuggest`.

    Jalur DETERMINISTIK dan lebih kuat dari tebak-nama: payload matchSuggest berisi
    homeTeamId+awayTeamId+matchDate, jadi kita validasi pakai LAWAN + TANGGAL yang
    sudah kita tahu dari fixture sendiri — bukan cuma kemiripan nama. Ini juga lolos
    kasus di mana teamSuggest cuma memunculkan tim wanita (mis. 'BK Häcken' → hanya
    (W); 'Häcken AIK' di matchSuggest → Häcken(8428) v AIK(8349)).

    Return {home_team_id, away_team_id, match_id, league, score, swapped} atau None.
    """
    opts, seen = [], set()
    for term in search_terms(home, away):
        try:
            r = requests.get(_SUGGEST, params={"term": term, "lang": "en"},
                             headers=_HEADERS, timeout=15)
            if r.status_code != 200:
                continue
            for grp in r.json().get("matchSuggest", []):
                for o in grp.get("options", []):
                    pl = o.get("payload", {}) or {}
                    oid = pl.get("id")
                    if oid and oid not in seen:
                        seen.add(oid)
                        opts.append(pl)
        except Exception:
            continue
    # Tanggal TIDAK memfilter kandidat: untuk mengambil TEAM-ID, pertandingan mana pun
    # antara dua tim ini memberi id yang sama (leg kandang/tandang sama saja). Tanggal
    # hanya menentukan apakah MATCH-ID boleh dipakai — dikembalikan sbg `date_ok`.
    # Dulu date-mismatch mem-`continue` → fixture BENAR ikut terbuang saat tanggal DB
    # kita placeholder (mis. Albion–Danubio: DB 2026-07-27 01:00 vs FotMob 2026-08-01).
    best = None  # (rank, score, payload, swapped, date_ok)
    for pl in opts:
        h, a = pl.get("homeName", ""), pl.get("awayName", "")
        if not (pl.get("homeTeamId") and pl.get("awayTeamId")):
            continue
        date_ok = False
        if match_date and pl.get("matchDate"):
            try:
                md = datetime.fromisoformat(pl["matchDate"].replace("Z", "+00:00")).replace(tzinfo=None)
                date_ok = abs((md - match_date).days) <= 2
            except Exception:
                date_ok = False
        normal = _ffuzzy(home, h) + _ffuzzy(away, a)
        swap = _ffuzzy(home, a) + _ffuzzy(away, h)
        sc, sw = (swap, True) if swap > normal else (normal, False)
        rank = sc + (0.5 if date_ok else 0.0)  # fixture bertanggal cocok selalu menang
        if best is None or rank > best[0]:
            best = (rank, sc, pl, sw, date_ok)
    # Ambang 1.5 = rata-rata 0.75/sisi; DUA nama harus cocok.
    if best and best[1] >= 1.5:
        _, sc, pl, sw, date_ok = best
        hid = str(pl["awayTeamId"] if sw else pl["homeTeamId"])
        aid = str(pl["homeTeamId"] if sw else pl["awayTeamId"])
        logger.info(f"[FotMob] resolve team-ids via fixture '{home} vs {away}' → "
                    f"home={hid} away={aid} (match={pl.get('id')}, score={sc:.2f}, "
                    f"swap={sw}, date_ok={date_ok})")
        return {"home_team_id": hid, "away_team_id": aid,
                "match_id": str(pl.get("id")), "date_ok": date_ok,
                "league": pl.get("leagueName"), "score": sc, "swapped": sw}
    return None


def resolve_fotmob_team_id(name: str, league_hint: str | None = None) -> dict | None:
    """Resolve FotMob team-id dari NAMA via search suggest (`teamSuggest`, HTTP no-sign).

    Dipakai auto-heal TEAM_MAPPING_REQUIRED agar match-detail tetap FotMob-only
    (tanpa fallback Sofascore). Return {team_id, name, league, score} atau None.
    Coba nama asli + varian ascii-fold + first-word (buang suffix 'Fodbold'/'FC').

    PENTING — filter varian tim: FotMob menyimpan tim WANITA/YOUTH/RESERVE dengan
    nama nyaris identik ("BK Häcken (W)" skor 0.92 vs "BK Häcken"). Tanpa filter,
    mapping salah ter-persist AUTO_VERIFIED → discovery match SELAMANYA gagal
    (fixtures tim wanita tak pernah cocok). Kandidat varian dibuang kecuali nama
    kita sendiri memang varian. `league_hint` dipakai sebagai TIEBREAKER (nama liga
    beda antar-provider — "Danish Superliga" vs "Superligaen" — jadi bukan syarat).
    """
    import unicodedata

    def _variant_kind(s: str) -> str | None:
        """Deteksi penanda tim non-senior-putra: wanita / youth / reserve."""
        t = f" {(s or '').lower().replace('.', ' ')} "
        if "(w)" in t or " w " in t or "women" in t or "feminin" in t or "damen" in t:
            return "women"
        for u in ("u15", "u16", "u17", "u18", "u19", "u20", "u21", "u23"):
            if f" {u} " in t or f"-{u} " in t:
                return "youth"
        if " ii " in t or t.rstrip().endswith(" ii") or " reserves " in t or " b team " in t:
            return "reserve"
        return None

    folded = "".join(c for c in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(c))

    def _variants(s: str) -> list[str]:
        """Varian struktural — TANPA daftar token klub hardcoded.
        'BK Häcken' → 'Häcken' (drop-first; FotMob simpan tim putra sbg 'Häcken'
        sementara 'BK Häcken' cuma cocok ke tim wanita), 'Sønderjyske Fodbold' →
        'Sønderjyske' (drop-last). Kata terpanjang sbg jaring terakhir."""
        w = (s or "").replace("-", " ").split()
        out = [s]
        if len(w) > 1:
            out += [" ".join(w[1:]), " ".join(w[:-1]), max(w, key=len)]
        return out

    terms, seen_terms = [], set()
    for t in _variants(name) + _variants(folded):
        t = (t or "").strip()
        if t and t.lower() not in seen_terms:
            seen_terms.add(t.lower())
            terms.append(t)
    want_variant = _variant_kind(name)
    hint_tokens = {w for w in (league_hint or "").lower().replace("-", " ").split() if len(w) > 3}
    best = None  # (rank_score, raw_score, team_id, matched_name, league)
    seen_ids: set[str] = set()
    rejected_variants: list[str] = []
    for term in terms:
        try:
            r = requests.get(_SUGGEST, params={"term": term, "lang": "en"},
                             headers=_HEADERS, timeout=15)
            if r.status_code != 200:
                continue
            for grp in r.json().get("teamSuggest", []):
                for o in grp.get("options", []):
                    pl = o.get("payload", {}) or {}
                    tid = pl.get("id")
                    if not tid or str(tid) in seen_ids:
                        continue
                    seen_ids.add(str(tid))
                    tname = (o.get("text", "").split("|")[0]).strip()
                    # Buang varian (wanita/youth/reserve) bila nama kita bukan varian
                    if _variant_kind(tname) != want_variant:
                        rejected_variants.append(tname)
                        continue
                    sc = _ffuzzy(name, tname)
                    lname = pl.get("leagueName") or ""
                    # Tiebreaker liga: token overlap ("Scottish Championship" vs
                    # "Championship") → +0.05, tak pernah menyelamatkan skor rendah.
                    lg_bonus = 0.05 if (hint_tokens and hint_tokens & {
                        w for w in lname.lower().replace("-", " ").split() if len(w) > 3}) else 0.0
                    rank = sc + lg_bonus
                    if best is None or rank > best[0]:
                        best = (rank, sc, str(tid), tname, lname)
        except Exception:
            continue
    if best and best[1] >= 0.6:
        logger.info(f"[FotMob] resolve team '{name}' → id={best[2]} '{best[3]}' "
                    f"({best[4]}, score={best[1]:.2f})")
        return {"team_id": best[2], "name": best[3], "league": best[4], "score": best[1]}
    if rejected_variants and not best:
        logger.info(f"[FotMob] team '{name}': hanya varian yang cocok, ditolak "
                    f"{rejected_variants[:3]} → tak di-map (cegah mapping salah)")
    logger.info(f"[FotMob] team tak ketemu utk '{name}' (best={best[1]:.2f})" if best
                else f"[FotMob] team tak ketemu utk '{name}' (0 teamSuggest)")
    return None


def resolve_match_id(home: str, away: str, match_date: datetime | None = None) -> tuple[int | None, bool]:
    """Cari FotMob matchId via search suggest (HTTP, no signing).
    Return (match_id, swapped) — swapped=True bila orientasi FotMob kebalik vs kita."""
    # Suggest sensitif: full multi-word name sering 0 hasil ("Canada Bosnia-Herzegovina"
    # → 0, tapi "Canada Bosnia" → 1) + nama NT beda ("United States" → 0, "USA"/"Paraguay"
    # → ketemu). search_terms() coba alias NT + away-only. Dedup by id.
    opts, seen = [], set()
    try:
        for term in search_terms(home, away):
            try:
                r = requests.get(_SUGGEST, params={"term": term, "lang": "en"},
                                 headers=_HEADERS, timeout=15)
                if r.status_code != 200:
                    continue
                for grp in r.json().get("matchSuggest", []):
                    for o in grp.get("options", []):
                        oid = o.get("payload", {}).get("id")
                        if oid and oid not in seen:
                            seen.add(oid)
                            opts.append(o)
            except Exception:
                continue
        if not opts:
            logger.info(f"[FotMob] suggest 0 hasil utk '{home} vs {away}'")
            return None, False
        best, bid, bswap, bside, bdate_ok = 0.0, None, False, 0.0, False
        for o in opts:
            pl = o.get("payload", {})
            h, a = pl.get("homeName", ""), pl.get("awayName", "")
            date_diff = None
            if match_date and pl.get("matchDate"):
                try:
                    md = datetime.fromisoformat(pl["matchDate"].replace("Z", "+00:00")).replace(tzinfo=None)
                    date_diff = abs((md - match_date).days)
                    if date_diff > 2:
                        continue
                except Exception:
                    date_diff = None
            normal = team_fuzzy(home, h) + team_fuzzy(away, a)
            swap = team_fuzzy(home, a) + team_fuzzy(away, h)
            sc = max(normal, swap)
            if sc > best:
                best, bid, bswap = sc, pl.get("id"), (swap > normal)
                bside = (max(team_fuzzy(home, a), team_fuzzy(away, h)) if swap > normal
                         else max(team_fuzzy(home, h), team_fuzzy(away, a)))
                bdate_ok = date_diff is not None and date_diff <= 1
        # Terima: skor penuh ≥1.5, ATAU satu-sisi≈sempurna + tanggal pas (alias NT)
        if bid and (best >= 1.5 or (best >= 1.3 and bside >= 0.9 and bdate_ok)):
            logger.info(f"[FotMob] resolve '{home} vs {away}' → matchId={bid} (score={best:.2f}, swap={bswap})")
            return int(bid), bswap
        logger.info(f"[FotMob] match tak ketemu utk '{home} vs {away}' (best={best:.2f})")
        return None, False
    except Exception as e:
        logger.warning(f"[FotMob] resolve error: {e}")
        return None, False


def _parse_lineup(lu: dict, swapped: bool) -> dict:
    """content.lineup FotMob → {home:{formation,starting,bench,missing,coach}, away:{...}}."""
    def _side(team: dict) -> dict:
        if not team:
            return {"formation": None, "starting": [], "bench": [], "missing": [], "coach": None}
        def _player(p):
            return {"name": p.get("name", ""), "position": p.get("role") or str(p.get("positionId", "")),
                    "number": p.get("shirtNumber"), "player_id": p.get("id")}
        return {
            "formation": team.get("formation"),
            "starting": [_player(p) for p in (team.get("starters") or [])],
            "bench": [_player(p) for p in (team.get("subs") or team.get("bench") or [])],
            # Injured/suspended: bawa player_id (p['id']) — tanpa itu ke-skip di
            # parse_fotmob_lineup (butuh fotmob_player_id). reason/expected dari
            # p['unavailability'] (type=injury/suspension). Dulu cuma name+reason
            # (field 'reason' tak ada di sumber → missing selalu 0).
            "missing": [{**_player(p),
                         "reason": (p.get("unavailability") or {}).get("type") or "",
                         "expected_return": (p.get("unavailability") or {}).get("expectedReturn")}
                        for p in (team.get("unavailable") or [])],
            "coach": team.get("coach"),
        }
    h, a = _side(lu.get("homeTeam")), _side(lu.get("awayTeam"))
    return {"home": a, "away": h} if swapped else {"home": h, "away": a}


def _featured_team(entries: list) -> str | None:
    """Tim FEATURED = yg muncul di SEMUA entry form (home/away team dari list itu).
    Lawan berubah tiap laga; tim ybs konstan → paling sering muncul."""
    from collections import Counter
    c: Counter = Counter()
    for e in entries or []:
        tt = e.get("tooltipText", {}) or {}
        for t in (tt.get("homeTeam"), tt.get("awayTeam")):
            if t:
                c[t] += 1
    return c.most_common(1)[0][0] if c else None


def _parse_teamform(tf, our_home: str, swapped: bool) -> dict:
    """matchFacts.teamForm (list[home_form, away_form]) → {home_form, away_form, events}.

    tooltipText pakai venue ASLI tiap laga → NORMALISASI: tim featured selalu jadi
    home_team (save_form_h2h asumsi featured=home; tanpa ini result kebalik +
    opponent jadi diri sendiri saat tim main tandang).
    """
    def _conv(entry: dict, featured: str | None) -> dict:
        tt = entry.get("tooltipText", {}) or {}
        ut = (tt.get("utcTime") or (entry.get("date") or {}).get("utcTime") or "")
        h, a = tt.get("homeTeam", ""), tt.get("awayTeam", "")
        hs, as_ = _int(tt.get("homeScore")), _int(tt.get("awayScore"))
        if featured and a == featured and h != featured:
            # featured main TANDANG → swap agar featured jadi home_team
            h, a, hs, as_ = a, h, as_, hs
        return {
            "home_team": h, "away_team": a,
            "home_score": hs, "away_score": as_,
            "match_date": ut[:10] if ut else None, "competition": "",
        }
    forms = tf if isinstance(tf, list) else []
    _hf_raw = forms[0] if len(forms) > 0 else []
    _af_raw = forms[1] if len(forms) > 1 else []
    _hf_feat, _af_feat = _featured_team(_hf_raw), _featured_team(_af_raw)
    home_form = [_conv(e, _hf_feat) for e in _hf_raw][:5]
    away_form = [_conv(e, _af_feat) for e in _af_raw][:5]
    if swapped:
        home_form, away_form = away_form, home_form
    return {"home_wins": 0, "away_wins": 0, "draws": 0, "events": [],
            "home_form": home_form, "away_form": away_form}


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


_NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)


def fetch_match_content(match_id: int | str) -> dict:
    """GET /match/{id} plain HTTP (curl_cffi chrome124) → pageProps.content dari
    __NEXT_DATA__. SSR inline → ~0.3s tanpa browser. Fallback Playwright hanya bila
    HTTP 3× gagal atau __NEXT_DATA__ absen dari HTML. Return {} bila semua gagal."""
    from curl_cffi import requests as curl_requests
    url = f"https://www.fotmob.com/match/{match_id}"
    for attempt in range(3):  # jaringan VM bisa flaky → retry
        try:
            r = curl_requests.get(url, impersonate="chrome124", timeout=30)
            if r.status_code != 200:
                logger.info(f"[FotMob] HTTP {r.status_code} match {match_id} (try {attempt + 1}/3)")
                continue
            m = _NEXT_RE.search(r.text)
            if not m:
                logger.warning(f"[FotMob] __NEXT_DATA__ absen dari HTML match {match_id} → fallback browser")
                break
            return json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("content", {}) or {}
        except Exception as e:
            logger.info(f"[FotMob] retry HTTP match {match_id} (try {attempt + 1}/3): {e}")
    try:
        return asyncio.run(_fetch_content_playwright(match_id))
    except Exception as e:
        logger.warning(f"[FotMob] Playwright fallback gagal match {match_id}: {e}")
        return {}


async def _fetch_content_playwright(match_id: int | str) -> dict:
    """Fallback terakhir bila HTTP diblok. __NEXT_DATA__ tetap SSR → cukup
    domcontentloaded, tak perlu nunggu JS jalan."""
    from playwright.async_api import async_playwright
    url = f"https://www.fotmob.com/match/{match_id}"
    async with async_playwright() as p:
        b = await p.firefox.launch(headless=True)
        ctx = await b.new_context(user_agent=_UA, locale="en-US")
        pg = await ctx.new_page()
        try:
            await pg.goto(url, wait_until="domcontentloaded", timeout=40000)
            html = await pg.content()
            m = _NEXT_RE.search(html)
            if not m:
                logger.warning(f"[FotMob] __NEXT_DATA__ tak ditemukan (match {match_id})")
                return {}
            return json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("content", {}) or {}
        finally:
            await b.close()


def fetch_team_fixtures(team_id: int | str) -> list[dict]:
    """Fixtures satu tim FotMob via Playwright __NEXT_DATA__ (SSR).

    `/api/teams?id=X` HTTP sudah 404 (FotMob matikan API publik) → pakai SSR page.
    Dipakai discovery match by-TEAM-ID (deterministik) sebagai fallback saat
    suggest by-NAMA gagal (0 hasil / tim wanita membayangi / nama non-Inggris).
    Return list: {id, home_id, away_id, home_name, away_name, utc, tournament, league_id}.
    """
    try:
        return asyncio.run(_fetch_team_fixtures_playwright(team_id))
    except Exception as e:
        logger.warning(f"[FotMob] fetch_team_fixtures {team_id} gagal: {e}")
        return []


async def _fetch_team_fixtures_playwright(team_id: int | str) -> list[dict]:
    from playwright.async_api import async_playwright
    url = f"https://www.fotmob.com/teams/{team_id}/fixtures"
    async with async_playwright() as p:
        b = await p.firefox.launch(headless=True)
        ctx = await b.new_context(user_agent=_UA, locale="en-US")
        pg = await ctx.new_page()
        try:
            await pg.goto(url, wait_until="domcontentloaded", timeout=40000)
            html = await pg.content()
        finally:
            await b.close()
    m = _NEXT_RE.search(html)
    if not m:
        logger.warning(f"[FotMob] __NEXT_DATA__ tak ditemukan (team {team_id})")
        return []
    fb = json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("fallback", {}) or {}
    node = fb.get(f"team-{team_id}") or {}
    fxs = ((((node.get("fixtures") or {}).get("allFixtures") or {}).get("fixtures"))
           or ((node.get("overview") or {}).get("overviewFixtures")) or [])

    def _sid(v):
        return str(v) if v is not None else None

    out = []
    for f in fxs:
        if not isinstance(f, dict) or f.get("id") is None:
            continue
        home, away = f.get("home") or {}, f.get("away") or {}
        tour = f.get("tournament") or {}
        out.append({
            "id": str(f["id"]),
            "home_id": _sid(home.get("id")),
            "away_id": _sid(away.get("id")),
            "home_name": home.get("name"),
            "away_name": away.get("name"),
            "utc": (f.get("status") or {}).get("utcTime"),
            "tournament": tour.get("name"),
            "league_id": tour.get("leagueId"),
        })
    return out


def _split_scorestr(s) -> tuple[int | None, int | None]:
    """'1 - 4' → (1, 4). None bila tak ter-parse."""
    if not s:
        return (None, None)
    parts = str(s).replace("–", "-").split("-")
    if len(parts) != 2:
        return (None, None)
    try:
        return (int(parts[0].strip()), int(parts[1].strip()))
    except (ValueError, TypeError):
        return (None, None)


def _parse_h2h_meetings(h2h_content: dict) -> list[dict]:
    """content.h2h.matches → previous meetings (hanya finished, ber-skor).

    Format cocok _execute_save_form_h2h (events → HeadToHead → tab H2H). Skor di
    status.scoreStr ('1 - 4'); flag top-level 'finished' TAK reliable, pakai
    status.finished. Nama tim absolut (tak perlu swap).
    """
    out = []
    for m in (h2h_content or {}).get("matches", []):
        st = m.get("status") or {}
        if not st.get("finished"):
            continue
        hs, as_ = _split_scorestr(st.get("scoreStr"))
        if hs is None:
            continue
        home = (m.get("home") or {}).get("name", "")
        away = (m.get("away") or {}).get("name", "")
        if not home or not away:
            continue
        out.append({
            "home_team": home, "away_team": away,
            "home_score": hs, "away_score": as_,
            "match_date": ((m.get("time") or {}).get("utcTime") or "")[:10],
            "competition": (m.get("league") or {}).get("name", ""),
        })
    return out


def scrape_match(match_id: int, swapped: bool = False) -> dict:
    """Return {lineups, h2h, lineup_type} atau {} bila gagal."""
    try:
        cont = fetch_match_content(match_id)
        if not cont:
            return {}
        lineups = _parse_lineup(cont.get("lineup") or {}, swapped)
        h2h = _parse_teamform((cont.get("matchFacts") or {}).get("teamForm"),
                              "", swapped)
        # Previous meetings dari content.h2h.matches — _parse_teamform cuma isi
        # recent form (events=[]). Tanpa ini tab H2H tak punya previous_meetings.
        meetings = _parse_h2h_meetings(cont.get("h2h"))
        if meetings:
            h2h["events"] = meetings
        lu_type = (cont.get("lineup") or {}).get("lineupType", "?")
        logger.info(f"[FotMob] match {match_id}: lineup={lu_type} "
                    f"(home XI {len(lineups['home']['starting'])}, away XI {len(lineups['away']['starting'])}), "
                    f"form home {len(h2h['home_form'])}/away {len(h2h['away_form'])}, "
                    f"h2h meetings {len(h2h.get('events') or [])}")
        return {"lineups": lineups, "h2h": h2h, "lineup_type": lu_type}
    except Exception as e:
        logger.warning(f"[FotMob] scrape_match {match_id} gagal: {e}")
        return {}


def scrape_match_by_teams(home: str, away: str, match_date: datetime | None = None) -> dict:
    """Resolve + scrape sekaligus. Return {} bila tak ketemu / gagal."""
    mid, swap = resolve_match_id(home, away, match_date)
    if not mid:
        return {}
    return scrape_match(mid, swap)
