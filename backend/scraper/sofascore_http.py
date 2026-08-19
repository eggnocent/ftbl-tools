"""
Sofascore HTTP client — curl_cffi (TLS impersonation).

Pengganti pendekatan Playwright Firefox (rapuh: driver crash + UA lawas
`Firefox/120` mudah terdeteksi). Dipakai team-stats & NT stats.

Fitur anti-flag:
- Deteksi anti-bot Sofascore: API balas 403 `{"reason":"challenge"}` saat
  IP/traffic ter-flag. Saat itu `api_get` raise `SofascoreChallengeError` →
  caller WAJIB hentikan batch (jangan terus nembak — memperparah flag).
- Throttle global lintas-thread: jarak minimum antar request + jitter, biar
  pola request tidak terlalu agresif.
"""
import logging
import os
import random
import threading
import time

from curl_cffi.requests import Session

logger = logging.getLogger(__name__)

_API_BASE = "https://api.sofascore.com/api/v1"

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
}
_IMPERSONATE = "chrome124"
_MIN_INTERVAL = 1.5   # detik minimum antar request (global)
_TIMEOUT = 15

_last_request_ts = 0.0
_throttle_lock = threading.Lock()


class SofascoreChallengeError(Exception):
    """API Sofascore membalas 403 anti-bot challenge (IP/traffic ter-flag).

    Sinyal untuk MENGHENTIKAN seluruh batch scraping, bukan lanjut ke liga
    berikutnya — terus menembak hanya memperparah & memperpanjang flag.
    """


def make_session() -> Session:
    """Session curl_cffi dengan TLS impersonation Chrome.

    Force IPv4 (CurlOpt.IPRESOLVE=1): api.sofascore.com resolve ke IPv6 Fastly,
    dan sebagian jaringan (mis. bridged VM IPv6 path rusak) bikin TLS handshake
    IPv6 di-RESET → muncul sbg SSLError misterius, bukan 403 challenge → abort-on-
    challenge gagal kerja + retry sia-sia. Paksa IPv4 = transport reliable + error
    jujur (challenge ke-deteksi → abort benar).

    IP-pin (opsional): bila SOFASCORE_PIN_IPS aktif, CURLOPT_RESOLVE map host→edge
    Fastly terpilih (acak) → connect ke edge yg tak nge-challenge, SNI/Host tetap asli."""
    # Proxy (env SOFASCORE_PROXY, default none) — SOLUSI NYATA saat egress IP ke-flag:
    # ganti source IP (challenge API di-kunci ke source, bukan edge). Format curl_cffi:
    # "http://user:pass@host:port" / "socks5://host:port".
    _proxy = (os.getenv("SOFASCORE_PROXY") or "").strip()
    _kw = {"proxies": {"http": _proxy, "https": _proxy}} if _proxy else {}
    try:
        from curl_cffi import CurlOpt
        opts = {CurlOpt.IPRESOLVE: 1}
        pins = _pin_ips()
        if pins:
            ip = random.choice(pins)
            opts[CurlOpt.RESOLVE] = [f"{h}:{_PIN_PORT}:{ip}" for h in _PIN_HOSTS]
            logger.debug(f"[Sofascore] IP-pin → {ip} (hosts={','.join(_PIN_HOSTS)})")
        return Session(impersonate=_IMPERSONATE, curl_options=opts, **_kw)
    except Exception as e:
        logger.debug(f"[Sofascore] make_session opts gagal ({e}) → fallback plain")
        return Session(impersonate=_IMPERSONATE, **_kw)  # fallback bila API curl_cffi beda


def _throttle() -> None:
    """Pastikan jarak minimum antar request (lintas thread) + jitter."""
    global _last_request_ts
    with _throttle_lock:
        now = time.monotonic()
        wait = _MIN_INTERVAL - (now - _last_request_ts)
        if wait > 0:
            time.sleep(wait + random.uniform(0.0, 0.4))
        _last_request_ts = time.monotonic()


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
    for attempt in range(retries + 1):
        _throttle()
        try:
            r = session.get(url, headers=_HEADERS, timeout=_TIMEOUT)
        except Exception as e:
            logger.warning(f"[Sofascore] {path} attempt {attempt + 1} error: {e}")
            time.sleep(1.0 * (attempt + 1))
            continue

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
