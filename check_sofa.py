"""Cek status akses API Sofascore.

Jalankan: venv/bin/python check_sofa.py
- 200 → IP/token sudah bisa akses API.
- 403 challenge → butuh token sofa_captcha baru atau IP ter-flag.

Token sofa_captcha bisa di-set via:
  export SOFASCORE_CAPTCHA_TOKEN=eyJ0eXAiOiJKV1QiL...
atau
  export SOFASCORE_COOKIES=/path/ke/cookies.json
"""
import hashlib
import json
import os
import time

from curl_cffi.requests import Session

URL = "https://www.sofascore.com/api/v1/unique-tournament/17/seasons"


def _get_hash() -> str:
    bucket = str(int(time.time()) // 1800)
    return hashlib.sha256(bucket.encode("utf-8")).hexdigest()[:6]


def _get_captcha_token() -> str | None:
    token = (os.getenv("SOFASCORE_CAPTCHA_TOKEN") or "").strip()
    if token:
        return token
    cookie_path = (os.getenv("SOFASCORE_COOKIES") or "").strip()
    if not cookie_path:
        return None
    try:
        with open(cookie_path, "r") as f:
            cookies = json.load(f)
        for c in cookies:
            if isinstance(c, dict) and c.get("name") == "sofa_captcha":
                return c.get("value")
    except Exception:
        pass
    return None


headers = {
    "Referer": "https://www.sofascore.com/",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.sofascore.com",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "X-Requested-With": _get_hash(),
}

captcha = _get_captcha_token()
if captcha:
    headers["X-Captcha"] = captcha

try:
    r = Session(impersonate="chrome131").get(URL, headers=headers, timeout=15)
    body = (r.text or "")[:90].replace("\n", " ")
    print(f"status: {r.status_code}")
    print(f"body  : {body}")
    if r.status_code == 200:
        print("→ PULIH ✓  Token + IP lolos. Boleh scrape (pelan).")
    elif r.status_code == 403:
        print("→ MASIH KE-FLAG ✗  Token tidak valid atau IP ter-flag.")
    else:
        print(f"→ status lain ({r.status_code}) — lihat body di atas.")
except Exception as e:
    print(f"ERROR: {type(e).__name__}: {e}")
