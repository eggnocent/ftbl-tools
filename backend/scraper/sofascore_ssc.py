"""
Fallback bridge untuk Sofascore menggunakan tunjayoff/sofascore_scraper.

Repo tersebut berhasil melewati Cloudflare Turnstile via Scrapling. Modul ini
membungkus perintah `ssc fetch event` dan `ssc export` supaya scraper lama
dapat mengambil data match meski curl_cffi kena 403.

Penggunaan:
    from backend.scraper.sofascore_ssc import fetch_event_raw
    payloads = fetch_event_raw(15526122)
    # payloads['lineups'], payloads['statistics'], dll.
"""
import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path

from backend.scraper.sofascore_bridge import bridge_data_dir, ssc_bin

logger = logging.getLogger(__name__)

_SSC = ssc_bin()


def _run(args: list[str], cwd: str | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    cmd = [_SSC] + args
    logger.info(f"[SSC] {' '.join(cmd)}")
    return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)


def fetch_event_raw(event_id: int, data_dir: str | None = None) -> dict:
    """
    Fetch satu event Sofascore via `ssc` dan kembalikan semua raw payloads.

    Return dict: { "event": {...}, "lineups": {...}, "incidents": {...},
                   "statistics": {...}, "h2h": {...}, "pregame_form": {...} }
    """
    if data_dir is None:
        data_dir = str(bridge_data_dir())

    os.makedirs(data_dir, exist_ok=True)

    # Fetch event
    result = _run(["fetch", "event", str(event_id)], cwd=data_dir)
    if result.returncode != 0:
        logger.error(f"[SSC] fetch event {event_id} failed:\n{result.stderr}")
        raise RuntimeError(f"ssc fetch event {event_id} failed: {result.stderr}")

    # Export raw payloads untuk event ini
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        out_path = f.name

    try:
        result = _run([
            "export",
            "--schema", "raw",
            "--format", "jsonl",
            "--event", str(event_id),
            "--out", out_path,
            "--force",
        ], cwd=data_dir)
        if result.returncode != 0:
            logger.error(f"[SSC] export event {event_id} failed:\n{result.stderr}")
            raise RuntimeError(f"ssc export event {event_id} failed: {result.stderr}")

        payloads: dict[str, dict] = {}
        with open(out_path, "r") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                key = record.get("key")
                payload = record.get("payload")
                if key and payload:
                    payloads[key] = payload
        return payloads
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass
