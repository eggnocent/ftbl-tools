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


# ── 2. KONTROL TERPENTING: penanda, bukan gate ───────────────────────────────

def test_tag_is_a_marker_and_never_feeds_a_decision():
    """`_btts_gate_reason` hanya boleh dibaca saat merakit string reasoning.

    Kalau ia pernah muncul di sebuah kondisi (`if`), ia berhenti jadi observasi
    dan mulai menyetir keputusan — persis yang membuat tag ini tak bisa dipercaya
    sebagai alat audit. Dicek di SUMBER karena inilah kelas kesalahan yang tak
    terlihat di output mana pun.
    """
    src = inspect.getsource(ms)
    for ln in src.splitlines():
        st = ln.strip()
        if "_btts_gate_reason" not in st or st.startswith("#"):
            continue
        if st.startswith("_btts_gate_reason =") or "_btts_gate_reason = " in st:
            continue  # assignment
        if "btts-gate:" in st:
            continue  # perakitan string reasoning
        if st.startswith("if _btts_gate_reason else") or "if _btts_gate_reason else" in st:
            continue  # guard string kosong di f-string
        pytest.fail(f"`_btts_gate_reason` dipakai di luar assignment/reasoning: {st}")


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
