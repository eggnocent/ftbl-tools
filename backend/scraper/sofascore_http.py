"""
Sofascore HTTP client — curl_cffi (TLS impersonation).

Pengganti pendekatan Playwright Firefox (rapuh: driver crash + UA lawas
`Firefox/120` mudah terdeteksi). Dipakai team-stats & NT stats.

Fitur anti-flag:
- Deteksi anti-bot Sofascore: API balas 403 `{"reason":"challenge"}` saat
  IP/traffic ter-flag. Saat itu `api_get` raise `SofascoreChallengeError` →
  caller WAJIB hentikan batch (jangan terus nembak — memperparah flag).
- Pacing manusiawi: base interval longgar + jitter besar + jeda panjang acak
  (pola metronom 1 req/1.5 dtk mudah di-fingerprint), plus `inter_league_pause`
  untuk jeda antar-liga di batch.
- Backoff eksponensial + jitter saat error transport, dan circuit-breaker:
  error beruntun (timeout/reset = gejala soft-flag) → cooldown hitungan menit
  alih-alih terus menembak dan memperpanjang blokir.
- Cookie warmup opt-in (SOFASCORE_WARMUP=1): muat frontend sekali per session
  supaya request API membawa cookies seperti browser sungguhan.

Knob env (semua opsional, untuk tuning tanpa edit kode):
  SOFASCORE_MIN_INTERVAL    — detik minimum antar request (default 3.0)
  SOFASCORE_JITTER_MAX      — batas atas jitter per request, detik (default 3.0)
  SOFASCORE_LONG_PAUSE_CHANCE — probabilitas jeda panjang per request (default 0.08)
  SOFASCORE_TIMEOUT         — timeout per request, detik (default 30)
  SOFASCORE_COOLDOWN_ERRORS — error beruntun sebelum cooldown (default 6)
  SOFASCORE_COOLDOWN_BASE   — detik cooldown awal, ×2 per episode, cap 900 (default 120)
  SOFASCORE_LEAGUE_PAUSE_MIN/MAX — rentang jeda antar-liga di batch (default 15–45)
  SOFASCORE_WARMUP          — "1" = seed cookies frontend sekali per session
  SOFASCORE_IMPERSONATE     — profil TLS curl_cffi (default chrome124)
"""
import hashlib
import logging
import os
import random
import threading
import time

from curl_cffi.requests import Session

logger = logging.getLogger(__name__)

# Use www.sofascore.com as API host — it shares the same domain as the SPA
# and is reachable without the hard Cloudflare challenge that api.sofascore.com serves.
_API_BASE = "https://www.sofascore.com/api/v1"

# ── IP-pin (Fastly edge) — OPT-IN, DEFAULT OFF ───────────────────────────────
# Sofascore di belakang Fastly CDN. Pin host→IP via CURLOPT_RESOLVE: curl connect ke
# IP terpilih TAPI SNI/Host tetap hostname asli (cert TLS + Host header cocok).
#
# TEMUAN (2026-06-14, diuji dari VM ini): pin ke edge Fastly TIDAK mem-bypass 403
# challenge `api.sofascore.com` — challenge di-kunci ke EGRESS IP (source) kita, bukan
# edge tujuan. `www.sofascore.com` via edge = 200 (frontend tak di-challenge) tapi API
# tetap 403. Dari jaringan ini hanya 151.101.3.52 yang reachable (lain reset/timeout).
# → Pin BUKAN solusi flag (solusi nyata = ganti egress IP / proxy). Disediakan sbg
#   opt-in tool (mis. force edge reachable saat IPv6/DNS bermasalah), DEFAULT OFF.
#
# Aktifkan: SOFASCORE_PIN_IPS="auto" (pakai _KNOWN_PIN_IPS) atau "ip1,ip2" (custom).
# Default (env unset) / "-"/""/off → DNS normal.
_KNOWN_PIN_IPS = [
    "151.101.3.52", "151.101.67.52", "151.101.131.52", "151.101.195.52",  # Fastly v4 (found)
]
_PIN_HOSTS = ("api.sofascore.com", "www.sofascore.com")
_PIN_PORT = 443


