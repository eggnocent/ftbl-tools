"""Self-consistency vote Turn 1 — mode SHADOW.

Kenapa ini ada: conviction Turn 1 praktis mati. Jalur logprobs empiris kolaps
(`p_pick`~1.0 di hampir semua panggilan → `conv_src=logprobs_degenerate`), sehingga
gate yang bergantung padanya (Home-skeptic butuh `!= "lean"`, Scenario D) sebenarnya
disetir keyword-matching self-report. Diuji 2026-08-05: membalik urutan field schema
TIDAK menolong (0/5 non-degenerate di KEDUA urutan) → degenerasi itu properti model.
Yang terbukti diskriminatif: menjalankan Turn 1 N× dan memakai sebaran vote (match
ambigu pecah 0.57, match timpang bulat 1.00).

Suite ini menjaga LIMA invariant:
  1. SHADOW = tak menyetir apa pun — pick/conviction/confidence identik dgn tanpa vote
  2. Gating benar (toggle off / no-persist / FAST_PREDICT / tanpa Turn 1 → tak sampling)
  3. `vote_share` diukur terhadap pick KANONIK, bukan pemenang vote
  4. Kegagalan sampling tak menjatuhkan prediksi, dan tetap terekam (bukan hilang senyap)
  5. Tag TIDAK mengklaim `conv_src=vote_*` selama shadow (itu akan membohongi audit korpus)
"""
import re
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from backend.services import llm_service as ls
from backend.services.market_service import _python_select_markets


# ─── 3. vote_share diukur terhadap pick KANONIK ────────────────────────────────

def test_vote_share_measures_agreement_with_canonical_not_vote_winner():
    """Keputusan desain KONVIKSI-SAJA: yang diukur ketidakpastiannya adalah pick yang
    BENAR-BENAR dipakai produksi (temp 0.1), bukan pemenang voting. Kalau ini tertukar,
    angkanya mendeskripsikan bet yang tak pernah dipasang."""
    counts = {"Home": 3, "Draw": 6, "Away": 1}   # pemenang vote = Draw
    # kanonik Home → share HARUS 3/10, bukan 6/10 (share pemenang)
    assert ls._vote_share_for(counts, "Home", n_ok=10) == 0.3
    assert ls._vote_share_for(counts, "Draw", n_ok=10) == 0.6


def test_vote_share_uses_n_ok_not_n_samples():
    """Sampel gagal keluar dari PENYEBUT — kalau tidak, kegagalan API terbaca sebagai
    'ketidakpastian model', dua hal yang sama sekali berbeda."""
    counts = {"Home": 6, "Draw": 0, "Away": 0}
    assert ls._vote_share_for(counts, "Home", n_ok=6) == 1.0   # 6/6, bukan 6/10


def test_vote_share_none_when_no_successful_sample():
    assert ls._vote_share_for({"Home": 0, "Draw": 0, "Away": 0}, "Home", n_ok=0) is None
    assert ls._vote_share_for({"Home": 5}, None, n_ok=5) is None


# ─── 4. Kegagalan sampel dihitung, tak dilempar ────────────────────────────────

def test_sampling_counts_failures_without_raising(monkeypatch):
    """Shadow TIDAK BOLEH menjatuhkan prediksi produksi. Sampel gagal ditelan dan
    dihitung; nol sampel sukses pun tetap mengembalikan struktur (rasio gagal terukur)."""
    calls = {"n": 0}

    def _fake(**kwargs):
        calls["n"] += 1
        if calls["n"] % 2 == 0:
            raise RuntimeError("API 500 (simulasi)")
        return ('{"pick_1x2": "Home"}', None)

    monkeypatch.setattr(ls, "chat_structured_logprobs", _fake)
    out = ls._sample_turn1_votes(
        model="deepseek-v4-flash", messages=[{"role": "user", "content": "x"}],
        n=6, temperature=0.3, want_logprobs=True)
    assert out["n_samples"] == 6
    assert out["n_ok"] + out["n_failed"] == 6
    assert out["n_failed"] > 0
    assert out["counts"]["Home"] == out["n_ok"]


def test_sampling_treats_unparseable_pick_as_failure(monkeypatch):
    """Output valid-JSON tapi pick di luar enum = data rusak, bukan vote. Kalau
    dihitung sebagai vote, distribusinya tercemar diam-diam."""
    monkeypatch.setattr(ls, "chat_structured_logprobs",
                        lambda **kw: ('{"pick_1x2": "Maybe"}', None))
    out = ls._sample_turn1_votes(
        model="m", messages=[{"role": "user", "content": "x"}],
        n=4, temperature=0.3, want_logprobs=True)
    assert out["n_failed"] == 4 and out["n_ok"] == 0


