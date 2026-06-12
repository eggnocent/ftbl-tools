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
import random
import threading
import time

from curl_cffi.requests import Session

logger = logging.getLogger(__name__)

_API_BASE = "https://api.sofascore.com/api/v1"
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
    jujur (challenge ke-deteksi → abort benar)."""
    try:
        from curl_cffi import CurlOpt
        return Session(impersonate=_IMPERSONATE, curl_options={CurlOpt.IPRESOLVE: 1})
    except Exception:
        return Session(impersonate=_IMPERSONATE)  # fallback bila API curl_cffi beda


def _throttle() -> None:
    """Pastikan jarak minimum antar request (lintas thread) + jitter."""
    global _last_request_ts
    with _throttle_lock:
        now = time.monotonic()
        wait = _MIN_INTERVAL - (now - _last_request_ts)
        if wait > 0:
            time.sleep(wait + random.uniform(0.0, 0.4))
        _last_request_ts = time.monotonic()


def api_get(session: Session, path: str, retries: int = 2) -> dict | None:
    """GET satu endpoint API Sofascore.

    Return:
      - dict          jika 200
      - None          jika non-200 selain challenge, atau gagal parse
    Raise:
      - SofascoreChallengeError  jika 403 anti-bot challenge (abort batch)
    Error jaringan di-retry (backoff), lalu None.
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
                return r.json()
            except Exception:
                return None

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
        return None
    return None