def _pin_ips() -> list[str]:
    raw = (os.getenv("SOFASCORE_PIN_IPS") or "").strip()
    if raw in ("", "-", "0", "off"):
        return []                       # default / nonaktif → DNS normal
    if raw == "auto":
        return list(_KNOWN_PIN_IPS)
    return [x.strip() for x in raw.split(",") if x.strip()]


_HEADERS = {
    "Referer": "https://www.sofascore.com/",
    "Accept":  "application/json, text/plain, */*",
    "Origin":  "https://www.sofascore.com",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

# Sofascore requires two anti-bot headers when the direct API host is used:
#   X-Requested-With: first 6 hex chars of SHA256 of current 30-min UNIX bucket
#   X-Captcha:        JWT token from the sofa_captcha cookie (solved Turnstile)
#
# Provide the token via SOFASCORE_CAPTCHA_TOKEN or in the cookie file pointed
# to by SOFASCORE_COOKIES. Without a valid token the API will return 403.


def _get_sofascore_hash() -> str:
    """Dynamic 30-minute X-Requested-With hash used by the Sofascore SPA."""
    bucket = str(int(time.time()) // 1800)
    return hashlib.sha256(bucket.encode("utf-8")).hexdigest()[:6]


def _get_sofa_captcha_token() -> str | None:
    """Return a sofa_captcha JWT token from env or a JSON cookie file."""
    token = (os.getenv("SOFASCORE_CAPTCHA_TOKEN") or "").strip()
    if token:
        return token

    cookie_path = (os.getenv("SOFASCORE_COOKIES") or "").strip()
    if not cookie_path:
        return None

    try:
        import json
        with open(cookie_path, "r") as f:
            cookies = json.load(f)
        for c in cookies:
            if isinstance(c, dict) and c.get("name") == "sofa_captcha":
                return c.get("value")
    except Exception:
        pass
    return None


# Cache in-memory untuk fallback ssc agar tidak fetch ulang tiap slice
_event_raw_cache: dict[int, dict] = {}


def _event_id_and_slice(path: str) -> tuple[int | None, str | None]:
    """Ekstrak event_id dan nama slice dari path API event Sofascore."""
    import re
    m = re.match(r"^/event/(\d+)(?:/(\S+))?$", path)
    if not m:
        return None, None
    event_id = int(m.group(1))
    sub = m.group(2)
    if not sub:
        return event_id, "event"
    # Map sub-path ke key payload yang dikembalikan ssc
    slice_map = {
        "lineups": "lineups",
        "incidents": "incidents",
        "pregame-form": "pregame_form",
        "average-positions": "average_positions",
        "statistics": "statistics",
        "h2h": "h2h",
        "managers": None,
    }
    return event_id, slice_map.get(sub)


def _fetch_event_slice(event_id: int, slice_key: str | None) -> dict | None:
    """Ambil slice event via ssc fallback."""
    if slice_key is None:
        return None

    from backend.scraper.sofascore_ssc import fetch_event_raw

    if event_id not in _event_raw_cache:
        _event_raw_cache[event_id] = fetch_event_raw(event_id)

    payload = _event_raw_cache[event_id].get(slice_key)
    if payload is None:
        return None
    # slice "event" sudah berupa dict inner event di payload repo
    if slice_key == "event":
        # repo key "event" berisi dict dengan inner "event"
        return payload
    return payload


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, ""))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, ""))
    except (TypeError, ValueError):
        return default


_IMPERSONATE = os.getenv("SOFASCORE_IMPERSONATE", "chrome124")
_MIN_INTERVAL = _env_float("SOFASCORE_MIN_INTERVAL", 3.0)
# Timeout 15 dtk dulu memicu retry sia-sia: respons sah Sofascore rutin ~10 dtk.
_TIMEOUT = _env_float("SOFASCORE_TIMEOUT", 30.0)
# Circuit-breaker soft-flag: error transport beruntun → istirahat menit.
_COOLDOWN_THRESHOLD = _env_int("SOFASCORE_COOLDOWN_ERRORS", 6)
_COOLDOWN_BASE = _env_float("SOFASCORE_COOLDOWN_BASE", 120.0)