def test_sampling_preserves_want_logprobs_from_canonical(monkeypatch):
    """`want_logprobs` diteruskan apa adanya, BUKAN di-hardcode False: di dialek
    DeepSeek, False merutekan ke strict tool-calling (/beta) yang BEDA dari
    json_object+hint yang dipakai kanonik. Sampel lewat jalur berbeda mengukur
    perilaku berbeda → perbandingan vote-vs-kanonik jadi tak berarti."""
    seen = []
    monkeypatch.setattr(ls, "chat_structured_logprobs",
                        lambda **kw: (seen.append(kw), ('{"pick_1x2": "Home"}', None))[1])
    ls._sample_turn1_votes(model="m", messages=[{"role": "user", "content": "x"}],
                           n=3, temperature=0.3, want_logprobs=True)
    assert all(k["want_logprobs"] is True for k in seen)
    assert all(k["options"]["temperature"] == 0.3 for k in seen)
    assert all(k["json_schema"] is ls._TURN1_SCHEMA for k in seen), \
        "schema sampel HARUS identik dgn kanonik"
    assert all(k["allow_thinking"] is False for k in seen), \
        "probe harus non-thinking agar temperature menjadi treatment yang efektif"


# ─── 1 & 5. Shadow tak menyetir apa pun; tag tak berbohong ─────────────────────

_TAG_RE = re.compile(
    r"\[t1:(?P<arm>[\w+]+) conv_src=(?P<src>\w+) conv_pick=(?P<pick>[\w-]+)"
    r"(?: vote_share=(?P<share>[\d.]+))?\]"
)


def _poisson():
    return {
        "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0},
        "p_btts": {"yes": 50.0},
        "ou_table": {"1.5": 70.0, "2.5": 38.0, "3.5": 18.0},
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": 1.3, "lambda_away": 1.1,
        "expected_margin": 0.2,
        "top_scores": [{"score": "1-0", "prob": 9.0}],
    }


def _run(**kw):
    base = dict(
        turn1_1x2="Home", turn1_1x2_conv="lean",
        turn1_arm="structured+logprobs", turn1_conv_src="logprobs_degenerate",
    )
    base.update(kw)
    res = _python_select_markets(
        poisson_data=_poisson(), market_odds=None, h2h=[],
        turn1_verdict="Home advantage", home_team="TeamA", away_team="TeamB",
        match_league="Premier League",
        home_xga_pm=1.0, away_xga_pm=1.0,
        n_home_matches=20, n_away_matches=20,
        **base,
    )
    return res["1x2"]


def test_vote_share_absent_from_tag_when_not_sampled():
    """Baris tanpa sampling tak boleh mendapat field vote_share — ketiadaan tag =
    'tak diukur', bukan di-default ke tebakan."""
    r = _run()["reasoning"]
    m = _TAG_RE.search(r)
    assert m and m.group("share") is None, r


def test_vote_share_present_in_tag_when_sampled():
    r = _run(turn1_vote_share=0.7)["reasoning"]
    m = _TAG_RE.search(r)
    assert m and m.group("share") == "0.70", r


def test_tag_does_not_claim_vote_drove_conviction_in_shadow():
    """INVARIANT KRITIS: selama shadow, conviction tetap disetir sumber lama. Menulis
    `conv_src=vote_*` akan membohongi audit korpus tentang apa yang menggerakkan
    keputusan — persis kelas kesalahan yang bikin `conv=` vs `conv_pick` dulu tertukar."""
    r = _run(turn1_vote_share=0.7, turn1_conv_src="logprobs_degenerate")["reasoning"]
    m = _TAG_RE.search(r)
    assert m.group("src") == "logprobs_degenerate"
    assert "vote_shadow" not in r and "conv_src=vote" not in r


def test_vote_share_is_marker_only_does_not_change_decisions():
    """Shadow = nol pengaruh. Selain tag-nya sendiri, output HARUS identik byte-per-byte;
    kalau vote ikut menggerakkan pick/confidence, ia berhenti jadi alat ukur dan jadi
    variabel perlakuan."""
    base = _run()
    voted = _run(turn1_vote_share=0.7)
    assert base["prediction"] == voted["prediction"]
    assert base["confidence"] == voted["confidence"]
    assert _TAG_RE.sub("", voted["reasoning"]).strip() == \
           _TAG_RE.sub("", base["reasoning"]).strip()


