"""Permukaan Best Bet direkam ke forward-eval — menutup celah pengukuran.

MASALAH: exclusion dinamis (`Away +0.50`, `|line| ≥ 1.00`, guard prior AH, dst.)
hanya masuk `_BB_HARD_EXCLUDED` dan `best_bet_hard_exclusion_reasons`; ia TIDAK
menyentuh `result["gated"]`. Karena tabel forward-eval hanya merekam `is_gated`,
baris yang di-exclude dari best-bet tampak IDENTIK dengan baris yang lolos —
sehingga ROI permukaan yang benar-benar direkomendasikan tak bisa dihitung, dan
setiap gate BB-only yang dipasang berikutnya buta efeknya.

Yang dikunci di sini:
  1. kanal tidak ada → JANGAN mengaku `bb_excluded=False`. Ini inti kebenarannya,
     bukan detail gaya: baris lama yang tak terekam BUKAN bukti rekomendasi, jadi
     ia harus jadi bucket terpisah, bukan digabung ke "recommendable".
  2. kanal ada → `bb_excluded` + daftar mentahnya terekam.
  3. `bb_excluded` dan `gated` adalah dua status berbeda dan tak boleh saling
     menimpa (yang pertama = "bukan kandidat best-bet, analisisnya tetap berdiri";
     yang kedua = "tak ada estimasi terkalibrasi").
  4. loader menurunkan permukaan dari JSON, termasuk fallback telemetri AH untuk
     baris yang lebih lama dari kanal ini.
  5. `evaluate_picks` memisahkan bucket-nya, dan tak menampilkan seksi kosong
     untuk aturan hipotetis yang memang tak punya permukaan best-bet.
  6. END-TO-END: keluaran `_python_select_markets` benar-benar sampai ke
     `entry_debug_json`. Tanpa uji ini, seluruh perubahan bisa jadi no-op yang
     tetap hijau karena helper-nya hanya mengembalikan dict kosong.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.best_bet_surface import bb_surface_debug, bb_surface_from_debug  # noqa: E402
from backend.core.eval.market_rule_backtest import evaluate_picks, render  # noqa: E402
from backend.models.database import Base, Match, Prediction  # noqa: E402
from backend.services.market_service import _python_select_markets  # noqa: E402

# ── 1. helper: kanal ada vs tidak ada ────────────────────────────────────────

def test_absent_channel_records_nothing_not_false():
    """Kanal tak ada → dict KOSONG.

    Kalau di sini `{"bb_excluded": False}` yang keluar, seluruh baris lama akan
    terhitung sebagai "direkomendasikan" — mengubah ketiadaan data jadi klaim.
    """
    assert bb_surface_debug({}, "asian_handicap") == {}
    assert bb_surface_debug(None, "asian_handicap") == {}
    assert bb_surface_debug({"best_bet": {}}, "asian_handicap") == {}


def test_absent_channel_reads_back_as_none_not_false():
    assert bb_surface_from_debug({}) is None
    assert bb_surface_from_debug(None) is None
    assert bb_surface_from_debug({"bb_excluded": None}) is None


def test_present_channel_records_bool_and_raw_list():
    result = {"bb_excluded_markets": ["over_under", "asian_handicap", "over_under"]}
    assert bb_surface_debug(result, "asian_handicap") == {
        "bb_excluded": True,
        "bb_excluded_markets": ["asian_handicap", "over_under"],
    }
    assert bb_surface_debug(result, "btts")["bb_excluded"] is False
    assert bb_surface_from_debug({"bb_excluded": False}) is False
    assert bb_surface_from_debug({"bb_excluded": True}) is True


# ── 2. loader: turunkan permukaan dari JSON ──────────────────────────────────

def _row(debug):
    return SimpleNamespace(entry_debug_json=debug)


def test_loader_prefers_channel_over_ah_telemetry():
    from backend.tools.audit_pipeline_picks import _best_bet_surface

    # Kanal ada dan bilang di-exclude → telemetri AH yang menyatakan sebaliknya
    # TIDAK boleh menang: kanal gate adalah otoritasnya.
    excluded, selected = _best_bet_surface(_row({
        "bb_excluded": True, "best_bet_hard_eligible": True, "best_bet_selected": True,
    }))
    assert excluded is True and selected is True


def test_loader_falls_back_to_ah_telemetry_for_old_rows():
    from backend.tools.audit_pipeline_picks import _best_bet_surface

    assert _best_bet_surface(_row({"best_bet_hard_eligible": False}))[0] is True
    assert _best_bet_surface(_row({"best_bet_hard_eligible": True}))[0] is False
    # Tanpa keduanya → tetap tak diketahui, bukan False.
    assert _best_bet_surface(_row({"quote_source": "exact_spreads_ladder"})) == (None, None)
    assert _best_bet_surface(_row(None)) == (None, None)


def test_loader_rejects_unknown_surface():
    from backend.tools.audit_pipeline_picks import load_pipeline_picks
    with pytest.raises(ValueError):
        load_pipeline_picks(None, surface="whatever")


# ── 2b. pemulihan retroaktif dari snapshot replay (jalur O/U) ────────────────

def test_snapshot_recovers_surface_when_eval_did_not_record_it():
    """O/U lama tak punya kanal di tabel eval, tapi snapshot replay menyimpannya.

    Tanpa jalur ini seluruh arsip O/U tetap `unrecorded` dan gate O/U mustahil
    dinilai dari tabel eval — persis celah yang mau ditutup.
    """
    from backend.tools.audit_pipeline_picks import _best_bet_surface

    published = {"bb_excluded_markets": ["1x2", "over_under"],
                 "best_bet": {"market": "asian_handicap"}}
    assert _best_bet_surface(_row({}), published=published, market="over_under") == (True, False)
    published_ok = {"bb_excluded_markets": ["1x2"], "best_bet": {"market": "over_under"}}
    assert _best_bet_surface(_row({}), published=published_ok, market="over_under") == (False, True)


def test_snapshot_without_the_key_is_unrecorded_not_recommendable():
    from backend.tools.audit_pipeline_picks import _best_bet_surface

    assert _best_bet_surface(_row({}), published={"best_bet": {}}, market="over_under")[0] is None
    assert _best_bet_surface(_row({}), published=None, market="over_under") == (None, None)
    # `market` tak diberikan → tak ada nama kanal yang bisa dicocokkan.
    assert _best_bet_surface(_row({}), published={"bb_excluded_markets": ["over_under"]}) == (None, None)


def test_recorded_channel_beats_snapshot():
    """Kanal yang direkam eval adalah otoritas; snapshot hanya pemulihan."""
    from backend.tools.audit_pipeline_picks import _best_bet_surface

    published = {"bb_excluded_markets": ["over_under"]}
    assert _best_bet_surface(_row({"bb_excluded": False}), published=published,
                             market="over_under") == (False, None)
    assert _best_bet_surface(_row({"bb_selected": True, "bb_excluded": False}),
                             published=published, market="over_under") == (False, True)
    # Nama lama (telemetri AH) tetap terbaca untuk baris yang lebih tua.
    assert _best_bet_surface(_row({"best_bet_selected": True}))[1] is True


def test_helper_records_bb_selected_only_when_best_bet_is_known():
    """`bb_selected` ditulis bila `best_bet` ada; kalau tidak, jangan mengklaim."""
    result = {"bb_excluded_markets": ["1x2"], "best_bet": {"market": "over_under"}}
    assert bb_surface_debug(result, "over_under")["bb_selected"] is True
    assert bb_surface_debug(result, "asian_handicap")["bb_selected"] is False
    # Disuppress → tak ada pemenang → False adalah klaim yang benar.
    suppressed = {"bb_excluded_markets": [], "best_bet": None}
    assert bb_surface_debug(suppressed, "over_under")["bb_selected"] is False
    # Tanpa `best_bet` sama sekali → jangan mengklaim apa pun.
    assert "bb_selected" not in bb_surface_debug({"bb_excluded_markets": []}, "over_under")


# ── 3. evaluate_picks: pemisahan bucket ──────────────────────────────────────

def _pick(profit, *, bb_excluded=None, bb_selected=None):
    from backend.core.eval.market_rule_backtest import SettledPick
    return SettledPick(
        market="spreads", selection="home", odds=2.0, profit=profit, implied=0.5,
        bookmaker="1xBet", match_date=datetime(2026, 8, 1),
        bb_excluded=bb_excluded, bb_selected=bb_selected,
    )


def test_surface_buckets_are_disjoint_and_include_unrecorded():
    picks = [
        _pick(+1.0, bb_excluded=False),
        _pick(-1.0, bb_excluded=False, bb_selected=True),
        _pick(-1.0, bb_excluded=True),
        _pick(-1.0),                       # tak terekam
    ]
    surface = evaluate_picks(picks, label="x")["by_surface"]
    assert surface["recommendable"]["n"] == 2
    assert surface["bb_excluded"]["n"] == 1
    assert surface["unrecorded"]["n"] == 1
    assert surface["bb_selected"]["n"] == 1
    # disjoint: jumlahnya sama dengan populasi
    assert sum(surface[k]["n"] for k in ("recommendable", "bb_excluded", "unrecorded")) == 4


def test_rules_without_surface_do_not_print_the_section():
    """`backtest()` menilai aturan hipotetis → tak ada permukaan; seksi harus absen."""
    result = evaluate_picks([_pick(+1.0), _pick(-1.0)], label="aturan")
    assert result["by_surface"] == {}
    assert "permukaan best-bet" not in render(result)


def test_section_printed_when_surface_recorded():
    result = evaluate_picks([_pick(+1.0, bb_excluded=False)], label="pipeline")
    text = render(result)
    assert "permukaan best-bet" in text and "recommendable" in text


# ── 4. end-to-end: kanal benar-benar sampai ke entry_debug_json ──────────────

MARGIN_DIST = {"-2": 0.10, "-1": 0.20, "0": 0.28, "1": 0.24, "2": 0.18}
FULL_TABLE = {
    "+0.25": 58.0, "+0.50": 62.0, "+0.75": 66.0, "+1.00": 70.0,
    "-0.25": 42.0, "-0.50": 38.0, "-0.75": 34.0, "-1.00": 30.0, "+0.00": 50.0,
}
NEAR_LADDER = [
    {"line": 0.0, "home": 1.61, "away": 2.30, "implied_home": 0.558, "implied_away": 0.442},
    {"line": -0.25, "home": 1.80, "away": 2.10, "implied_home": 0.525, "implied_away": 0.475},
]
STRONG_TABLE = {
    "-1.50": 45.0, "-1.25": 55.0, "-1.00": 62.0, "-0.75": 68.0, "-0.50": 74.0,
    "-0.25": 80.0, "+0.00": 85.0, "+0.25": 89.0, "+0.50": 92.0, "+0.75": 95.0,
}
STRONG_MARGIN_DIST = {
    "-3": 0.01, "-2": 0.03, "-1": 0.10, "0": 0.18, "1": 0.24,
    "2": 0.24, "3": 0.14, "4": 0.06,
}
SHALLOW_LADDER = [
    {"line": -0.50, "home": 1.90, "away": 2.00, "implied_home": 0.51, "implied_away": 0.49},
]


def _poisson(table, margin, margin_dist, *, p1x2=None, lambdas=(1.3, 1.1)):
    return {
        "p1x2": p1x2 or {"home": 40.0, "draw": 25.0, "away": 35.0},
        "p_btts": {"yes": 45.0},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": table, "eu_table": {},
        "lambda_home": lambdas[0], "lambda_away": lambdas[1],
        "expected_margin": margin, "margin_distribution": margin_dist,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}], "p_1_1_pct": 10.0,
    }


def _select(poisson, ladder):
    return _python_select_markets(
        poisson_data=poisson, market_odds=({"spreads_lines": ladder} if ladder else None),
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    # `expire_on_commit=False`: baris dibaca SETELAH helper men-commit dan session
    # lokalnya dilepas, jadi atributnya harus tetap ter-load.
    return sessionmaker(bind=engine, expire_on_commit=False)()


def _ah_entry(poisson, ladder):
    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = _session()
    now = datetime(2026, 8, 9, 10, 0, 0)
    match = Match(home_team="Home", away_team="Away", league="Championship",
                  match_date=now + timedelta(minutes=10), status="scheduled")
    session.add(match)
    session.commit()
    result = _select(poisson, ladder)
    session.add(Prediction(match_id=match.id, prediction_type="asian_handicap",
                           prediction_value="x"))
    session.commit()
    entry = capture_entry_snapshot(session, match=match, result=result,
                                   market_odds={"spreads_lines": ladder}, captured_at=now)
    return result, entry


def test_ah_entry_records_excluded_surface_end_to_end(monkeypatch):
    """Garis level di-gate → kanal gate harus memuat `asian_handicap` DAN JSON
    harus merekamnya, supaya baris ini tak lagi tersamar sebagai rekomendasi."""
    import backend.services.market_service as ms
    monkeypatch.setattr(ms, "_AH_NEAR_LEVEL_GATE_CFG", 1)

    result, entry = _ah_entry(_poisson(FULL_TABLE, 0.20, MARGIN_DIST), NEAR_LADDER)
    assert "bb_excluded_markets" in result, "kanal gate tak ada di keluaran selektor"
    assert "asian_handicap" in result["bb_excluded_markets"]
    debug = entry.entry_debug_json
    assert debug["bb_excluded"] is True
    assert "asian_handicap" in debug["bb_excluded_markets"]


def test_ah_entry_records_recommendable_surface_end_to_end():
    """Kontrol diskriminatif: garis 0,50 yang lolos → `bb_excluded` HARUS False.

    Tanpa pasangan ini, implementasi yang selalu menulis `True` juga lolos.
    """
    result, entry = _ah_entry(
        _poisson(STRONG_TABLE, 1.40, STRONG_MARGIN_DIST,
                 p1x2={"home": 70.0, "draw": 18.0, "away": 12.0}, lambdas=(2.4, 0.6)),
        SHALLOW_LADDER)
    assert "asian_handicap" not in result["bb_excluded_markets"]
    debug = entry.entry_debug_json
    assert debug["bb_excluded"] is False
    # Daftarnya TIDAK kosong — kebijakan tingkat-market (`1x2`, `btts`, dst.)
    # selalu ada di sana. Yang diuji cuma bahwa AH bukan bagiannya.
    assert "asian_handicap" not in debug["bb_excluded_markets"]


@pytest.mark.parametrize("excluded,expected", [(["over_under"], True), (["asian_handicap"], False)])
def test_ou_entry_records_surface_with_the_right_market_name(excluded, expected):
    """Nama market di kanal adalah `over_under`, bukan label tabel (`totals`).

    Salah nama → `bb_excluded` selalu False dan celahnya diam-diam terbuka lagi,
    jadi pemetaan ini layak dikunci.
    """
    from backend.services.ou_forward_evaluation_service import capture_entry_snapshot as ou_entry

    session = _session()
    now = datetime(2026, 8, 9, 10, 0, 0)
    match = Match(home_team="H", away_team="A", league="Championship",
                  match_date=now + timedelta(minutes=10), status="scheduled")
    session.add(match)
    session.commit()
    result = {"over_under": {"prediction": "Over", "line": 2.5},
              "bb_excluded_markets": excluded}
    odds = {"totals_lines": [{"line": 2.5, "over": 1.95, "under": 1.95,
                              "implied_over": 0.50, "implied_under": 0.50}]}
    row = ou_entry(session, match=match, result=result, market_odds=odds, captured_at=now)
    assert row.entry_debug_json["bb_excluded"] is expected
    assert row.entry_debug_json["bb_excluded_markets"] == excluded


def test_gated_and_bb_excluded_are_separate_states():
    """Dua status berbeda, dan tak boleh saling menimpa.

    Pick garis level di-gate (conf 0.52) SEKALIGUS di-exclude dari BB; pick 0,50
    lolos keduanya. Kalau exclusion BB dipaksa menulis `gated`, pick yang lolos
    BB pun akan tampak "tak ada estimasi" — itu perubahan perilaku produksi.
    """
    near = _select(_poisson(FULL_TABLE, 0.20, MARGIN_DIST), NEAR_LADDER)["asian_handicap"]
    strong = _select(_poisson(STRONG_TABLE, 1.40, STRONG_MARGIN_DIST,
                              p1x2={"home": 70.0, "draw": 18.0, "away": 12.0},
                              lambdas=(2.4, 0.6)), SHALLOW_LADDER)["asian_handicap"]
    assert near["gated"] is True and strong["gated"] is False
    assert "AH_NEAR_LEVEL_LINE_NO_EDGE" in near["best_bet_hard_exclusion_reasons"]
    assert near["confidence"] == 0.52 and strong["confidence"] > 0.52