_last_request_ts = 0.0
_throttle_lock = threading.Lock()
_consecutive_errors = 0
_cooldown_round = 0
_warmed_sessions: set[int] = set()
_warmup_lock = threading.Lock()


class SofascoreChallengeError(Exception):
    """API Sofascore membalas 403 anti-bot challenge (IP/traffic ter-flag).

    Sinyal untuk MENGHENTIKAN seluruh batch scraping, bukan lanjut ke liga
    berikutnya — terus menembak hanya memperparah & memperpanjang flag.
    """


def _fetch_via_browser_bridge(path: str) -> dict | None:
    """Fetch one API path through the maintained ``ssc`` browser bridge.

    The direct curl path has already established that SofaScore returned a
    challenge.  Calling the bridge module directly is intentional: its
    transport tries curl first and only opens the browser after it receives a
    403, whereas a blocked connection can be reset before any HTTP response.
    Keeping this adapter here makes the external bridge a single replaceable
    seam for this scraper.
    """
    from backend.scraper.sofascore_bridge import (
        BridgeNotInstalledError,
        fetch_api_via_browser,
    )

    timeout = _env_float("SOFASCORE_BRIDGE_TIMEOUT", 120.0)
    payload = fetch_api_via_browser(path, timeout=timeout)
    return payload if isinstance(payload, dict) else None


_IMPERSONATE_PROFILES = [
    "chrome124", "chrome131", "chrome133a", "chrome136", "chrome142", "chrome145",
    "safari17_0", "safari18_0", "firefox133",
]


def make_session() -> Session:
    """Session curl_cffi dengan TLS impersonasi dan opsi anti-flag terkini.

    - Menggunakan www.sofascore.com sebagai API host (bukan api.sofascore.com).
    - Rotasi TLS fingerprint/impersonate setiap pembuatan session.
    - IPv6 allowed secara default; paksa IPv4 hanya via SOFASCORE_FORCE_IPV4=1
      atau pinning IP tetap via SOFASCORE_PIN_IPS.
    - Proxy masih tetap solusi paling efektif saat egress IP sudah di-flag.
    """
    _proxy = (os.getenv("SOFASCORE_PROXY") or "").strip()
    _kw = {"proxies": {"http": _proxy, "https": _proxy}} if _proxy else {}
    impersonate = os.getenv("SOFASCORE_IMPERSONATE") or random.choice(_IMPERSONATE_PROFILES)

    try:
        from curl_cffi import CurlOpt
        opts: dict = {}
        force_ipv4 = (os.getenv("SOFASCORE_FORCE_IPV4") or "0").strip().lower() in ("1", "true", "yes")
        if force_ipv4:
            opts[CurlOpt.IPRESOLVE] = 1
        pins = _pin_ips()
        if pins:
            ip = random.choice(pins)
            opts[CurlOpt.RESOLVE] = [f"{h}:{_PIN_PORT}:{ip}" for h in _PIN_HOSTS]
            logger.debug(f"[Sofascore] IP-pin → {ip} (hosts={','.join(_PIN_HOSTS)})")
        return Session(impersonate=impersonate, curl_options=opts, **_kw)
    except Exception as e:
        logger.debug(f"[Sofascore] make_session opts gagal ({e}) → fallback plain")
        return Session(impersonate=impersonate, **_kw)


_JITTER_MAX = _env_float("SOFASCORE_JITTER_MAX", 3.0)
_LONG_PAUSE_CHANCE = _env_float("SOFASCORE_LONG_PAUSE_CHANCE", 0.08)


