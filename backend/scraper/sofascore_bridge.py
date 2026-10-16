"""
Adapter untuk browser bridge Sofascore (tunjayoff/sofascore_scraper).

Repo bridge dipasang dari checkout persisten, bukan editable install yang
menunjuk ke /tmp. Modul ini membuat lokasinya dikonfigurasi dan kegagalan
instalasi terbaca jelas, bukan hanya ModuleNotFoundError.
"""
import importlib.util
import logging
import os
import shutil
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

# Lokasi default untuk checkout persisten bridge.
# Bisa di-override via env SOFASCORE_BRIDGE_DIR.
_DEFAULT_BRIDGE_DIR = Path.home() / ".local" / "share" / "footballTools" / "sofascore_scraper"


def bridge_dir() -> Path:
    """Return direktori checkout bridge, default ke lokasi persisten."""
    env = (os.getenv("SOFASCORE_BRIDGE_DIR") or "").strip()
    return Path(env).resolve() if env else _DEFAULT_BRIDGE_DIR


def ssc_bin() -> str:
    """Return path ke executable ssc."""
    env = (os.getenv("SOFASCORE_SSC") or "").strip()
    if env:
        return env
    found = shutil.which("ssc")
    if found:
        return found
    # Fallback ke venv lokal
    project_root = Path(__file__).resolve().parents[2]
    return str(project_root / "venv" / "bin" / "ssc")


def bridge_data_dir() -> Path:
    """Return direktori data ssc (tempat payloads disimpan)."""
    env = (os.getenv("SOFASCORE_BRIDGE_DATA_DIR") or "").strip()
    if env:
        return Path(env)
    # Default mengikuti checkout bridge
    return bridge_dir() / "data"


class BridgeNotInstalledError(Exception):
    """Bridge Sofascore tidak ditemukan atau tidak lengkap."""

    pass


def _load_bridge_module_from_dir(bridge_dir: Path):
    """Load modul bridge dari checkout persisten tanpa depend editable install."""
    if not bridge_dir.exists():
        raise BridgeNotInstalledError(
            f"Browser bridge tidak ditemukan di {bridge_dir}. "
            "Clone dari https://github.com/tunjayoff/sofascore_scraper atau "
            "atur env SOFASCORE_BRIDGE_DIR."
        )

    package_path = bridge_dir / "sofascore_scraper"
    if not package_path.exists():
        raise BridgeNotInstalledError(
            f"Checkout {bridge_dir} tidak berisi package sofascore_scraper. "
            "Pastikan repo di-clone dengan benar."
        )

    module_path = package_path / "client" / "bridge.py"
    if not module_path.exists():
        raise BridgeNotInstalledError(
            f"Package di {bridge_dir} tidak memiliki sofascore_scraper/client/bridge.py"
        )

    sys.path.insert(0, str(bridge_dir))
    try:
        spec = importlib.util.spec_from_file_location(
            "sofascore_scraper.client.bridge", str(module_path)
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.pop(0)


def fetch_api_via_browser(path: str, timeout: float = 120.0):
    """
    Fetch satu path API Sofascore via browser bridge.

    Pertama mencoba package yang sudah terpasang (editable install), lalu
    fallback ke checkout persisten di SOFASCORE_BRIDGE_DIR. Raises
    BridgeNotInstalledError bila tidak ada yang tersedia.
    """
    # 1. Package terpasang (editable install, dll.)
    try:
        from sofascore_scraper.client.bridge import fetch_api_via_browser_sync

        return fetch_api_via_browser_sync(path, timeout=timeout)
    except ImportError:
        pass

    # 2. Checkout persisten
    checkout = bridge_dir()
    logger.info(f"[Sofascore] bridge dari checkout {checkout}")
    module = _load_bridge_module_from_dir(checkout)
    return module.fetch_api_via_browser_sync(path, timeout=timeout)
