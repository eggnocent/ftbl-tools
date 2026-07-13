"""Cek status flag IP terhadap API Sofascore.

Jalankan: venv/bin/python check_sofa.py
- 200 → IP sudah pulih, boleh scrape (pelan).
- 403 challenge → masih ter-flag, tunggu lagi.
"""
from curl_cffi.requests import Session

URL = "https://api.sofascore.com/api/v1/unique-tournament/17/seasons"
HEADERS = {"Referer": "https://www.sofascore.com/"}

try:
    r = Session(impersonate="chrome124").get(URL, headers=HEADERS, timeout=15)
    body = (r.text or "")[:90].replace("\n", " ")
    print(f"status: {r.status_code}")
    print(f"body  : {body}")
    if r.status_code == 200:
        print("→ PULIH ✓  IP sudah lolos anti-bot. Boleh scrape (pelan/throttled).")
    elif r.status_code == 403:
        print("→ MASIH KE-FLAG ✗  Tunggu lagi (jangan scrape dulu).")
    else:
        print(f"→ status lain ({r.status_code}) — lihat body di atas.")
except Exception as e:
    print(f"ERROR: {type(e).__name__}: {e}")
