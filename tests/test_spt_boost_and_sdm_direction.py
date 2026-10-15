"""Dua cacat dari audit log predict 2026-08-02 (match 23565 Odense–Sønderjyske).

**Bug 1 — `[SC-SPT]` boost yang MENGHUKUM.** `min(conf + boost, 0.70)` dikenakan
ke HASIL penjumlahan, jadi begitu `conf_btts` sudah di atas 0.70 cabang boost
justru memotong (terukur: `0.760 + 0.024 → 0.700`, net −0.06). Fitur set-piece
jadi menghukum tepat di match yang ancaman bola matinya kuat, dan log berbunyi
"+0.024" sambil menampilkan angka yang TURUN.

**Bug 2 — `[SDM]` membandingkan dua semantik berbeda.** `_sdm_direction` = siapa
LEBIH KUAT menurut L*; `ah_side` = sisi yang DITARUHI, dan cabang draw-safety
(`|margin| < 0.5`) sengaja memilih underdog. Menyamakan keduanya membuat SDM
selalu melapor CONFLICT saat draw-safety fire — padahal L* dan margin sepakat.
SDM adalah metrik SHADOW untuk menilai "apakah L* lebih sering benar daripada
arah LLM", jadi salah hitung di sini membuat evaluasinya tak terpakai.

Catatan 2026-09-07: cabang draw-safety itu sudah DIPENSIUNKAN dari produksi
(`model_margin_direction_v1`) dan kini hanya terjangkau lewat arm diagnostik
`legacy_underdog_diagnostic`. Perbandingan `_sdm_direction` vs `_margin_dir`
TIDAK berubah — yang berubah cuma frekuensi divergensinya, jadi kasus divergen
di bawah direplay lewat arm itu supaya kontrolnya tak jadi vacuous.
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.services.market_service import _python_select_markets

_SDM_RE = re.compile(
    r"\[SDM\].*L\*=(?P<lstar>[+-][\d.]+).*SDM_dir=(?P<sdm>\w+).*"
    r"Margin_dir=(?P<mdir>\w+) \(margin=(?P<margin>[+-][\d.]+)\).*"
    r"\| (?P<tag>AGREE|CONFLICT) \| AH_bet_side=(?P<bet>\w+)"
)


def _poisson(*, p_yes=50.0, margin=0.2, ah_table=None, lh=1.3, la=1.1):
    return {
        "p1x2": {"home": 45.0, "draw": 28.0, "away": 27.0},
        "p_btts": {"yes": p_yes},
        "ou_table": {"1.5": 70.0, "2.5": 45.0, "3.5": 22.0},
        "at_table": {}, "ah_table": ah_table or {}, "eu_table": {},
        "lambda_home": lh, "lambda_away": la,
        "expected_margin": margin,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 12.0,          # ≥8% → cabang cross-market flip tak fire
    }


def _run(pdata, **kw):
    return _python_select_markets(
        poisson_data=pdata, market_odds=None, h2h=[], turn1_verdict="",
        home_team="TeamA", away_team="TeamB", match_league="Premier League",
        n_home_matches=30, n_away_matches=30, **kw,
    )


# ── Bug 1: boost tak boleh menurunkan ────────────────────────────────────────

_SPT_KW = dict(
    home_sc_features={"spt": 2.854}, away_sc_features={"spt": 2.539},
    home_aerial_def=45.0, away_aerial_def=45.0,
)


def test_spt_boost_never_lowers_btts_confidence(caplog):
    """Boost tak boleh menurunkan confidence — diukur DI LANGKAHNYA.

    Versi pertama test ini membandingkan `confidence` AKHIR antara run ber-SPT
    dan tanpa-SPT. Itu **tidak diskriminatif**: cap hilir (early-season, Platt,
    re-enforce) mengompres kedua arm ke nilai yang sama, jadi assert-nya LOLOS
    juga untuk implementasi lama yang memotong 0.760→0.700. Terbukti saat uji
    diskriminatif — dan gejalanya sama persis dengan match 23565 di produksi,
    yang BTTS finalnya 0.562 di kedua arm.

    Jadi properti yang benar-benar dijaga harus dibaca di titik operasinya:
    `conf_after >= conf_before` pada baris `[SC-SPT]` itu sendiri.
    """
    with caplog.at_level(logging.INFO, logger="backend.services.market_service"):
        _run(_poisson(p_yes=85.0, lh=2.35, la=1.86),
             home_xga_pm=1.4, away_xga_pm=1.4, **_SPT_KW)
    line = next((r.message for r in caplog.records if "[SC-SPT]" in r.message), None)
    assert line, "baris [SC-SPT] tak muncul — payload tak mengaktifkan boost"
    m = re.search(r"conf ([\d.]+)→([\d.]+)", line)
    assert m, line
    before, after = float(m.group(1)), float(m.group(2))
    assert before > 0.70, f"payload harus di ATAS plafon agar cacatnya terekspos: {line}"
    assert after >= before, f"SPT boost MENURUNKAN confidence: {line}"


def test_spt_boost_still_raises_when_below_ceiling(caplog):
    """Jangan over-fix: di bawah plafon 0.70, boost tetap HARUS menaikkan.

    Diukur DI LANGKAHNYA (`conf x→y` pada baris `[SC-SPT]`), bukan pada confidence
    akhir arm ber-SPT vs tanpa-SPT: cap hilir (cross-market narrow 0.57 / Platt /
    re-enforce) memampatkan kedua arm ke nilai yang SAMA, sehingga perbandingan akhir
    lolos untuk implementasi yang mematikan boost — kelas yang sama dengan pelajaran
    yang sudah ditulis di test di atas (match 23565: 0.562 di kedua arm).
    """
    pdata = _poisson(p_yes=58.0)
    with caplog.at_level(logging.INFO, logger="backend.services.market_service"):
        _run(pdata, home_xga_pm=1.2, away_xga_pm=1.2, **_SPT_KW)
    line = next((r.message for r in caplog.records if "[SC-SPT]" in r.message), None)
    assert line, "baris [SC-SPT] tak muncul — payload tak mengaktifkan boost"
    m = re.search(r"conf ([\d.]+)→([\d.]+)", line)
    assert m, line
    before, after = float(m.group(1)), float(m.group(2))
    assert before < 0.70, f"payload harus DI BAWAH plafon untuk kontrol ini: {line}"
    assert after > before, f"SPT boost tidak menaikkan confidence: {line}"


def test_spt_log_reports_applied_delta_not_intended_boost(caplog):
    """Log tak boleh mengklaim '+0.024' sambil menurunkan angka."""
    with caplog.at_level(logging.INFO, logger="backend.services.market_service"):
        _run(_poisson(p_yes=85.0, lh=2.35, la=1.86),
             home_xga_pm=1.4, away_xga_pm=1.4, **_SPT_KW)
    line = next((r.message for r in caplog.records if "[SC-SPT]" in r.message), None)
    assert line, "baris [SC-SPT] tak muncul"
    assert "diterapkan=" in line, line
    m = re.search(r"conf ([\d.]+)→([\d.]+) .*diterapkan=([+-][\d.]+)", line)
    assert m, line
    before, after, applied = float(m.group(1)), float(m.group(2)), float(m.group(3))
    assert after >= before, line
    assert abs((after - before) - applied) < 1e-3, f"delta log ≠ delta nyata: {line}"


# ── Bug 2: SDM membandingkan arah-kekuatan, bukan sisi taruhan ───────────────

# ah_table: P(Home cover L) naik seiring L → crossover 50% di L* < 0 (Home kuat).
_AH_HOME_STRONG = {"-1.00": 30.0, "-0.50": 45.0, "0.00": 60.0, "+0.50": 72.0}
_AH_AWAY_STRONG = {"-0.50": 28.0, "0.00": 40.0, "+0.50": 55.0, "+1.00": 68.0}


def _sdm_line(caplog, pdata, **kw):
    with caplog.at_level(logging.INFO, logger="backend.services.market_service"):
        _run(pdata, home_xga_pm=1.2, away_xga_pm=1.2, **kw)
    return next((r.message for r in caplog.records if r.message.startswith("[SDM]")), None)


def test_sdm_agrees_when_lstar_and_margin_point_the_same_way(caplog):
    """Kasus match 23565: L* dan margin dua-duanya bilang Home → AGREE.

    Versi lama mencetak CONFLICT karena membandingkan `ah_side` (underdog Away,
    dipilih draw-safety) dengan arah-kekuatan L*.
    """
    line = _sdm_line(caplog, _poisson(margin=0.451, ah_table=_AH_HOME_STRONG))
    assert line, "baris [SDM] tak muncul"
    m = _SDM_RE.search(line)
    assert m, line
    assert float(m.group("lstar")) < 0 and float(m.group("margin")) > 0, line
    assert m.group("sdm") == "Home" and m.group("mdir") == "Home", line
    assert m.group("tag") == "AGREE", line


def test_sdm_reports_bet_side_separately_from_strength(caplog):
    """Sisi taruhan tetap tercatat TERPISAH dari arah kekuatan.

    Sejak `model_margin_direction_v1` (2026-09-07) arah taruhan produksi MENGIKUTI
    margin, jadi di arm default keduanya selalu sama dan uji ini tak lagi bisa
    membedakan "dilaporkan terpisah" dari "kebetulan sama". Kasus divergennya kini
    hanya hidup di arm diagnostik — dan justru itu yang harus tetap diuji: kalau
    kelak ada jalur yang lagi-lagi menyamakan kedua semantik, ia harus memerah di
    sini, bukan diam-diam lolos karena arm produksi memang tak pernah divergen.
    """
    line = _SDM_RE.search(_sdm_line(caplog, _poisson(margin=0.451, ah_table=_AH_HOME_STRONG)))
    assert line.group("bet") == "Home", line.group(0)
    assert line.group("mdir") == "Home", line.group(0)

    caplog.clear()
    legacy = _SDM_RE.search(_sdm_line(
        caplog, _poisson(margin=0.451, ah_table=_AH_HOME_STRONG),
        ah_direction_policy="legacy_underdog_diagnostic",
        legacy_diagnostic_authorized=True,
    ))
    assert legacy.group("bet") == "Away", legacy.group(0)
    assert legacy.group("mdir") == "Home", legacy.group(0)
    assert legacy.group("tag") == "AGREE", legacy.group(0)


def test_sdm_still_flags_real_conflict(caplog):
    """Kontrol: kalau L* dan margin BENAR-BENAR berlawanan → tetap CONFLICT.

    Tanpa ini, implementasi yang selalu mencetak AGREE juga akan lolos.
    """
    line = _sdm_line(caplog, _poisson(margin=0.451, ah_table=_AH_AWAY_STRONG))
    m = _SDM_RE.search(line or "")
    assert m, line
    assert float(m.group("lstar")) > 0, line          # L* bilang Away kuat
    assert m.group("sdm") == "Away" and m.group("mdir") == "Home", line
    assert m.group("tag") == "CONFLICT", line
