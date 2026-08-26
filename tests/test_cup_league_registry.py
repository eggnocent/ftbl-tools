"""Satu sumber kebenaran untuk "kompetisi ini cup" — dan penjaga agar tak drift lagi.

Bug yang ditutup (2026-08-05): `prediction_service._CUP_LEAGUES` diketik ulang
dan berisi 14 cup klub, sementara registri ingest `espn.CUP_LEAGUES` sudah
mengenal 50. Akibatnya 35 cup (Copa do Brasil, Copa Argentina, Copa Colombia,
King's Cup, Scottish Cup, …) diperlakukan sebagai LIGA oleh seluruh logika hilir:
venue split dipercaya penuh alih-alih di-blend 50%, koreksi HA liga ikut jalan,
baris cup tak dikecualikan dari pool stats domestik, dan seluruh keluarga logika
cup (deteksi dua leg, penalti BTTS leg-1) tak pernah menyala.

Yang paling nyata: `US Open Cup` — 78 laga di DB — memakai ejaan yang TIDAK ada
di daftar lama (`U.S. Open Cup`, 0 laga), jadi kompetisi itu memang tak pernah
mendapat perlakuan cup sama sekali.

Kontrol diskriminatif yang WAJIB ada: `test_regular_leagues_are_not_cups`.
Tanpa itu, `_CUP_LEAGUES = semua nama liga` juga lolos hijau — dan setiap laga
liga akan kehilangan venue split-nya.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from backend.scraper.espn import CUP_LEAGUES, LEAGUES, NT_COMPETITIONS
from domestic_competitions import ESPN_COMPETITION_KEYS, competition_spec
from backend.services.prediction_service import _CUP_LEAGUES, _NT_COMPETITIONS


# ── Kontrak derivasi ─────────────────────────────────────────────────────────

def test_every_registered_cup_is_treated_as_cup():
    """Inti anti-drift: cup yang dikenal ingest WAJIB dikenal jalur prediksi.
    Menambah cup baru cukup di SATU tempat."""
    missing = sorted(set(CUP_LEAGUES) - _CUP_LEAGUES)
    assert not missing, f"cup terdaftar tapi diperlakukan sebagai liga: {missing}"


def test_domestic_provider_keys_come_from_canonical_registry():
    assert all(LEAGUES.get(name) == key for name, key in ESPN_COMPETITION_KEYS.items())
    assert competition_spec("eng.league_cup").name == "Carabao Cup"
    assert competition_spec("eng.league_cup").kind == "DOMESTIC_CUP"


def test_sofascore_fixture_cup_filter_uses_the_domestic_registry():
    from backend.scraper.sofascore_fixtures import CUP_LEAGUES as SOFASCORE_CUPS
    from domestic_competitions import DOMESTIC_CUP_NAMES

    assert set(DOMESTIC_CUP_NAMES) <= SOFASCORE_CUPS


def test_national_team_competitions_are_included():
    """NT ikut _CUP_LEAGUES agar venue split di-blend (neutral venue)."""
    missing = sorted(_NT_COMPETITIONS - _CUP_LEAGUES)
    assert not missing, f"kompetisi NT hilang dari _CUP_LEAGUES: {missing}"


def test_set_is_exactly_the_union():
    """Tak ada nama tambahan yang diketik manual — kalau ada, itu drift baru."""
    assert _CUP_LEAGUES == set(CUP_LEAGUES) | _NT_COMPETITIONS


# ── KONTROL DISKRIMINATIF ────────────────────────────────────────────────────

def test_regular_leagues_are_not_cups():
    """Tanpa ini, "masukkan semua nama liga" juga lolos hijau — dan setiap laga
    liga kehilangan venue split-nya lewat blend 50%."""
    for league in ("Premier League", "La Liga", "Serie A", "Bundesliga",
                   "Brasileirão Série A", "MLS", "J1 League", "Liga BetPlay"):
        assert league in LEAGUES, f"prasyarat test: {league} harus liga terdaftar"
        assert league not in _CUP_LEAGUES, f"{league} bukan cup"


def test_cup_and_league_sets_do_not_overlap_on_regular_leagues():
    """Liga reguler (LEAGUES minus cup minus NT) tak boleh satu pun jadi cup."""
    regular = set(LEAGUES) - set(CUP_LEAGUES) - set(NT_COMPETITIONS)
    assert regular, "prasyarat: harus ada liga reguler"
    assert not (regular & _CUP_LEAGUES)


# ── Regresi spesifik yang memicu perbaikan ───────────────────────────────────

def test_us_open_cup_spelling_actually_used_by_data_is_covered():
    """`US Open Cup` (ejaan yang dipakai 78 laga di DB) dulu TIDAK ada di daftar;
    yang ada `U.S. Open Cup` (0 laga). Keduanya harus tercakup."""
    assert "US Open Cup" in _CUP_LEAGUES
    assert "U.S. Open Cup" in _CUP_LEAGUES


@pytest.mark.parametrize("cup", [
    "Copa do Brasil", "Copa Argentina", "Copa Colombia", "Copa Chile",
    "King's Cup", "Scottish Cup", "KNVB Cup", "Belgian Cup", "Taça de Portugal",
])
def test_previously_missing_cups_are_covered(cup):
    assert cup in CUP_LEAGUES, f"prasyarat: {cup} harus terdaftar di registri ingest"
    assert cup in _CUP_LEAGUES


def test_downstream_consumers_see_the_same_set():
    """`forward_eval` mengambil set ini lewat import tak langsung — kalau ia
    membaca salinan lain, drift-nya kembali tanpa terlihat."""
    from backend.core.eval.forward_eval import _get_cup_leagues
    assert _get_cup_leagues() == _CUP_LEAGUES


# ── Salinan KETIGA: model_scope_router ───────────────────────────────────────

def test_router_domestic_cup_is_derived_too():
    """`model_scope_router._DOMESTIC_CUP` dulu berisi 7 cup manual dengan komentar
    "Keep in sync" — komentar bukan mekanisme. Akibatnya 35 cup jatuh ke
    UNKNOWN_SCOPE_BLOCKED dan tak terjangkau audit."""
    from backend.core.prediction.model_scope_router import _DOMESTIC_CUP, _CONTINENTAL_CLUB
    assert _DOMESTIC_CUP == frozenset(CUP_LEAGUES) - _CONTINENTAL_CLUB


@pytest.mark.parametrize("cup", [
    "Copa do Brasil", "Copa Colombia", "King's Cup", "US Open Cup", "Scottish Cup",
])
def test_router_no_longer_blocks_registered_domestic_cups(cup):
    from backend.core.prediction.model_scope_router import resolve_model_scope_by_competition
    assert resolve_model_scope_by_competition(cup)["model_scope"] == "domestic_cup"


@pytest.mark.parametrize("comp,scope", [
    ("Champions League", "continental_club"),
    ("CONMEBOL Libertadores", "continental_club"),
    ("Premier League", "domestic_league"),
    ("FIFA World Cup", "national_team"),
])
def test_router_other_scopes_unchanged(comp, scope):
    """KONTROL: derivasi tak boleh menyeret kontinental/liga/NT jadi domestic_cup.
    Cabang kontinental diperiksa LEBIH DULU — inilah yang menjaganya."""
    from backend.core.prediction.model_scope_router import resolve_model_scope_by_competition
    assert resolve_model_scope_by_competition(comp)["model_scope"] == scope


def test_router_does_not_import_service_layer():
    """Larangan lama tetap berlaku: core tak boleh bergantung ke service layer.
    Yang diimpor `scraper.espn` — modul DAUN, dan test di bawah menguncinya."""
    import inspect
    from backend.core.prediction import model_scope_router as R
    imports = [ln.strip() for ln in inspect.getsource(R).splitlines()
               if ln.strip().startswith(("import ", "from "))]
    offending = [ln for ln in imports if "backend.services" in ln]
    assert not offending, f"core mengimpor service layer: {offending}"


def test_espn_registry_stays_a_leaf_module():
    """Derivasi di atas hanya aman selama `espn.py` tak mengimpor `backend.*`.
    Begitu ia melakukannya, impor core→scraper bisa melahirkan siklus."""
    import inspect
    from backend.scraper import espn
    backend_imports = [
        ln.strip() for ln in inspect.getsource(espn).splitlines()
        if ln.strip().startswith(("import backend", "from backend"))
    ]
    assert not backend_imports, f"espn.py bukan lagi modul daun: {backend_imports}"
