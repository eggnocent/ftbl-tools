"""Observabilitas arm Turn 1 — tag `[t1:… conv_src=… conv_pick=…]` di reasoning 1x2.

Kenapa ini ada: jalur Turn 1 bisa TURUN DIAM-DIAM (structured gagal → fallback
legacy regex; logprobs ditolak → conviction jatuh ke self-report). Output tetap
keluar dan tak ada jejak apa pun di korpus, sehingga A/B model apa pun akan
menyalahkan/memuji model untuk efek yang sebenarnya berasal dari arm berbeda.
Ketemu saat cutover gpt-4o-mini→gpt-5.4-mini (2026-08-01).

Suite ini menjaga TIGA hal:
  1. tag hadir & well-formed saat arm dikirim, ABSEN saat tidak (kompat pemanggil lama)
  2. tag tidak mematahkan parser reasoning yang sudah ada
  3. `conv_pick` terbedakan dari `conv=` — dua sinyal conviction yang bisa berlawanan
"""
import re
import sys, os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.services.market_service import _python_select_markets

# Vocabulary yang boleh muncul. Dijaga sebagai kontrak: menambah arm baru tanpa
# memperbarui daftar ini akan menghasilkan nilai yang tak bisa ditafsirkan saat
# audit korpus berbulan-bulan kemudian.
ARMS = {"structured+logprobs", "structured", "legacy", "legacy_fallback",
        "single_shot", "off"}
CONV_SRCS = {"logprobs", "logprobs_degenerate", "self_report", "regex", "none"}

_TAG_RE = re.compile(r"\[t1:(?P<arm>[\w+]+) conv_src=(?P<src>\w+) conv_pick=(?P<pick>[\w-]+)\]")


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
    res = _python_select_markets(
        poisson_data=_poisson(), market_odds=None, h2h=[],
        turn1_verdict="Home advantage", home_team="TeamA", away_team="TeamB",
        match_league="Premier League",
        home_xga_pm=1.0, away_xga_pm=1.0,
        n_home_matches=20, n_away_matches=20,
        **kw,
    )
    return res["1x2"]["reasoning"]


def test_tag_absent_when_arm_not_passed():
    """Pemanggil lama (tak kirim turn1_arm) → reasoning bentuknya TIDAK berubah.

    Ini yang bikin baris korpus pra-2026-08-01 tetap bisa dibedakan dari yang
    baru: ketiadaan tag itu sendiri informatif ('arm tak terekam'), bukan
    di-default ke salah satu arm yang belum tentu benar.
    """
    assert "[t1:" not in _run(turn1_1x2="Home", turn1_1x2_conv="strong")


def test_tag_present_and_wellformed():
    r = _run(turn1_1x2="Home", turn1_1x2_conv="lean",
             turn1_arm="structured+logprobs", turn1_conv_src="logprobs")
    m = _TAG_RE.search(r)
    assert m, f"tag tak ditemukan / bentuk berubah: {r}"
    assert m.group("arm") == "structured+logprobs"
    assert m.group("src") == "logprobs"
    assert m.group("pick") == "lean"


def test_all_arms_roundtrip():
    """Tiap nilai arm & conv_src harus terbaca kembali persis — tanpa ini, nilai
    yang mengandung karakter di luar pola regex akan hilang diam-diam."""
    for arm in ARMS:
        for src in CONV_SRCS:
            m = _TAG_RE.search(_run(turn1_1x2="Home", turn1_1x2_conv="moderate",
                                    turn1_arm=arm, turn1_conv_src=src))
            assert m and m.group("arm") == arm and m.group("src") == src, (arm, src)


def test_legacy_fallback_distinct_from_legacy():
    """Degradasi tak disengaja HARUS terbedakan dari pilihan sadar.

    `legacy` = TURN1_STRUCTURED=0 / reasoning model (sengaja).
    `legacy_fallback` = structured dicoba lalu GAGAL (tidak sengaja).
    Kalau keduanya kolaps jadi satu label, alarm yang jadi alasan fitur ini
    dibangun tak akan pernah berbunyi.
    """
    a = _TAG_RE.search(_run(turn1_1x2="Home", turn1_arm="legacy", turn1_conv_src="regex"))
    b = _TAG_RE.search(_run(turn1_1x2="Home", turn1_arm="legacy_fallback", turn1_conv_src="regex"))
    assert a.group("arm") != b.group("arm")


def test_conv_pick_distinct_from_conv():
    """`conv=` (keyword-match `overall_assessment`) ≠ `conv_pick` (per-pick).

    Terverifikasi berbeda di produksi (match 22924: verdict 'Home advantage' →
    conv=strong, sementara pick conviction 'lean'). Gate Home-skeptic & Scenario D
    membaca yang KEDUA. Tanpa keduanya tercatat, audit korpus lewat `conv=` saja
    membaca variabel yang salah.
    """
    r = _run(turn1_1x2="Home", turn1_1x2_conv="lean",
             turn1_arm="structured", turn1_conv_src="self_report")
    # verdict "Home advantage" → _llm_conviction = "strong"
    assert re.search(r"\bconv=strong\b", r), r
    assert _TAG_RE.search(r).group("pick") == "lean"


def test_tag_does_not_break_existing_parsers():
    """Parser reasoning yang sudah ada tak boleh patah oleh tag baru.

    `analysis_phase1.py` mencocokkan `conv=weak`; backtest/ablation membaca
    `model=…% vs implied=…%`. Tag ditaruh di EKOR justru supaya keduanya tetap
    di posisi yang sama.
    """
    r = _run(turn1_1x2="Away", turn1_1x2_conv="lean",
             turn1_arm="legacy_fallback", turn1_conv_src="regex")
    assert re.search(r"model=([\d.]+)%\s*vs\s*implied=([\d.]+)%", r), r
    assert re.search(r"LLM=(\w+|n/a)\s+Poi=(\w+)\s+\[(\w+)\]\s+conv=(\w+)\s+→\s+final=(\w+)", r), r


def test_tag_is_marker_only_not_a_gate():
    """Penanda tak boleh mengubah keputusan.

    Kalau arm ikut menggerakkan pick/confidence, ia berhenti jadi alat ukur dan
    jadi variabel perlakuan — persis kesalahan yang bikin alat ukur berbohong.
    """
    base = _run(turn1_1x2="Home", turn1_1x2_conv="lean")
    tagged = _run(turn1_1x2="Home", turn1_1x2_conv="lean",
                  turn1_arm="structured+logprobs", turn1_conv_src="logprobs")
    assert _TAG_RE.sub("", tagged).strip() == base.strip()


def test_llm_service_emits_only_known_vocabulary():
    """Nilai yang ditulis llm_service harus subset vocabulary di atas — mencegah
    drift diam-diam antara penulis (llm_service) dan pembaca (audit korpus)."""
    import inspect
    from backend.services import llm_service
    src = inspect.getsource(llm_service)
    for m in re.finditer(r'_t1_arm\s*=\s*"([\w+]+)"', src):
        assert m.group(1) in ARMS, f"arm tak dikenal: {m.group(1)}"
    for m in re.finditer(r'_conv_src\s*=\s*"(\w+)"', src):
        assert m.group(1) in CONV_SRCS, f"conv_src tak dikenal: {m.group(1)}"
    for m in re.finditer(r'turn1_arm\s*=\s*"([\w+]+)"', src):
        assert m.group(1) in ARMS, f"arm tak dikenal di call site: {m.group(1)}"
