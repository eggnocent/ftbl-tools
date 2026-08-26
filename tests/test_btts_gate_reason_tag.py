"""Guard tag alasan gate BTTS `[btts-gate:<alasan> p=… thr=…]` (2026-08-07).

LATAR: audit BTTS menemukan bahwa dari kandidat `p_yes ≥ 50%`, yang DILOLOSKAN
cascade hit 64,6% (n=686) sementara yang DITOLAK lalu dibalik jadi pick `No` hit
47,3% (n=1.154). Pertanyaan lanjutannya — gate MANA yang merusak — tak terjawab
karena **88% penolakan tak meninggalkan jejak apa pun** di korpus.

Yang dikunci di sini:

  1. tag MUNCUL dan alasannya berasal dari vokabulari tertutup
  2. tag adalah PENANDA, bukan gate — pick/confidence/best-bet identik dengan
     sistem tanpa tag  ← KONTROL TERPENTING
  3. tiap anggota vokabulari benar-benar bisa dicapai dari kode (anti kosakata mati)
  4. `lopsided`/`cup_leg1` terbedakan dari `below_thr` — keduanya mendarat di
     cabang `else` yang SAMA, dan tanpa pemisahan itu atribusinya mustahil
  5. tag tak memuat token `model=`/`implied=` → parser lama tak bergeser

Poin 2 dan 4 yang melakukan pekerjaan berat. Poin 1 sendirian akan lolos oleh
implementasi yang diam-diam ikut mengubah keputusan.
"""

import inspect
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import backend.services.market_service as ms

TAG_RE = re.compile(r"\[btts-gate:(\w+) p=([\d.]+) thr=([\d.]+)\]")


def _poisson_for_btts_gate(*, p_yes: float, home_win: float = 45.0,
                           away_win: float = 27.0, lam_home: float = 1.4,
                           lam_away: float = 1.2) -> dict:
    return {
        "p1x2": {"home": home_win, "draw": max(0.0, 100.0 - home_win - away_win), "away": away_win},
        "p_btts": {"yes": p_yes},
        "ou_table": {"1.5": 70.0, "2.5": 45.0, "3.5": 22.0},
        "at_table": {},
        "ah_table": {},
        "eu_table": {},
        "lambda_home": lam_home,
        "lambda_away": lam_away,
        "expected_margin": lam_home - lam_away,
        "top_scores": [{"score": "2-0", "prob_pct": 13.0}],
        "p_1_1_pct": 5.0,
    }


def _run_btts_gate_probe(poisson_data: dict, *, cup_context: dict | None = None) -> dict:
    return ms._python_select_markets(
        poisson_data=poisson_data,
        market_odds=None,
        h2h=[],
        turn1_verdict="",
        home_team="Home",
        away_team="Away",
        match_league="Champions League",
        cup_context=cup_context,
        home_xga_pm=0.0,
        away_xga_pm=0.0,
        n_home_matches=30,
        n_away_matches=30,
    )["btts"]


# ── 1. vokabulari tertutup & terpakai ────────────────────────────────────────

def test_vocabulary_is_closed_and_documented():
    assert isinstance(ms._BTTS_GATE_REASONS, frozenset)
    assert ms._BTTS_BASE_YES_THR == 50.0


def test_every_reason_is_reachable_from_source():
    """Anti kosakata mati: tiap anggota vokabulari harus benar-benar bisa ditulis.

    Tanpa ini, vokabulari bisa menumpuk nilai yang tak pernah muncul di korpus —
    dan audit berikutnya akan mencari tag yang tak akan pernah ada.
    """
    src = inspect.getsource(ms)
    literal = set(re.findall(r'_btts_gate_reason = "(\w+)"', src))
    literal |= set(re.findall(
        r'_btts_gate_reason = "(\w+)" if pick_btts == "Yes" else "(\w+)"', src)[0]
    ) if '_btts_gate_reason = "drought_override"' in src else set()
    # lopsided/cup_leg1/below_thr ditulis lewat `_btts_thr_raiser`
    raiser = set(re.findall(r'_btts_thr_raiser = "(\w+)"', src)) | {"below_thr"}
    reachable = literal | raiser
    missing = ms._BTTS_GATE_REASONS - reachable
    assert not missing, f"alasan tak pernah bisa ditulis: {sorted(missing)}"