def _throttle() -> None:
    """Jarak antar-request manusiawi (lintas thread).

    Base `_MIN_INTERVAL` + jitter sampai `_JITTER_MAX` dtk, plus jeda panjang
    acak dengan probabilitas `_LONG_PAUSE_CHANCE`. Keduanya env-tunable —
    menurunkannya dipersilakan atas risiko flag sendiri.
    """
    global _last_request_ts
    with _throttle_lock:
        now = time.monotonic()
        wait = _MIN_INTERVAL - (now - _last_request_ts)
        if wait > 0:
            gap = wait + random.uniform(0.0, _JITTER_MAX)
            if random.random() < _LONG_PAUSE_CHANCE:
                gap += random.uniform(8.0, 20.0)
            time.sleep(gap)
        _last_request_ts = time.monotonic()


_LEAGUE_PAUSE_MIN = _env_float("SOFASCORE_LEAGUE_PAUSE_MIN", 15.0)
_LEAGUE_PAUSE_MAX = _env_float("SOFASCORE_LEAGUE_PAUSE_MAX", 45.0)


def inter_league_pause() -> None:
    """Jeda antar-liga di batch — manusia tidak membuka 40 liga berurutan
    dengan tempo konstan. Dipanggil caller setelah tiap liga selesai."""
    pause = random.uniform(_LEAGUE_PAUSE_MIN, _LEAGUE_PAUSE_MAX)
    logger.debug(f"[Sofascore] jeda antar-liga {pause:.0f}s")
    time.sleep(pause)


def _note_transport_error() -> None:
    """Timeout/reset beruntun = gejala soft-flag → rem keras (cooldown menit),
    alih-alih terus menembak dan memperpanjang blokir IP."""
    global _consecutive_errors, _cooldown_round
    _consecutive_errors += 1
    if _consecutive_errors < _COOLDOWN_THRESHOLD:
        return
    cooldown = min(900.0, _COOLDOWN_BASE * (2 ** _cooldown_round))
    cooldown += random.uniform(0.0, 30.0)
    logger.warning(
        f"[Sofascore] {_consecutive_errors} error transport beruntun → cooldown "
        f"{cooldown:.0f}s (kemungkinan soft-flag; lanjut menembak memperparah blokir)"
    )
    time.sleep(cooldown)
    _consecutive_errors = 0
    _cooldown_round += 1


def _note_response() -> None:
    """Server menjawab (status apa pun) → transport sehat, reset hitungan."""
    global _consecutive_errors, _cooldown_round
    _consecutive_errors = 0
    _cooldown_round = 0


def _maybe_warmup(session) -> None:
    """Seed cookies frontend SEKALI per session (opt-in SOFASCORE_WARMUP=1).

    Browser selalu memuat www.sofascore.com sebelum memanggil API — request API
    tanpa cookies apa pun itu anomali. Default OFF: pemanggil lama (dan tes
    transport yang tak menyentuh jaringan) tak berubah perilaku.
    """
    if os.getenv("SOFASCORE_WARMUP") != "1":
        return
    key = id(session)
    with _warmup_lock:
        if key in _warmed_sessions:
            return
        _warmed_sessions.add(key)
    try:
        session.get("https://www.sofascore.com/", timeout=_TIMEOUT)
    except Exception as e:
        logger.debug(f"[Sofascore] warmup frontend gagal ({e}) — lanjut tanpa cookies")


# Hasil satu panggilan API, dipisah supaya pemanggil bisa membedakan DUA keadaan
# yang dulu sama-sama muncul sebagai `None`:
#
#   ABSENT      — provider MENJAWAB, dan jawabannya "tidak ada" (HTTP 404). Untuk
#                 endpoint statistik tim ini bukti POSITIF bahwa tim itu memang
#                 tak punya statistik di musim tsb (mis. peserta playoff yang
#                 ikut terdaftar di roster turnamen).
#   UNAVAILABLE — kita GAGAL mendapat jawaban (timeout, 5xx, 4xx lain, body tak
#                 bisa di-parse). Tak memberi informasi apa pun soal ada/tidaknya.
#
# Menyatukan keduanya membuat gerbang coverage di `routes.py` tak bisa memisahkan
# "provider menahan data" dari "datanya memang tak ada" — kategori terlalu kasar,
# kelas bug yang sama dengan whitelist `_XGA_LEAGUES`.
OUTCOME_OK = "ok"
OUTCOME_ABSENT = "absent"
OUTCOME_UNAVAILABLE = "unavailable"


