"""`double_chance` dikeluarkan dari best-bet (audit 2026-08-17).

BUKAN karena market-nya buruk — DC hit 70,7%, dan 87,8% saat pick 1x2 kita
sepakat dengan favorit pasar. Melainkan karena satu-satunya aturan seleksi yang
kita punya, `_DC_EDGE_FLOOR = 5.0`, berjalan TERBALIK. Terukur di 301 prediksi
DC ber-kuotasi (13 Jun-16 Agu), monoton di setiap ambang:

    edge >= 0   n=142  hit 66,2%   EV  −1,0%
    edge >= 5   n= 92  hit 57,6%   EV  −8,2%   <- floor lama
    edge >=10   n= 53  hit 43,4%   EV −23,7%
    edge >=15   n= 26  hit 34,6%   EV −32,7%

Leak-free memperkuat (edge>=5 -> 50,0% / EV −20,8%; edge<5 -> 90,7% / +16,9%),
dan di harga NYATA: edge>=5 ROI −22,4% (n=45) vs edge<5 +4,1% (n=72).

Sebabnya: model DC kita dikalahkan pasar (Brier 0,1781 vs 0,1395 leak-free), dan
"edge tinggi" praktis cuma label untuk 1x2 kontrarian (sepakat pasar n=181 hit
87,8%; beda dari pasar n=46 hit 45,7%) — sementara 1x2 kita hanya 42,6% akurat.

Yang dijaga di sini, dan kenapa masing-masing WAJIB:

  * DC tak lagi bisa memenangkan best-bet, TAPI tetap dihitung & dilaporkan —
    tanpa kontrol kedua, "hapus DC dari pipeline" juga lolos hijau dan kita
    kehilangan analisisnya, bukan cuma taruhannya.
  * exclusion lain tak ikut bergeser, dan market yang SEHAT tak ikut terbuang —
    tanpa itu, `POLICY_EXCLUDED_MARKETS = semua market` juga hijau.
  * killswitch benar-benar memulihkan arm lama (subprocess: konstanta dibaca
    saat import, jadi monkeypatch env di proses yang sama tak berpengaruh).
  * `_DC_EDGE_FLOOR` TETAP ada dan terpakai — ia perilaku arm legacy, bukan kode
    mati; menghapusnya membuat killswitch berbohong tentang apa yang dipulihkan.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.core.betting_economics import POLICY_EXCLUDED_MARKETS  # noqa: E402
from backend.services.market_service import _python_select_markets  # noqa: E402

REPO = Path(__file__).resolve().parents[1]

# Kuotasi DC yang membuat `edge` = +7,1pp — DI ATAS floor lama 5,0, jadi arm
# legacy PASTI memilihnya. Tanpa itu kedua arm sama-sama membuang DC dan test
# ini tak menguji apa pun.
DC_ODDS = {"1X": 1.55, "X2": 2.60, "12": 1.35}


def select(market_odds=None):
    return _python_select_markets(
        poisson_data={
            "p1x2": {"home": 55.0, "draw": 25.0, "away": 20.0},
            "p_btts": {"yes": 50.0},
            "ou_table": {"1.5": 80.0, "2.5": 55.0, "3.5": 28.0},
            "at_table": {}, "ah_table": {}, "eu_table": {},
            "lambda_home": 1.5, "lambda_away": 1.1, "expected_margin": 0.4,
            "top_scores": [{"score": "1-0", "prob_pct": 10.0}],
            "p_1_1_pct": 10.0,
        },
        market_odds=market_odds if market_odds is not None else {"double_chance": DC_ODDS},
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", home_xga_pm=1.2, away_xga_pm=1.2,
        n_home_matches=20, n_away_matches=20,
        home_form="W W D L W", away_form="D D D D D",
    )


def chosen_market(result) -> str | None:
    """Market yang MENANG seleksi legacy `conf × prior`, sebelum lapisan ekonomi.

    Dibaca dari `best_bet_suppressed` karena fixture sintetis tak membawa
    identitas kuotasi yang dituntut selektor ekonomi, sehingga `best_bet` akhir
    selalu None di kedua arm — dan menguji `best_bet` saja tak akan membedakan.
    """
    bb = result.get("best_bet")
    if isinstance(bb, dict) and bb.get("market"):
        return bb["market"]
    sup = result.get("best_bet_suppressed") or {}
    return (sup.get("candidate") or {}).get("market")


# ── 1. Kebijakan ─────────────────────────────────────────────────────────────

def test_dc_is_policy_excluded_by_default():
    assert "double_chance" in POLICY_EXCLUDED_MARKETS


def test_existing_exclusions_are_untouched():
    assert {"1x2", "eu_handicap"} <= POLICY_EXCLUDED_MARKETS


@pytest.mark.parametrize("market", ["over_under", "asian_handicap", "btts"])
def test_healthy_markets_are_not_excluded(market):
    """KONTROL: tanpa ini, mengecualikan SEMUA market juga lolos hijau."""
    assert market not in POLICY_EXCLUDED_MARKETS


# ── 2. Efek pada seleksi ─────────────────────────────────────────────────────

def test_dc_with_high_edge_no_longer_wins_best_bet():
    r = select()
    assert r["double_chance"]["edge"] >= 5.0        # premis: floor lama akan lolos
    assert chosen_market(r) != "double_chance"


def test_dc_is_still_computed_and_reported():
    """KONTROL: yang dilarang taruhannya, BUKAN analisisnya.

    Tanpa test ini, implementasi yang membuang DC dari pipeline juga hijau dan
    kita kehilangan satu market analisis tanpa ada yang memerah.
    """
    dc = select()["double_chance"]
    assert dc.get("prediction") in {"1X", "X2", "12"}
    assert dc.get("model_pct") is not None
    assert dc.get("edge") is not None
    assert dc.get("confidence") is not None


def test_other_markets_still_reported():
    r = select()
    for mk in ("1x2", "over_under", "asian_handicap", "btts", "eu_handicap"):
        assert mk in r, mk


# ── 3. Killswitch ────────────────────────────────────────────────────────────

_ARM_SCRIPT = textwrap.dedent(
    """
    import json, sys
    sys.path.insert(0, {repo!r})
    from backend.core.betting_economics import POLICY_EXCLUDED_MARKETS as P
    from backend.services.market_service import _python_select_markets
    r = _python_select_markets(
        poisson_data={{"p1x2": {{"home": 55.0, "draw": 25.0, "away": 20.0}},
                      "p_btts": {{"yes": 50.0}},
                      "ou_table": {{"1.5": 80.0, "2.5": 55.0, "3.5": 28.0}},
                      "at_table": {{}}, "ah_table": {{}}, "eu_table": {{}},
                      "lambda_home": 1.5, "lambda_away": 1.1,
                      "expected_margin": 0.4,
                      "top_scores": [{{"score": "1-0", "prob_pct": 10.0}}],
                      "p_1_1_pct": 10.0}},
        market_odds={{"double_chance": {{"1X": 1.55, "X2": 2.60, "12": 1.35}}}},
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", home_xga_pm=1.2, away_xga_pm=1.2,
        n_home_matches=20, n_away_matches=20,
        home_form="W W D L W", away_form="D D D D D")
    bb = r.get("best_bet")
    mk = bb.get("market") if isinstance(bb, dict) and bb.get("market") else \
         ((r.get("best_bet_suppressed") or {{}}).get("candidate") or {{}}).get("market")
    print(json.dumps({{"policy": sorted(P), "chosen": mk,
                      "dc_edge": r["double_chance"].get("edge")}}))
    """
).format(repo=str(REPO))


def _run_arm(legacy: bool) -> dict:
    import json
    env = dict(os.environ)
    # Konstanta dibaca saat IMPORT, jadi harus proses terpisah — monkeypatch env
    # di proses yang sama tak akan berpengaruh dan test-nya akan lolos palsu.
    if legacy:
        env["DC_BEST_BET_LEGACY"] = "1"
    else:
        env.pop("DC_BEST_BET_LEGACY", None)
    out = subprocess.run([sys.executable, "-c", _ARM_SCRIPT], env=env,
                         capture_output=True, text=True, cwd=str(REPO), timeout=180)
    assert out.returncode == 0, out.stderr[-1500:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_legacy_arm_restores_dc_as_best_bet():
    arm = _run_arm(legacy=True)
    assert "double_chance" not in arm["policy"]
    assert arm["dc_edge"] >= 5.0
    assert arm["chosen"] == "double_chance"


def test_default_arm_in_subprocess_does_not_choose_dc():
    """Pasangan kontrol: perbedaannya benar-benar dari flag, bukan dari harness."""
    arm = _run_arm(legacy=False)
    assert "double_chance" in arm["policy"]
    assert arm["dc_edge"] >= 5.0          # input IDENTIK dengan arm legacy
    assert arm["chosen"] != "double_chance"


def test_legacy_arm_still_excludes_1x2_and_eu():
    """Killswitch hanya memulihkan DC — tak boleh membuka exclusion lain."""
    assert {"1x2", "eu_handicap"} <= set(_run_arm(legacy=True)["policy"])


# ── 4. Arm legacy bukan kode mati ────────────────────────────────────────────

def test_edge_floor_is_retained_and_reachable():
    """`_DC_EDGE_FLOOR` harus tetap ada DAN masih menggerbangi sesuatu.

    Kalau ia dihapus atau dilewati tanpa syarat, `DC_BEST_BET_LEGACY=1` akan
    memulihkan DC TANPA gerbang apa pun — killswitch-nya lalu berbohong tentang
    perilaku yang dipulihkannya.
    """
    src = (REPO / "backend/services/market_service.py").read_text()
    assert "_DC_EDGE_FLOOR = 5.0" in src
    assert "elif _dc_edge < _DC_EDGE_FLOOR:" in src


def test_policy_branch_does_not_blame_the_edge():
    """Saat DC ter-exclude oleh KEBIJAKAN, lognya tak boleh menyalahkan edge.

    Menyalahkan angka yang bukan penyebabnya membuat audit korpus berikutnya
    salah membaca kenapa DC tak pernah jadi best bet.
    """
    src = (REPO / "backend/services/market_service.py").read_text()
    start = src.index('if "double_chance" in POLICY_EXCLUDED_MARKETS:')
    branch = src[start:src.index("elif _dc_edge < _DC_EDGE_FLOOR:", start)]
    code = "\n".join(l for l in branch.splitlines() if not l.lstrip().startswith("#"))
    assert "POLICY_EXCLUDED_MARKET" in code
    assert "edge=" not in code, code
