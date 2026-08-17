"""Tiga cacat di jalur keputusan best bet (2026-08-17).

Ditemukan saat menelusuri kenapa pipeline mengeluarkan NOL best bet di 34 laga.
Penyebab dominannya ternyata odds basi (`ODDS_STALE_AFTER_HOURS = 24`; laga yang
diperiksa ber-odds 333 jam) — itu guard yang bekerja BENAR. Tapi dalam perjalanan
menelusurinya, tiga hal ini yang membuat penelusurannya jauh lebih sulit dari
seharusnya, dan dua di antaranya bisa membuang taruhan yang sah.

(1) FALLBACK `entry_odds` TAK PERNAH JATUH KE `odds`

    row.get("entry_odds", row.get("odds")) is not None

`dict.get(key, default)` memakai default hanya bila kunci TIDAK ADA. Baris
kandidat ekonomi SELALU menyertakan `entry_odds`, kadang bernilai None — jadi
`odds` yang terisi tak pernah dipakai dan kandidatnya terbuang tanpa jejak.
Terukur di match 46440: `entry_odds=None`, `odds=1.311`.

Hari ini termaskir karena kandidat itu juga `eligible=False`. Ia jadi
load-bearing begitu ada kandidat `eligible=True` ber-`entry_odds` kosong.

(2) DIAGNOSTIK TAK PERNAH SAMPAI KE PEMANGGIL

`out` dirakit kunci-per-kunci dari `result`, dan `best_bet_economics` /
`best_bet_selector` / `best_bet_selection_status` / `deepseek_best_bet` tak
pernah ikut disalin. Log mencetak `arm=deepseek status=DEEPSEEK_PENDING`
sementara respons tak punya kuncinya sama sekali — NO_BET tampak tanpa sebab,
dan probe pertama saya terbaca kontradiktif karenanya.

(3) ABSTAIN DI-LOG SEBAGAI ERROR

`logger.error("failed closed: no executable candidate selected")` terbaca
seperti malfungsi provider. Padahal saat tak ada kandidat, provider TIDAK PERNAH
dihubungi. Dipisahkan lewat TIPE (`NoBetAbstention`), bukan cocok-string pesan —
mencocokkan teks error adalah kelas kerapuhan yang sudah berulang di repo ini.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.services.deepseek_best_bet_service import (  # noqa: E402
    NoBetAbstention,
    executable_candidates,
    select_validated_candidate,
)


def _row(**over) -> dict:
    base = {
        "market": "double_chance",
        "selection": "X2",
        "eligible": True,
        "economics_status": "AVAILABLE",
        "market_candidate_id": "cand-1",
        "entry_odds": 1.90,
        "odds": 1.90,
    }
    base.update(over)
    return base


def _diag(*rows) -> dict:
    return {"candidates": list(rows)}


# ── 1. Fallback harga ────────────────────────────────────────────────────────

def test_entry_odds_none_falls_back_to_odds():
    """Inti bug: kunci ADA tapi kosong, dan `odds` yang sah ikut terbuang."""
    row = _row(entry_odds=None, odds=1.311)
    assert len(executable_candidates(_diag(row))) == 1


def test_premise_old_get_default_would_have_dropped_it():
    """Kunci PREMIS bug-nya, bukan cuma perbaikannya.

    Kalau suatu saat kandidat berhenti menyertakan `entry_odds` bernilai None,
    test ini memerah dan memberi tahu bahwa bentuk lama sudah tak berbahaya —
    lebih baik daripada diam-diam menjaga guard untuk masalah yang sudah hilang.
    """
    row = _row(entry_odds=None, odds=1.311)
    assert "entry_odds" in row                       # kuncinya ADA
    assert row.get("entry_odds", row.get("odds")) is None   # …dan default tak dipakai


def test_entry_odds_present_is_preferred():
    """KONTROL: `entry_odds` yang terisi tetap yang dipakai, bukan `odds`."""
    assert len(executable_candidates(_diag(_row(entry_odds=2.4, odds=1.1)))) == 1


def test_both_prices_missing_is_excluded():
    """KONTROL: tanpa harga mana pun, kandidat TETAP dibuang.

    Tanpa ini, implementasi "selalu lolos" juga hijau dan filter harga mati.
    """
    assert executable_candidates(_diag(_row(entry_odds=None, odds=None))) == []


@pytest.mark.parametrize("bad", [
    {"eligible": False},
    {"eligible": None},
    {"economics_status": "UNAVAILABLE_STALE_QUOTE"},
    {"economics_status": "POLICY_EXCLUDED"},
    {"market_candidate_id": None},
    {"market_candidate_id": ""},
])
def test_other_filter_conditions_still_enforced(bad):
    """KONTROL: memperbaiki fallback harga tak boleh melonggarkan syarat lain."""
    assert executable_candidates(_diag(_row(**bad))) == []


def test_price_reaches_both_the_model_and_the_published_bet():
    """Filter SAJA tidak cukup — idiom yang sama ada di dua tempat lain.

    `_publish` menerbitkan `entry_odds` (harga yang dilihat user) dan
    `build_selection_messages` menyusun `odds` (harga yang dilihat DeepSeek saat
    memeringkat). Memperbaiki filter tanpa keduanya = kandidat lolos lalu
    disajikan TANPA harga, dan model memeringkat tanpa tahu harganya — fix
    setengah jalan yang justru lebih buruk daripada membuangnya.
    """
    from backend.services.deepseek_best_bet_service import build_selection_messages
    import json

    row = _row(entry_odds=None, odds=1.311)
    result: dict = {"double_chance": {"confidence": 0.7}}
    select_validated_candidate(
        result, _diag(row), chooser=lambda c: {"selected_candidate_id": "cand-1"},
    )
    assert result["best_bet"]["entry_odds"] == 1.311

    msgs = build_selection_messages("A", "B", [row])
    assert "1.311" in json.dumps(msgs), msgs


def test_rows_are_copied_not_aliased():
    """Kandidat dikembalikan sebagai salinan — pemanggil tak boleh bisa
    memutasi diagnostik aslinya lewat baris hasil filter."""
    row = _row()
    out = executable_candidates(_diag(row))[0]
    out["selection"] = "1X"
    assert row["selection"] == "X2"


# ── 2. Abstain vs kegagalan ──────────────────────────────────────────────────

def test_no_candidates_raises_abstention():
    result: dict = {}
    with pytest.raises(NoBetAbstention) as exc:
        select_validated_candidate(result, _diag(), chooser=lambda c: {})
    assert exc.value.reason == "NO_EXECUTABLE_CANDIDATE"
    assert result["best_bet"] is None
    assert result["deepseek_best_bet"]["reason"] == "NO_EXECUTABLE_CANDIDATE"


def test_deepseek_declining_is_an_abstention():
    result: dict = {}
    with pytest.raises(NoBetAbstention) as exc:
        select_validated_candidate(result, _diag(_row()), chooser=lambda c: {"no_bet": True})
    assert exc.value.reason == "DEEPSEEK_NO_BET"


def test_invalid_selected_candidate_is_NOT_an_abstention():
    """KONTROL TERPENTING di file ini.

    Provider yang menyebut id di luar daftar adalah PELANGGARAN KONTRAK, bukan
    keputusan untuk tidak bertaruh — ia harus tetap terbaca sebagai kegagalan
    dan tetap ter-log di level ERROR. Tanpa test ini, menjadikan SEMUA lemparan
    `NoBetAbstention` juga lolos hijau, dan kegagalan provider yang sesungguhnya
    akan tenggelam jadi baris INFO.
    """
    result: dict = {}
    with pytest.raises(ValueError) as exc:
        select_validated_candidate(
            result, _diag(_row()),
            chooser=lambda c: {"selected_candidate_id": "tidak-ada"},
        )
    assert not isinstance(exc.value, NoBetAbstention)
    assert result["deepseek_best_bet"]["reason"] == "INVALID_SELECTED_CANDIDATE"


def test_abstention_stays_a_valueerror_for_old_callers():
    """Kompatibilitas: pemanggil lama menangkapnya lewat `except ValueError`."""
    assert issubclass(NoBetAbstention, ValueError)
    assert isinstance(NoBetAbstention("X"), ValueError)


def test_valid_selection_is_published():
    """KONTROL arah sebaliknya: pilihan yang sah tetap terbit, bukan ikut abstain."""
    result: dict = {"double_chance": {"confidence": 0.7}}
    out = select_validated_candidate(
        result, _diag(_row()),
        chooser=lambda c: {"selected_candidate_id": "cand-1"},
    )
    assert out is not None
    assert result["best_bet"]["market"] == "double_chance"
    assert result["best_bet"]["selection"] == "X2"


# ── 3. Diagnostik ikut ke payload ────────────────────────────────────────────

_SERVICE = Path(__file__).resolve().parents[1] / "backend/services/prediction_service.py"


@pytest.mark.parametrize("key", [
    "best_bet_economics",
    "best_bet_selector",
    "best_bet_selection_status",
    "deepseek_best_bet",
])
def test_decision_trail_is_carried_into_the_payload(key):
    """Diperiksa di SUMBER: merakit `out` menuntut DB + jaringan.

    `out` dirakit kunci-per-kunci, jadi satu-satunya cara kunci ini hilang lagi
    adalah seseorang menghapus barisnya — dan itulah yang dijaga di sini.
    """
    src = _SERVICE.read_text()
    block = src[src.index("        out = {"):]
    block = block[:block.index("\n        }")]
    assert f'"{key}": result.get("{key}")' in block, block[:400]


def test_abstention_branch_does_not_overwrite_the_specific_reason():
    """Cabang abstain TIDAK boleh memanggil `fail_closed_deepseek`.

    Pemanggil di dalam sudah menulis alasan spesifik (`NO_EXECUTABLE_CANDIDATE`
    / `DEEPSEEK_NO_BET`); menimpanya dengan `DEEPSEEK_SELECTION_UNAVAILABLE`
    yang generik membuang satu-satunya keterangan kenapa tak ada taruhan —
    persis informasi yang fix (2) berusaha munculkan.
    """
    src = _SERVICE.read_text()
    start = src.index("except NoBetAbstention as _deepseek_abstain:")
    branch = src[start:src.index("except Exception as _deepseek_bb_err:", start)]
    # Buang komentar: yang dijaga KODE-nya. Versi pertama test ini memerah
    # gara-gara komentar penjelasnya sendiri menyebut `fail_closed_deepseek`.
    code = "\n".join(
        ln for ln in branch.splitlines() if not ln.lstrip().startswith("#")
    )
    assert "fail_closed_deepseek" not in code, code
    assert "logger.info" in code and "logger.error" not in code, code


def test_genuine_failure_branch_still_logs_at_error():
    """KONTROL: kegagalan sungguhan tetap ERROR + tetap fail-closed."""
    src = _SERVICE.read_text()
    start = src.index("except Exception as _deepseek_bb_err:")
    branch = src[start:start + 900]
    assert "fail_closed_deepseek" in branch
    assert "logger.error" in branch