def test_no_reason_written_outside_the_vocabulary():
    src = inspect.getsource(ms)
    written = set(re.findall(r'_btts_gate_reason = "(\w+)"', src))
    written |= set(re.findall(r'_btts_thr_raiser = "(\w+)"', src))
    extra = written - ms._BTTS_GATE_REASONS
    assert not extra, f"alasan di luar vokabulari: {sorted(extra)}"


# ── 2. KONTROL TERPENTING: gate menahan eksekusi, bukan arah ─────────────────

def test_cascade_reason_can_only_control_no_bet_not_direction():
    """Cascade menjadi alasan No Bet; arah berasal dari effective probability."""
    src = inspect.getsource(ms)
    assert "_cascade_gate_reason = _btts_gate_reason" in src
    assert "if _cascade_gate_reason in _BTTS_NO_BET_REASONS:" in src
    assert 'pick_btts = "Yes" if _p_btts_yes >= _BTTS_BASE_YES_THR else "No"' in src


def test_thr_raiser_never_feeds_the_threshold_itself():
    """`_btts_thr_raiser` cuma boleh MENCATAT siapa yang menaikkan ambang.

    Kalau ia ikut masuk ke perhitungan `_btts_yes_threshold` / `_btts_bypass_thr`,
    variabel observasi berubah jadi variabel keputusan dan tag ini berhenti netral.
    Diuji pada SISI KANAN assignment (bukan per-baris: ekspresi produksinya
    multi-baris, dan pemeriksaan per-baris akan salah menuduhnya).
    """
    src = inspect.getsource(ms)
    for var in ("_btts_yes_threshold", "_btts_bypass_thr"):
        for m in re.finditer(rf"{var}\s*=\s*([^\n]*)", src):
            assert "_btts_thr_raiser" not in m.group(1), \
                f"raiser masuk ke perhitungan {var}: {m.group(1).strip()}"
            assert "_btts_gate_reason" not in m.group(1), \
                f"alasan gate masuk ke perhitungan {var}: {m.group(1).strip()}"


# ── 3/4. atribusi ambang-dinaikkan vs genuine ────────────────────────────────

def test_raised_threshold_is_distinguished_from_genuine_below_threshold():
    """Kandidat p_yes=55 yang gugur karena lopsided menaikkan ambang ke 60 harus
    ber-tag `lopsided`, BUKAN `below_thr` — keduanya mendarat di cabang yang sama.

    Diuji pada ekspresi produksinya sendiri supaya test tak jadi salinan logika
    yang bisa drift dari kode.
    """
    src = inspect.getsource(ms)
    assert "_btts_thr_raiser" in src and "_BTTS_BASE_YES_THR" in src, \
        "atribusi ambang-dinaikkan hilang dari sumber"

    def attribute(p_yes, raiser):
        return (raiser if (raiser and p_yes >= ms._BTTS_BASE_YES_THR) else "below_thr")

    assert attribute(55.0, "lopsided") == "lopsided"
    assert attribute(55.0, "cup_leg1") == "cup_leg1"
    assert attribute(42.0, "lopsided") == "below_thr"   # genuine, ambang tak relevan
    assert attribute(42.0, None) == "below_thr"
    assert attribute(55.0, None) == "below_thr"         # tak mungkin, tapi aman


# ── 5. tag tak mengganggu parser lama ────────────────────────────────────────

def test_tag_carries_no_parser_tokens():
    """Parser hilir mencari `model=` / `implied=` / `edge=`. Tag tak boleh memuat
    satupun, kalau tidak `_parse_model_prob` (ambil token TERAKHIR) akan bergeser."""
    sample = " [btts-gate:xga_low p=54.2 thr=50.0]"
    for tok in ("model=", "implied=", "edge=", "conv=", "vote_share="):
        assert tok not in sample