def api_get_detailed(
    session: Session, path: str, retries: int = 2
) -> tuple[dict | None, str]:
    """`api_get` + label hasil. SATU implementasi transport untuk keduanya.

    Return: (payload, outcome) dengan outcome salah satu dari
            OUTCOME_OK / OUTCOME_ABSENT / OUTCOME_UNAVAILABLE.
    Raise:  SofascoreChallengeError bila 403 anti-bot challenge (abort batch).
    """
    url = f"{_API_BASE}{path}"
    _maybe_warmup(session)

    headers = dict(_HEADERS)
    headers["X-Requested-With"] = _get_sofascore_hash()
    captcha_token = _get_sofa_captcha_token()
    if captcha_token:
        headers["X-Captcha"] = captcha_token

    for attempt in range(retries + 1):
        _throttle()
        try:
            r = session.get(url, headers=headers, timeout=_TIMEOUT)
        except Exception as e:
            logger.warning(f"[Sofascore] {path} attempt {attempt + 1} error: {e}")
            _note_transport_error()
            backoff = min(60.0, 4.0 * (2 ** attempt)) + random.uniform(0.0, 2.0)
            time.sleep(backoff)
            continue
        _note_response()

        if r.status_code == 200:
            try:
                return r.json(), OUTCOME_OK
            except Exception:
                # 200 tapi tak terbaca BUKAN bukti ketiadaan — jangan diberi
                # label ABSENT, arah gagalnya harus ke alarm.
                return None, OUTCOME_UNAVAILABLE

        if r.status_code == 403:
            reason = ""
            try:
                reason = ((r.json() or {}).get("error") or {}).get("reason", "")
            except Exception:
                pass
            if reason == "challenge" or not reason:
                # Fallback langsung ke browser bridge. Jangan memanggil transport
                # upstream: transport tersebut mencoba curl lagi terlebih dahulu,
                # padahal koneksi dapat di-reset sebelum sempat mengembalikan 403.
                from backend.scraper.sofascore_bridge import BridgeNotInstalledError

                try:
                    logger.info(f"[Sofascore] fallback ke tunjayoff bridge: {path}")
                    bridge_payload = _fetch_via_browser_bridge(path)
                    if bridge_payload is not None:
                        logger.info(f"[Sofascore] tunjayoff bridge OK: {path}")
                        return bridge_payload, OUTCOME_OK
                except BridgeNotInstalledError:
                    # Setup bridge belum lengkap; biar pesan instalasi terlihat jelas.
                    raise
                except Exception as e:
                    logger.warning(f"[Sofascore] tunjayoff bridge gagal ({e})")
                raise SofascoreChallengeError(
                    f"403 challenge pada {path} (reason={reason!r}) — IP/traffic ter-flag Sofascore"
                )

        logger.warning(f"[Sofascore] {path} → {r.status_code}")
        return None, (OUTCOME_ABSENT if r.status_code == 404 else OUTCOME_UNAVAILABLE)
    return None, OUTCOME_UNAVAILABLE


def api_get(session: Session, path: str, retries: int = 2) -> dict | None:
    """GET satu endpoint API Sofascore.

    Return:
      - dict          jika 200
      - None          jika non-200 selain challenge, atau gagal parse
    Raise:
      - SofascoreChallengeError  jika 403 anti-bot challenge (abort batch)
    Error jaringan di-retry (backoff), lalu None.

    Pembungkus TIPIS `api_get_detailed` — perilakunya identik dengan sebelumnya.
    Yang perlu membedakan 404 dari kegagalan transport memakai varian detailed;
    dua implementasi transport terpisah akan drift, jadi hanya ada satu.
    """
    return api_get_detailed(session, path, retries=retries)[0]