@pytest.mark.parametrize("share", [0.0, 0.35, 1.0])
def test_vote_share_extremes_still_do_not_move_confidence(share):
    """Termasuk di ujung — share 0.0 (semua sampel MELAWAN pick kanonik) tetap tak
    menurunkan confidence selama shadow."""
    assert _run(turn1_vote_share=share)["confidence"] == _run()["confidence"]


# ─── 2. Gating ────────────────────────────────────────────────────────────────

def _gate(mode, use_llm, persist, fast, backtest):
    """Replika ekspresi gating produksi — dijaga sinkron oleh
    test_gating_expression_matches_production_source di bawah."""
    return bool(
        mode in ("shadow", "shadow+backtest")
        and (not backtest or mode == "shadow+backtest")
        and use_llm and persist and not fast
    )


@pytest.mark.parametrize("mode,use_llm,persist,fast,backtest,expected", [
    ("shadow",          True,  True,  False, False, True),   # normal produksi
    ("off",             True,  True,  False, False, False),  # killswitch
    ("shadow",          False, True,  False, False, False),  # tanpa Turn 1 → tak ada pick kanonik
    ("shadow",          True,  False, False, False, False),  # no-persist → data dibuang
    ("shadow",          True,  True,  True,  False, False),  # FAST_PREDICT
    # Backtest: `shadow` TIDAK ikut (bulk run tak boleh diam-diam jadi 11 panggilan
    # per match — terukur ~82s vs ~8s), `shadow+backtest` eksplisit BARU ikut.
    ("shadow",          True,  True,  False, True,  False),
    ("shadow+backtest", True,  True,  False, True,  True),
    ("shadow+backtest", True,  True,  False, False, True),   # tetap jalan di produksi
])
def test_gating_matrix(mode, use_llm, persist, fast, backtest, expected):
    """`persist` jadi syarat karena shadow yang tak tersimpan = membayar N panggilan
    untuk NOL data (pola sama `(persist or mode=='on')` di blok context_brief).
    `not backtest` jadi syarat karena `backtest_25.py` juga persist=True — tanpa ini
    setiap regenerasi korpus diam-diam melipatgandakan biaya 10×."""
    assert _gate(mode, use_llm, persist, fast, backtest) is expected


def test_gating_expression_matches_production_source():
    """Guard anti-drift: kalau ekspresi gating di prediction_service diubah, matriks
    di atas berhenti mendeskripsikan produksi dan diam-diam menguji fiksi."""
    import inspect
    from backend.services import prediction_service as ps
    src = inspect.getsource(ps.PredictionService.predict_by_match_id)
    assert 'os.getenv("TURN1_VOTE_SHADOW", "shadow")' in src
    assert '_vote_mode in ("shadow", "shadow+backtest")' in src
    assert '(not backtest or _vote_mode == "shadow+backtest")' in src
    assert "use_llm_turn1 and persist and not _fast_predict" in src


# ─── Snapshot append-only ─────────────────────────────────────────────────────

def test_snapshot_is_append_only_across_regenerations():
    """Re-run prediksi match yang sama menambah BARIS, tak menimpa — pelajaran langsung
    dari `Match.ai_analysis` yang ditimpa tiap regenerasi sampai 37 dari 53 saran tak
    bisa dievaluasi."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from datetime import datetime
    from backend.models.database import Base, Turn1VoteSnapshot

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    for share in (0.7, 0.4):
        db.add(Turn1VoteSnapshot(
            match_id=123, generated_at=datetime.now(), n_samples=10,
            temperature=0.3, canonical_pick="Home", vote_share=share))
    db.commit()
    rows = db.query(Turn1VoteSnapshot).filter_by(match_id=123).all()
    assert len(rows) == 2
    assert sorted(r.vote_share for r in rows) == [0.4, 0.7]


def test_snapshot_records_failure_rather_than_dropping_it():
    """Baris ber-error TETAP ditulis: kegagalan sampling adalah data (rasio gagal ikut
    terukur), bukan sesuatu yang hilang diam-diam dari korpus."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from datetime import datetime
    from backend.models.database import Base, Turn1VoteSnapshot

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    db.add(Turn1VoteSnapshot(
        match_id=9, generated_at=datetime.now(), n_samples=10,
        temperature=0.3, error="boom", vote_share=None))
    db.commit()
    row = db.query(Turn1VoteSnapshot).filter_by(match_id=9).one()
    assert row.error == "boom" and row.vote_share is None