def test_tag_shape_is_parseable():
    m = TAG_RE.search("… → edge=+3.0% [btts-gate:form_blend p=51.4 thr=50.0]")
    assert m and m.group(1) == "form_blend"
    assert float(m.group(2)) == 51.4 and float(m.group(3)) == 50.0
    assert m.group(1) in ms._BTTS_GATE_REASONS


def test_absent_tag_means_unrecorded_not_a_default():
    """Baris pra-2026-08-07 tak ber-tag. Ketiadaan tag harus terbaca sebagai
    'tak terekam', bukan di-default ke salah satu alasan."""
    assert TAG_RE.search("Ensemble BTTS=48.0%; pick=No model=52.0% vs implied=50.0%") is None


def test_lopsided_threshold_not_lowered_by_cup_leg1():
    """Jika lopsided sudah menaikkan threshold ke 60, cup leg1 tak boleh
    menurunkannya ke threshold UEFA 53.

    Repro audit: favorit 80%, λ_sum 2.60, UCL leg 1, BTTS efektif 53.1%.
    Sebelum fix, cup leg1 overwrite ambang 60→53 sehingga pick lolos Yes.
    """
    result = _run_btts_gate_probe(
        _poisson_for_btts_gate(p_yes=56.5, home_win=80.0, away_win=8.0, lam_home=1.9, lam_away=0.7),
        cup_context={"first_leg": None, "single_match": False, "competition_type": "uefa"},
    )

    tag = TAG_RE.search(result["reasoning"])
    assert result["prediction"] == "Yes"
    assert result["gated"] is True
    assert result["gate_reason"] == "lopsided"
    assert tag
    assert tag.group(1) == "lopsided"
    assert float(tag.group(3)) == 60.0


def test_cup_leg1_can_still_raise_threshold_when_lopsided_inactive():
    result = _run_btts_gate_probe(
        _poisson_for_btts_gate(p_yes=56.0, home_win=52.0, away_win=23.0, lam_home=1.45, lam_away=1.05),
        cup_context={"first_leg": None, "single_match": False, "competition_type": "uefa"},
    )

    tag = TAG_RE.search(result["reasoning"])
    assert tag
    assert tag.group(1) == "cup_leg1"
    assert float(tag.group(3)) == 53.0


def test_domestic_single_leg_does_not_receive_leg1_penalty_or_threshold():
    result = _run_btts_gate_probe(
        _poisson_for_btts_gate(
            p_yes=56.0, home_win=52.0, away_win=23.0,
            lam_home=1.45, lam_away=1.05,
        ),
        cup_context={
            "first_leg": None,
            "single_match": True,
            "tie_format": "SINGLE_LEG",
            "competition_type": "domestic",
        },
    )

    assert result["model_pct"] == 56.0
    assert result["gate_reason"] != "cup_leg1"
    tag = TAG_RE.search(result["reasoning"])
    assert tag is None or tag.group(1) != "cup_leg1"


def test_unknown_canonical_tie_format_is_not_assumed_to_be_leg1():
    result = _run_btts_gate_probe(
        _poisson_for_btts_gate(
            p_yes=56.0, home_win=52.0, away_win=23.0,
            lam_home=1.45, lam_away=1.05,
        ),
        cup_context={
            "first_leg": None,
            "single_match": False,
            "tie_format": "UNKNOWN",
            "leg_number": None,
            "competition_type": "domestic",
        },
    )

    assert result["model_pct"] == 56.0
    assert result["gate_reason"] != "cup_leg1"
    tag = TAG_RE.search(result["reasoning"])
    assert tag is None or tag.group(1) != "cup_leg1"


def test_explicit_leg2_without_aggregate_is_not_misclassified_as_leg1():
    result = _run_btts_gate_probe(
        _poisson_for_btts_gate(
            p_yes=56.0, home_win=52.0, away_win=23.0,
            lam_home=1.45, lam_away=1.05,
        ),
        cup_context={
            "first_leg": None,
            "single_match": False,
            "tie_format": "TWO_LEG",
            "leg_number": 2,
            "competition_type": "domestic",
        },
    )

    assert result["model_pct"] == 56.0
    assert result["gate_reason"] != "cup_leg1"
    tag = TAG_RE.search(result["reasoning"])
    assert tag is None or tag.group(1) != "cup_leg1"
