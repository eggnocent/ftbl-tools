"""Market ber-kebijakan tak boleh jadi Best Bet, di JALUR MANA PUN (2026-08-09).

DIPERBARUI 2026-08-17: `double_chance` bergabung dengan `1x2` & `eu_handicap`
(audit `_DC_EDGE_FLOOR` — floor-nya terbukti TERBALIK; bukti lengkap ada di
`core/betting_economics.py`). Konsekuensinya untuk file ini: DC dulu dipakai
sebagai KENDARAAN "market sehat" di empat test, dan kendaraan itu kini
ter-exclude. Kendaraannya diganti `btts` — yang diuji tetap sama persis
(market layak harus bisa menang; kanal dinamis hanya menahan yang disebut),
hanya vehicle-nya yang bukan lagi market ber-kebijakan.


LATAR: pengecualian ini lama ditegakkan secara STRUKTURAL — loop `_bb_scores` di
`market_service` hanya mengiterasi 4 market, jadi keduanya tak pernah jadi
kandidat. Ketika selektor robust-EV dipromosikan ke produksi
(`BEST_BET_SELECTOR_ARM=robust_ev_production`), ia membangun kandidat dari
KEENAM market dan hanya menyaring `gated` per-market. Di korpus `1x2` ter-gate
cuma 0,1% (4/3838) dan `eu_handicap` 1,4% — jadi pengecualiannya praktis lenyap:
terukur **3 dari 13** match upcoming keluar dengan `best_bet=eu_handicap`.

Akar masalahnya DUA DAFTAR untuk satu konsep: `_BB_HARD_EXCLUDED` lokal di
`_python_select_markets` dan tak pernah sampai ke selektor ekonomi. Kini keduanya
membaca `POLICY_EXCLUDED_MARKETS` di `backend/core/betting_economics.py`.

Yang dikunci di sini:
  1. konstanta kebijakan berisi PERSIS market-market itu — dan market sehat
     TIDAK ikut di dalamnya (tanpa kontrol kedua, memperbarui literalnya saja
     akan meloloskan "kecualikan semuanya")
  2. selektor ekonomi TIDAK PERNAH mengembalikannya sebagai `best`, bahkan ketika
     EV-nya paling besar  ← kontrol terpenting
  3. market yang layak TETAP bisa terpilih ← kontrol diskriminatif; tanpa ini,
     implementasi yang memblokir SEMUANYA juga lolos hijau
  4. market yang diblokir tetap TERLIHAT di diagnostik (analisis tak hilang)
  5. jalur legacy `_BB_HARD_EXCLUDED` membaca sumber yang SAMA (anti-drift)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.core.betting_economics import POLICY_EXCLUDED_MARKETS  # noqa: E402
from backend.services.best_bet_economics_service import build_economic_shadow  # noqa: E402


def _result(**markets):
    """Bentuk minimal `result` yang dibaca `build_economic_shadow`."""
    base = {
        "poisson_probs": {
            "total_distribution": {"0": 0.10, "1": 0.20, "2": 0.30, "3": 0.25, "4": 0.15},
            "margin_distribution": {"-2": 0.10, "-1": 0.20, "0": 0.30, "1": 0.25, "2": 0.15},
        },
    }
    base.update(markets)
    return base


# Harga sengaja dibuat SANGAT murah supaya EV-nya jelas paling besar — kalau guard
# lepas, market ini pasti menang argmax dan test-nya memerah.
_EU_RICH = {"side": "Home", "line": 1.0, "entry_odds": 5.00,
            "model_pct": 80.0, "quote_source": "exact_ladder", "execution_status": "EXECUTABLE", "gated": False}
_1X2_RICH = {"prediction": "Home", "model_pct": 80.0, "entry_odds": 5.00,
             "quote_source": "market_odds_exact", "execution_status": "EXECUTABLE", "gated": False}
# Kendaraan "market sehat". Dulu `double_chance`; sejak 2026-08-17 DC ikut
# ter-exclude kebijakan, jadi vehicle-nya harus market yang benar-benar layak —
# kalau tidak, kontrol diskriminatifnya berubah jadi tautologi.
_BTTS_OK = {"prediction": "Yes", "model_pct": 70.0, "entry_odds": 1.60,
            "quote_source": "exact_btts", "execution_status": "EXECUTABLE", "gated": False}

_OBSERVED = {"fetched_at": "2026-08-14T00:00:00+00:00"}


def test_policy_constant_is_exactly_these_three_markets():
    """Kunci isi konstanta — supaya market tak bisa ditambah/dibuang diam-diam."""
    assert POLICY_EXCLUDED_MARKETS == frozenset({"1x2", "eu_handicap", "double_chance"})


@pytest.mark.parametrize("market", ["over_under", "asian_handicap", "btts"])
def test_healthy_markets_are_not_in_the_policy(market):
    """KONTROL: tanpa ini, mengecualikan SEMUA market juga lolos test di atas
    kalau seseorang sekadar memperbarui literalnya."""
    assert market not in POLICY_EXCLUDED_MARKETS


# ── 2. KONTROL TERPENTING: tak pernah jadi `best` walau EV terbesar ──────────

def test_eu_handicap_never_wins_even_with_the_largest_ev():
    d = build_economic_shadow(_result(eu_handicap=dict(_EU_RICH)), _OBSERVED)
    assert (d.get("best") or {}).get("market") != "eu_handicap"


def test_1x2_never_wins_even_with_the_largest_ev():
    d = build_economic_shadow(
        _result(**{"1x2": dict(_1X2_RICH)}),
        {**_OBSERVED, "h2h": {"home": 5.00, "draw": 4.00, "away": 3.00}},
    )
    assert (d.get("best") or {}).get("market") != "1x2"


def test_excluded_market_does_not_win_over_an_eligible_one():
    """EU dihargai jauh lebih baik dari BTTS — BTTS tetap yang harus menang.

    Garis EU sengaja `-1.0`, BUKAN `+1.0`: `_eu_contract` memetakan `+1.0` ke
    `contract_key` `dc:1x` — identik dengan Double Chance — sehingga keduanya
    ter-DEDUP dan DC menang tanpa guard apa pun ikut bekerja. Versi pertama test
    ini memakai `+1.0` dan karena itu tetap hijau saat guard dilepas: lolos
    karena alasan yang salah.
    """
    # `_eu_contract` menurunkan probabilitas dari MARGIN DISTRIBUTION, bukan dari
    # `model_pct` — jadi fixture harus membuat EU benar-benar menarik lewat margin,
    # kalau tidak EV-nya negatif dan test lolos tanpa guard ikut bekerja (itu yang
    # terjadi di versi kedua test ini).
    eu_deep = {**_EU_RICH, "line": -1.0}
    payload = _result(eu_handicap=eu_deep, btts=dict(_BTTS_OK))
    payload["poisson_probs"]["margin_distribution"] = {
        "-1": 0.05, "0": 0.10, "1": 0.25, "2": 0.60,   # P(Home −1) = 0.60 → EV +2.0u
    }
    d = build_economic_shadow(payload, _OBSERVED)
    best = d.get("best")
    assert best is not None, "tak ada kandidat sama sekali — fixture tak menguji apa pun"
    assert best["market"] == "btts"


# ── 3. KONTROL DISKRIMINATIF: yang layak tetap bisa menang ──────────────────

def test_eligible_market_is_still_selectable():
    """Tanpa test ini, implementasi yang memblokir SEMUA market juga lolos hijau."""
    d = build_economic_shadow(
        _result(btts=dict(_BTTS_OK)), _OBSERVED
    )
    best = d.get("best")
    assert best is not None and best["market"] == "btts"


# ── 4. tetap terlihat di diagnostik ─────────────────────────────────────────

def test_blocked_market_is_reported_not_silently_dropped():
    """Analisis tak boleh hilang — yang dilarang cuma KELAYAKAN jadi taruhan."""
    d = build_economic_shadow(_result(eu_handicap=dict(_EU_RICH)), _OBSERVED)
    unsupported = d.get("unsupported_markets") or {}
    assert "eu_handicap" in unsupported
    assert "POLICY_EXCLUDED_MARKET" in unsupported["eu_handicap"]


# ── 5. anti-drift: jalur legacy membaca sumber yang SAMA ────────────────────

def test_legacy_path_reads_the_same_policy_source():
    """Dua daftar untuk satu konsep adalah kelas bug yang berulang di repo ini.

    Dijaga di tingkat SUMBER: `market_service` harus menurunkan basis
    `_BB_HARD_EXCLUDED` dari konstanta bersama, bukan mengetik ulang literalnya.
    """
    import inspect

    import backend.services.market_service as ms

    src = inspect.getsource(ms)
    assert "_BB_HARD_EXCLUDED = set(POLICY_EXCLUDED_MARKETS)" in src, (
        "jalur legacy tidak lagi menurunkan exclusion dari sumber bersama"
    )
    assert '_BB_HARD_EXCLUDED = {"1x2", "eu_handicap"}' not in src, (
        "literal lama muncul kembali — dua sumber kebenaran"
    )


# ── 6. exclusion DINAMIS per-match lewat kanal `bb_excluded_markets` ─────────
# Exclusion yang terkumpul selama seleksi (guard prior AH, `Away +0.50`,
# `|line| ≥ 1.00`, gate conf no-xGA O/U, NT-guard) dulu HANYA ditegakkan jalur
# legacy `_bb_scores`; selektor robust-EV tak pernah melihatnya. Kanal gate
# `bb_excluded_markets` menutup itu — SENGAJA terpisah dari
# `best_bet_hard_eligible` yang di kode dinyatakan telemetri dan "must not be
# reused as a future gate".

def test_dynamic_exclusion_is_honoured():
    payload = _result(btts=dict(_BTTS_OK))
    payload["bb_excluded_markets"] = ["btts"]
    d = build_economic_shadow(payload, _OBSERVED)
    assert (d.get("best") or {}).get("market") != "btts"
    assert d["unsupported_markets"]["btts"] == ["BEST_BET_EXCLUDED_FOR_MATCH"]


def test_dynamic_and_policy_reasons_are_distinguishable():
    """Kebijakan tingkat-market vs penahanan per-match harus terbedakan di jejak."""
    payload = _result(btts=dict(_BTTS_OK), eu_handicap=dict(_EU_RICH))
    payload["bb_excluded_markets"] = ["btts", "eu_handicap"]
    d = build_economic_shadow(payload, _OBSERVED)
    um = d["unsupported_markets"]
    assert um["eu_handicap"] == ["POLICY_EXCLUDED_MARKET"]
    assert um["btts"] == ["BEST_BET_EXCLUDED_FOR_MATCH"]


def test_absent_channel_still_enforces_static_policy():
    """Pemanggil lama & unit test mengirim `result` minimal — kebijakan tetap jalan."""
    payload = _result(eu_handicap=dict(_EU_RICH))
    assert "bb_excluded_markets" not in payload
    d = build_economic_shadow(payload, _OBSERVED)
    assert (d.get("best") or {}).get("market") != "eu_handicap"


def test_dynamic_channel_does_not_block_untouched_markets():
    """KONTROL: hanya market yang DISEBUT yang tertahan, bukan semuanya."""
    payload = _result(btts=dict(_BTTS_OK))
    # Daftar ini sengaja TIDAK memuat kendaraannya. Saat vehicle-nya masih
    # `double_chance`, daftar lamanya `["over_under","btts"]` aman; sesudah
    # vehicle jadi `btts`, daftar itu ikut menahan kendaraannya sendiri dan test
    # berubah jadi kontradiksi, bukan kontrol.
    payload["bb_excluded_markets"] = ["over_under", "asian_handicap"]
    d = build_economic_shadow(payload, _OBSERVED)
    best = d.get("best")
    assert best is not None and best["market"] == "btts"
