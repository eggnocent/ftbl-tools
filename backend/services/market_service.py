import math
import logging
import os
import json
from pathlib import Path

from backend.core.eu_quote import resolve_eu_quote
from backend.core.ah_quote import resolve_ah_quote
from backend.core.betting_economics import BB_EXTREME_REFERENCE_EDGE_PP, POLICY_EXCLUDED_MARKETS
from backend.core.best_bet_quote_contract import annotate_market_economics, valid_executable_odds
from backend.core.prediction.ah_margin_surface import (
    TARGET_MATCHED_EXACT_SELECTOR_ARM,
    select_target_matched_exact_ah,
)
from backend.core.prediction.llm_1x2_bounded_policy import experimental_policy_weight, llm_signal
from backend.core.prediction.uefa_phase_policy import apply_logit_delta
from backend.core.totals_quote import resolve_totals_quote

logger = logging.getLogger(__name__)

AH_DIRECTION_POLICY = "model_margin_direction_v1"

# ── Unreliable leagues config (loaded once at module import) ─────────────────
# Auto-generated via Wilson CI analysis on AccuracyLog.
# BLOCK = upper 95% CI < random baseline (confirmed anti-predictive).
# WARN  = point accuracy below baseline but CI still straddles.
_UNRELIABLE_PATH = Path(__file__).resolve().parents[2] / "unreliable_leagues.json"
try:
    _UNRELIABLE_CFG: dict = json.loads(_UNRELIABLE_PATH.read_text()) if _UNRELIABLE_PATH.exists() else {}
    _UNRELIABLE_BLOCK: dict = _UNRELIABLE_CFG.get("block", {})
    _UNRELIABLE_WARN:  dict = _UNRELIABLE_CFG.get("warn",  {})
    logger.info(f"[Unreliable] Loaded BLOCK={len(_UNRELIABLE_BLOCK)} leagues, WARN={len(_UNRELIABLE_WARN)} leagues")
except Exception as _e:
    logger.warning(f"[Unreliable] Could not load {_UNRELIABLE_PATH}: {_e}")
    _UNRELIABLE_BLOCK, _UNRELIABLE_WARN = {}, {}


# ── NT x-confed market-divergence guard ──────────────────────────────────────
# Audit 15769 (USA-Paraguay): DC-NT opponent-adjustment dapat flip λ ke arah
# BERLAWANAN dgn pasar likuid (model Paraguay 47% vs pasar 25% → USA menang 4-1).
# validate_market_divergence.py (1056 match): di LIGA divergensi besar (>20pp)
# model justru MENANG (48-53% vs pasar 20-30%) → JANGAN flip arah secara global.
# Korpus NT punya odds n=15 → tak bisa divalidasi statistik; failure mode 15769
# nyata & parah (X2/EU+1/Under semua +20% phantom edge dari prior yg ke-flip).
# Kebijakan (user-approved, Option 1): scope NT lintas-konfederasi SAJA, TIDAK
# mengubah arah pick (data tak dukung anchor-ke-pasar), HANYA cap confidence +
# suppress value-bet saat model 1x2 divergen jauh dari pasar → matikan phantom
# edge tanpa risiko nyakitin akurasi arah (yg di liga malah lebih baik di div besar).
NT_XCONF_DIVERGENCE_PP = 15.0   # model overpredict fav-nya ≥ ini pp vs pasar (15769 = 21.5pp)
_NT_DIV_CONF_CAP = 0.55         # cap confidence saat guard aktif

# ── Totals submodel-disagreement flag (#2, review eksternal 2026-06-14) ────────
# Saat dua submodel totals (Poisson goal-rate vs GAP shot-process; Ensemble vs
# GAP-BTTS) berbeda jauh, pick O/U & BTTS jadi rapuh — bukan cuma "salah satu lebih
# Under". Mesin lama HANYA nurunin bobot GAP saat Δ≥20pp (blend), TANPA flag/haircut
# confidence. Di sini: emit FLAG (selalu, observasional → dashboard kalibrasi per-rezim
# #3 bisa split disagreement on/off) + haircut confidence kecil, env-tunable.
# v1 BELUM dikalibrasi: besar haircut dipilih konservatif, divalidasi via #3 (kalau
# disagreement TIDAK memprediksi miskalibrasi → set TOTALS_DISAGREE_HAIRCUT=0 = pure flag).
_TOTALS_DISAGREE_PP1 = 15.0     # "notable" disagreement
_TOTALS_DISAGREE_PP2 = 25.0     # "severe" disagreement
import os as _os_md
_TOTALS_DISAGREE_HAIRCUT = float(_os_md.getenv("TOTALS_DISAGREE_HAIRCUT", "0.03"))  # 0 = flag-only


def _totals_disagree_level(div_pp: "float | None") -> tuple[int, float]:
    """div_pp → (level 0/1/2, haircut). level0=none, 1=notable, 2=severe."""
    if div_pp is None or div_pp < _TOTALS_DISAGREE_PP1:
        return 0, 0.0
    if div_pp >= _TOTALS_DISAGREE_PP2:
        return 2, round(_TOTALS_DISAGREE_HAIRCUT * 2, 4)
    return 1, round(_TOTALS_DISAGREE_HAIRCUT, 4)


# ── Market families utk guard NT-XConf (#1, review eksternal) ──────────────────
# Guard divergence = sinyal ARAH (1x2). Famili SIDE bergantung arah → selalu suppress
# saat guard nyala. Famili TOTAL (shot/goal-process) bisa punya sinyal sendiri
# (Wheatcroft: GAP unggul di total-goals) → suppress HANYA kalau totals juga rapuh
# (submodel disagree #2) ATAU λ-totals masih DC-NT un-anchored (case B/C).
_SIDE_FAMILY = {"1x2", "asian_handicap", "eu_handicap", "double_chance"}
_TOTAL_FAMILY = {"over_under", "btts"}


def nt_xconf_market_divergence(
    home_team: str, away_team: str, league: str | None,
    model_hda: dict | None, mkt_hda: dict | None,
    threshold: float = NT_XCONF_DIVERGENCE_PP,
) -> tuple[bool, float]:
    """Deteksi divergensi besar model-vs-pasar untuk NT lintas-konfederasi.

    Return (fired, divergence_pp). Fired bila SEMUA terpenuhi:
      - league ∈ NT competitions
      - home/away beda konfederasi (x-confed — regime di mana DC-NT bisa over-correct)
      - model_fav ≠ market_fav
      - model overpredict fav-nya ≥ threshold pp vs implied pasar
    model_hda/mkt_hda: {"Home","Draw","Away"} dalam PERSEN (0-100). TIDAK mengubah
    arah — caller hanya cap confidence + suppress value-bet.
    """
    if not league or not model_hda or not mkt_hda:
        return False, 0.0
    try:
        from backend.core.math.dc_ratings_nt import _NT_LEAGUES, confederation_of
    except Exception:
        return False, 0.0
    if league not in _NT_LEAGUES:
        return False, 0.0
    hc, ac = confederation_of(home_team), confederation_of(away_team)
    if not (hc and ac and hc != ac):
        return False, 0.0
    mf = max(model_hda, key=model_hda.get)
    kf = max(mkt_hda, key=mkt_hda.get)
    div = round(model_hda[mf] - mkt_hda.get(mf, 0.0), 1)
    return (mf != kf and div >= threshold), div


# ── Market-implied λ derivation (untuk NT x-confed market-anchor, cacat #1) ───
# Bobot shrink λ DC-NT → λ pasar saat DC-NT lawan pasar likuid (lihat llm_service
# [NT-MktAnchor]). 0.75 = pasar-dominan tapi pertahankan 25% DC-NT (sinyal
# independen tervalidasi 54.5%). HARUS cukup tinggi utk meng-FLIP favorit Poisson
# ke arah pasar (kalau tidak, poisson_side_fav tetap arah DC-NT → AH/EU/DC ikut arah lama →
# kartu incoherent — justru cacat #1 yang mau dibasmi). UNVALIDATED (NT-odds n≈5) — tunable.
NT_MARKET_ANCHOR_W = float(os.getenv("NT_MARKET_ANCHOR_W", "0.75"))


def _interp_x_at(points: list[tuple[float, float]], target_y: float) -> float | None:
    """x di mana y=target_y via interpolasi linear (y monotonik thd x).

    Return None bila <2 titik ATAU target tidak BENAR-BENAR di-bracket oleh ladder.
    (Cacat #1 review): dulu clamp ke endpoint terdekat saat tak ada crossing →
    ekstrapolasi tak reliable di ladder tipis/sepihak → λ pasar palsu yang dipercaya
    penuh lalu di-anchor w=0.75 → arah semua market bisa kebalik. Lebih aman None →
    caller (market_implied_lambdas) skip anchor (DC-NT dipertahankan)."""
    pts = sorted(points)
    if len(pts) < 2:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    for i in range(len(pts) - 1):
        y0, y1 = ys[i], ys[i + 1]
        if (y0 - target_y) * (y1 - target_y) <= 0 and y0 != y1:  # target di-bracket
            t = (target_y - y0) / (y1 - y0)
            return xs[i] + t * (xs[i + 1] - xs[i])
    return None  # tak ada crossing → jangan extrapolate


def market_implied_lambdas(market_odds: dict | None) -> tuple[float, float] | None:
    """Turunkan (λ_home, λ_away) yang konsisten dgn pasar dari ladder odds.

    - λ_sum  = totals line di mana implied_over = 0.5 (median total goals)
    - supremacy = −(AH line di mana implied_home = 0.5)  (median margin home)
    - λ_home = (λ_sum + supremacy)/2 ; λ_away = (λ_sum − supremacy)/2
    Butuh ladder `totals_lines` + `spreads_lines` (≥2 titik). Return None bila absen.
    """
    if not market_odds:
        return None
    _tot = market_odds.get("totals_lines") or []
    _spr = market_odds.get("spreads_lines") or []
    _tot_pts = [(float(t["line"]), float(t["implied_over"]))
                for t in _tot if t.get("line") is not None and t.get("implied_over") is not None]
    _spr_pts = [(float(s["line"]), float(s["implied_home"]))
                for s in _spr if s.get("line") is not None and s.get("implied_home") is not None]
    lam_sum = _interp_x_at(_tot_pts, 0.5)
    line_half = _interp_x_at(_spr_pts, 0.5)
    if lam_sum is None or line_half is None or lam_sum <= 0:
        return None
    sup = -line_half
    lam_home = max(0.1, round((lam_sum + sup) / 2, 3))
    lam_away = max(0.1, round((lam_sum - sup) / 2, 3))
    return lam_home, lam_away


def _poisson_hda(lh: float, la: float, kmax: int = 10) -> tuple[float, float, float]:
    """P(Home win), P(Draw), P(Away win) dari dua Poisson independen."""
    import math as _m
    ph = [_m.exp(-lh) * lh ** k / _m.factorial(k) for k in range(kmax + 1)]
    pa = [_m.exp(-la) * la ** k / _m.factorial(k) for k in range(kmax + 1)]
    H = D = A = 0.0
    for i in range(kmax + 1):
        for j in range(kmax + 1):
            p = ph[i] * pa[j]
            H += p if i > j else 0.0
            D += p if i == j else 0.0
            A += p if i < j else 0.0
    return H, D, A


def _poisson_over25(lh: float, la: float, kmax: int = 12) -> float:
    """P(total > 2.5) dari dua Poisson independen."""
    import math as _m
    ph = [_m.exp(-lh) * lh ** k / _m.factorial(k) for k in range(kmax + 1)]
    pa = [_m.exp(-la) * la ** k / _m.factorial(k) for k in range(kmax + 1)]
    under = sum(ph[i] * pa[j] for i in range(kmax + 1) for j in range(kmax + 1) if i + j <= 2)
    return 1.0 - under


def market_implied_lambdas_joint_fit(market_odds: dict | None) -> dict | None:
    """#5 PRODUCTION terbatas: joint fit λ ke 1X2 + totals + spreads (SINGLE_BOOK 1xBet).

    `market_implied_lambdas` cuma totals+spreads. Joint ALSO fit implied 1X2 (h2h) →
    (λ_home,λ_away) paling konsisten lintas-market. Return dict dgn fit_error per market +
    market_fit_quality (OK/WARN/BAD) → caller fallback ke base saat BAD. BUKAN sharp
    consensus — tetap single-book 1xBet reference. None bila base/h2h absen / scipy gagal.
    """
    base = market_implied_lambdas(market_odds)
    if base is None or not market_odds:
        return None
    _h2h = market_odds.get("h2h") or {}
    ih, id_, ia = _h2h.get("implied_home"), _h2h.get("implied_draw"), _h2h.get("implied_away")
    if ih is None or ia is None:
        return None
    id_ = id_ or max(0.0, 1.0 - ih - ia)
    _tot = market_odds.get("totals_lines") or []
    _o25 = next((float(t["implied_over"]) for t in _tot
                 if abs(float(t.get("line", -9)) - 2.5) < 0.01 and t.get("implied_over") is not None), None)
    try:
        from scipy.optimize import minimize
    except Exception:
        return None

    def _obj(x):
        lh, la = max(0.1, x[0]), max(0.1, x[1])
        H, D, A = _poisson_hda(lh, la)
        err = (H - ih) ** 2 + (D - id_) ** 2 + (A - ia) ** 2
        if _o25 is not None:
            err += (_poisson_over25(lh, la) - _o25) ** 2
        return err

    try:
        res = minimize(_obj, [base[0], base[1]], method="Nelder-Mead",
                       options={"xatol": 1e-3, "fatol": 1e-5, "maxiter": 300})
        lh, la = max(0.1, round(float(res.x[0]), 3)), max(0.1, round(float(res.x[1]), 3))
    except Exception:
        return None
    # fit errors (prob-scale utk 1x2/totals; spread = konsistensi supremasi goals-scale)
    H, D, A = _poisson_hda(lh, la)
    fit_1x2 = round((abs(H - ih) + abs(D - id_) + abs(A - ia)) / 3, 4)
    fit_tot = round(abs(_poisson_over25(lh, la) - _o25), 4) if _o25 is not None else None
    fit_spr = round(abs((lh - la) - (base[0] - base[1])), 4)   # joint vs spread-implied supremasi
    _qerr = max(fit_1x2, fit_tot or 0.0)
    _thr = float(os.getenv("JOINT_LAMBDA_MAX_FIT_ERROR", "0.08"))
    if lh > 6 or la > 6:
        quality = "BAD"
    elif _qerr <= _thr:
        quality = "OK"
    elif _qerr <= 2 * _thr:
        quality = "WARN"
    else:
        quality = "BAD"
    return {
        "market_lambda_method": "joint_1xbet_1x2_totals_spread",
        "lambda_home": lh, "lambda_away": la,
        "base_lambda_home": base[0], "base_lambda_away": base[1],
        "fit_error_1x2": fit_1x2, "fit_error_totals": fit_tot, "fit_error_spread": fit_spr,
        "market_fit_quality": quality,
    }


def market_implied_lambdas_joint(market_odds: dict | None) -> tuple[float, float] | None:
    """Wrapper back-compat → (λ_home, λ_away) dari joint fit, atau None."""
    d = market_implied_lambdas_joint_fit(market_odds)
    return (d["lambda_home"], d["lambda_away"]) if d else None


_MARKET_KEY_MAP = {
    "1x2":            "1x2",
    "asian_handicap": "asian_handicap",
    "over_under":     "over_under",
    "eu_handicap":    "eu_handicap",
    "btts":           "btts",
    "double_chance":  "double_chance",
}


def _apply_unreliable_league_policy(
    markets: dict, league: str | None, best_bet: dict | None
) -> tuple[dict, dict | None]:
    """Post-process markets for leagues flagged as unreliable.

    BLOCK (market, league) → confidence floored to 0.52, edge zeroed,
       reasoning annotated, best_bet invalidated if it targets this market.
    WARN  (market, league) → confidence capped at 0.60.
    """
    if not league:
        return markets, best_bet

    block_markets = _UNRELIABLE_BLOCK.get(league, {})
    warn_markets  = _UNRELIABLE_WARN.get(league, {})

    for mkt_key, mkt_result in markets.items():
        logical = _MARKET_KEY_MAP.get(mkt_key, mkt_key)
        if logical in block_markets:
            meta = block_markets[logical]
            mkt_result["confidence"] = 0.52
            mkt_result["raw_confidence"] = 0.52   # mirror ke raw — block = sinyal struktural, bukan kalibrasi
            mkt_result["gated"] = True
            mkt_result["gate_reason"] = f"Unreliable: {league}/{logical} hist acc {meta['acc']:.0%} < baseline"
            mkt_result["reasoning"] = (
                (mkt_result.get("reasoning") or "")
                + f" [BLOCKED: {league}/{logical} historical acc={meta['acc']:.1%} "
                  f"(CI upper {meta['ci_hi']:.2f} < baseline {meta['baseline']:.2f}, n={meta['n']})]"
            )
        elif logical in warn_markets:
            meta = warn_markets[logical]
            if mkt_result.get("confidence", 0) > 0.60:
                mkt_result["confidence"] = 0.60
                mkt_result["reasoning"] = (
                    (mkt_result.get("reasoning") or "")
                    + f" [WARN: {league}/{logical} hist acc={meta['acc']:.1%}<baseline, conf capped 0.60]"
                )
            if mkt_result.get("raw_confidence") and mkt_result["raw_confidence"] > 0.60:
                mkt_result["raw_confidence"] = 0.60

    if best_bet:
        bb_mkt = best_bet.get("market")
        bb_logical = _MARKET_KEY_MAP.get(bb_mkt, bb_mkt)
        if bb_logical in block_markets:
            logger.info(f"[Unreliable] Invalidating best_bet on blocked market {league}/{bb_logical}")
            best_bet = None

    return markets, best_bet

# ── Toggle env-vars untuk backtest sweeps ────────────────────────────────────
# OU_EDGE_FLOOR: minimum edge (%) vs implied odds sebelum O/U dikunci ke conf=0.52.
#   Default 1.5 — hanya berlaku jika ada real odds. Set 0 untuk disable.
_OU_EDGE_FLOOR_CFG = float(os.environ.get("OU_EDGE_FLOOR", "1.5"))

# OU_SUPPRESS_LINES: daftar garis O/U yang DILARANG dipilih (dipisah koma), mis. "3.5".
# Arm SELEKSI (audit 2026-09-25): garis 3.5 menyumbang seluruh kerugian forward
# (n=130, ROI −11.4%) dan memuat inversi edge (win 71.9%@edge<0 → 47.8%@edge≥12);
# garis 2.5 justru +3.8%. Default "" (nonaktif, perilaku lama). Set "3.5" untuk arm.
_OU_SUPPRESS_LINES_CFG = {
    float(x) for x in os.environ.get("OU_SUPPRESS_LINES", "").replace(";", ",").split(",")
    if x.strip()
}

# OU_PROB_SOURCE: sumber probabilitas yang DILAPORKAN utk garis 2.5.
#   "ensemble" (default) = ou_table (perilaku lama).
#   "blend" = GAP-blended P(Over 2.5) — temuan Fase 0 (window panjang, target o25):
#             blend Brier 0.2365 < poisson 0.2385 < model 0.2398 < pasar 0.2415, dan
#             arah O/U MEMANG sudah memakai blend → arm ini menyatukan prob & arah.
_OU_PROB_SOURCE_CFG = os.environ.get("OU_PROB_SOURCE", "ensemble").strip().lower()

# OU_LEAGUE_BLOCK: daftar liga (nama PERSIS spt di DB, dipisah koma) yang O/U-nya
# DIBLOKIR dari best_bet. Arm SELEKSI (audit 2026-09-25): liga dgn win non-gated
# <50% & λ miscalibrated (bias 2-4× liga kuat):
#   Liga 1 Peru 43.3% (Over-win 14.3%), MLS 49.2% (bias λ −0.45), Russian 50.0% (+0.35).
# Scottish 52.1% TIDAK dimasukkan (marginal, bukan lemah).
# Default "" (nonaktif). Set mis. "Liga 1 Peru,MLS,Russian Premier League".
# Gate = ABSTAIN (conf 0.52, keluar dari best_bet), TIDAK mengubah pick/lines.
_OU_LEAGUE_BLOCK_CFG = {
    x.strip().lower() for x in os.environ.get("OU_LEAGUE_BLOCK", "").replace(";", ",").split(",")
    if x.strip()
}

# AH_COINFLIP_ABSTAIN_MARGIN: ambang |expected_margin| (gol) di bawah mana AH ABSTAIN
# (conf 0.52, keluar best_bet) alih-alih memilih favorit marginal di garis dangkal.
# Arm SELEKSI (default off = 0). Dasar (audit 2026-09-27, n=121 Tier A, LLM off):
# margin ≈ 0 → "favorite -0.25" menang ~43% + draw ~30% → hit-rate boolean ~45%,
# tapi stake-weighted (ah_settlement) ~52% — jadi abstain menyisakan pick ber-
# conviction lebih tinggi, bukan menyelamatkan pick buruk. Diukur stake-weighted,
# bukan boolean. Set mis. "0.15" untuk mengaktifkan arm.
_AH_COINFLIP_ABSTAIN_MARGIN = float(os.environ.get("AH_COINFLIP_ABSTAIN_MARGIN", "0"))

# AH_MAX_ENTRY_ODDS: plafon harga kontrak AH untuk Best Bet. Nilai > 0 mengaktifkan
# gate; "0" mematikannya. Dasar (audit 2026-09-29, `ah_decision_path_audit`): kontrak
# odds ≥ 2,00 punya mean EV model +31,3% tapi ROI realisasi −22,6%, dan 124 kontrak
# odds ≥ 2,00 (30,1% sampel) menyumbang 59,4% net loss — model paling overconfident
# justru saat ia menyimpang paling jauh dari harga 1xBet. Gate ini membuang ekor itu,
# BUKAN mengklaim sisa permukaan menguntungkan. Diukur sebagai kohort terpisah
# (`reports/experiments/ah_high_odds_ceiling_v1.json`), bukan threshold in-sample.
_AH_MAX_ENTRY_ODDS = float(os.environ.get("AH_MAX_ENTRY_ODDS", "2.00"))

# AH_DEFAULT_LAMBDA_EXCLUDED: 1=aktif. Hard-exclude AH dari Best Bet saat λ-nya
# placeholder (`DEFAULT_1.3` — rantai xG kosong & tanpa penyelamat DC-ratings,
# ditandai `poisson_data["lambda_placeholder_default"]`). Di rezim itu `model_pct`
# AH hanyalah KONSTANTA (mis. −0.25 → 43.2) yang tak membawa informasi match,
# sehingga "edge" cuma selisih terhadap konstanta. Terukur 2026-09: hanya ~54
# baris historis (5 executable) → blast radius kecil, tapi menghapus pick yang
# seolah ber-model padahal bukan. Env-toggle agar bisa dimatikan/diukur.
_AH_DEFAULT_LAMBDA_EXCLUDED = int(os.environ.get("AH_DEFAULT_LAMBDA_EXCLUDED", "1"))


def parse_league_edge_ceiling(raw: str) -> dict[str, float]:
    """Parse "Liga:max_edge,Liga2:max_edge2" → {liga_lower: max_edge}.

    Arm EKSPERIMEN (belum diaktifkan). Di liga yang edge-nya TERBALIK (edge naik →
    win turun: MLS/Liga 1 Peru/Russian), membatasi edge MAKSIMUM justru menyisakan
    pick yang lebih baik — kebalikan dari edge-floor. Contoh: "MLS:0" = hanya pick
    ber-edge ≤0 (MLS <0 edge: win 57-67%, n=16; edge ≥0: 46.3%).
    """
    out: dict[str, float] = {}
    for item in (raw or "").replace(";", ",").split(","):
        item = item.strip()
        if not item or ":" not in item:
            continue
        lg, val = item.rsplit(":", 1)
        try:
            out[lg.strip().lower()] = float(val)
        except ValueError:
            continue
    return out


# OU_LEAGUE_EDGE_CEILING: batas edge MAKSIMUM per liga ("liga:max_edge", koma).
# Default "" (nonaktif) — hanya untuk uji A/B; JANGAN diaktifkan tanpa bukti forward.
_OU_LEAGUE_EDGE_CEILING_CFG = parse_league_edge_ceiling(
    os.environ.get("OU_LEAGUE_EDGE_CEILING", ""))

# OU_MARKET_ANCHOR_LAMBDA: bobot yang diberi ke probabilitas MODEL saat memutuskan
# O/U; sisanya ke implied pasar → p' = λ·p + (1−λ)·implied.
#   λ=1.0 (default) = perilaku lama, anchor MATI.
#   λ<1 menarik edge ke pasar: edge' = λ·edge, jadi ambang floor efektif = floor/λ.
# Terukur 2026-09-22 (`--lambda-sweep`, totals n=200, hanya baris lolos-gate):
# λ=0.33 memotong 53 pick ber-ROI −20,6% (sisa 147 pick −7,5% vs −11,0% status quo),
# λ=0.50 sisa 182 pick −9,8%. TAPI pada split kronologis perbaikan itu hampir
# seluruhnya in-sample (train −5,0%→−1,5%, test −20,0%→−17,8%) dan tak satu pun set
# sisa menjadi positif — jadi ini pemotong kerugian yang BELUM terbukti OOS, bukan
# strategi value. Hanya berlaku bila implied dari kuotasi riil (anchor ke konstanta
# league-avg tak bermakna).
#
# Diukur ULANG 2026-09-24 (n=386, data lebih panjang) — hasilnya lebih keras dari
# "belum terbukti", jadi jangan dipasang:
#   1. TIDAK ADA λ yang menghasilkan set non-negatif. Ambang 1,5%..12% semuanya
#      ROI negatif (terbaik −5,5%), tiap CI95 memuat nol.
#   2. Keuntungan pooled λ=0.33 (−7,7% vs −10,0%) adalah PARADOKS SIMPSON: ia
#      berbalik di KEDUA paruh kronologis — awal −3,9%→−5,6%, akhir +1,2%→−10,0%.
#      Di tiap paruh, pick yang DIPOTONG justru lebih baik dari yang dipertahankan.
#   3. Sebab strukturalnya: keburukan di `edge` TIDAK monoton. Pada set terbit,
#      bucket edge 1,5-3 (ROI −21,3%, cover−implied −10,2pp) dan 12+ (−5,5%)
#      sama-sama buruk, sementara 3-5 (−5,6%) lebih baik. λ hanya menggeser ambang
#      monoton, jadi tak ada λ yang bisa memisahkan pola bergerigi ini — ini bukan
#      masalah tuning, knop-nya salah bentuk.
# Mekanismenya mendukung: probabilitas O/U model SIGNIFIKAN lebih buruk dari pasar
# (Brier +0,0190, CI95 [+0,0085,+0,0276]) dan terkompresi ke arah 0,5 (resacling
# Platt OOS ingin bobot a=0,10). Mentransformasi monoton sebuah urutan yang tak
# informatif tetap tak informatif.
try:
    _OU_MARKET_ANCHOR_LAMBDA_CFG = float(
        os.environ.get("OU_MARKET_ANCHOR_LAMBDA", "1.0"))
except ValueError:
    logger.warning("OU_MARKET_ANCHOR_LAMBDA bukan angka → diabaikan (anchor mati)")
    _OU_MARKET_ANCHOR_LAMBDA_CFG = 1.0
if not 0.0 < _OU_MARKET_ANCHOR_LAMBDA_CFG <= 1.0:
    logger.warning(
        f"OU_MARKET_ANCHOR_LAMBDA={_OU_MARKET_ANCHOR_LAMBDA_CFG} di luar (0,1] → diabaikan (anchor mati)"
    )
    _OU_MARKET_ANCHOR_LAMBDA_CFG = 1.0

# OU_SELECTOR_SHADOW=ou_v2 → hitung `estimate_ou` (deep module, arm ou_v2) sebagai
# SHADOW pada hasil O/U (field `shadow_estimate_v2`). TIDAK mengubah pick terbit;
# default kosong = mati. Dipakai mengumpulkan cohort forward tanpa risiko produksi.
# Lihat plan ~/.commandcode/plans/ou-market-consolidation.md (Phase 2/4).
_OU_SELECTOR_SHADOW = os.environ.get("OU_SELECTOR_SHADOW", "").strip().lower()


def _anchor_ou_probability(
    model_pct: float, implied_pct: float, rule_trace: list
) -> tuple[float, bool]:
    """Tarik probabilitas O/U ke implied pasar sebanyak `_OU_MARKET_ANCHOR_LAMBDA_CFG`.

    Mengembalikan (probabilitas ter-anchor, apakah ia jatuh di bawah 50%).

    Guard arah-vs-probabilitas berjalan SEBELUM ini, jadi λ kecil dapat menarik arah
    yang tadinya benar ke bawah 50%. Kasus itu TIDAK dibalik lagi di sini: membalik
    arah berarti mengubah pick (sisi, garis, dan ROI-nya), bukan sekadar mengecilkan
    edge — dan itu di luar apa yang diukur. Nilainya diserahkan ke gate floor, yang
    memakai bendera `below_half` ini untuk mengunci conf/exclude.
    """
    lam = _OU_MARKET_ANCHOR_LAMBDA_CFG
    anchored = round(lam * model_pct + (1.0 - lam) * implied_pct, 1)
    below_half = anchored < 50.0
    rule_trace.append({
        "rule": "market_anchor",
        "lambda": lam,
        "model_pct": round(model_pct, 1),
        "implied_pct": round(implied_pct, 1),
        "anchored_pct": anchored,
        "below_half": below_half,
    })
    logger.info(
        f"[OU-MarketAnchor] λ={lam:.2f}: model {model_pct:.1f}% → {anchored:.1f}% "
        f"(implied {implied_pct:.1f}%)"
        + (" → <50%, akan di-gate" if below_half else "")
    )
    return anchored, below_half

# Audit kelas-2 (2026-07-27): kebijakan edge di rezim no-odds. Default (0) = edge
# yang implied-nya konstanta (bukan kuotasi pasar) di-NOL-kan — pola AH fix #4
# digeneralisasi ke EU + O/U, plus guard BB BTTS. Set 1 untuk kembali ke perilaku
# lama (phantom edge vs konstanta). Killswitch ini KOMPONEN INTI eksperimen, bukan
# pelengkap: keputusan kebijakan (kritik metodologi W5) tidak dibawa penuh oleh
# data historis (korpus retro ber-look-ahead) → wajib forward-eval A/B.
# Catatan scope: perbaikan ANCHOR (h2h-complement EU+1, implied_eu_base=50,
# interpolasi ladder O/U) adalah bug fix dan berlaku di KEDUA arm.
_EDGE_NOODDS_LEGACY = os.environ.get("EDGE_NOODDS_LEGACY", "0") == "1"

# ── EU garis 0 di-RETIRE (keputusan 2026-07-28) ───────────────────────────────
# EU garis 0 BUKAN handicap — dia bet 1x2 yang dilabeli ulang. Terverifikasi
# empat-empatnya identik dengan market 1x2:
#   model prob : P(menang outright) — sisi Away literally `return round(pa, 1)`
#   implied    : h2h outright Shin-devig (tag [1x2])
#   harga      : h2h[home/away] — sumber kuotasi yang SAMA
#   settlement : seri = LOSS (prediction_service._evaluate_prediction, cabang EU)
# Korpus: 1.771/1.973 = 89,8% baris EU-0 punya `model_pct` identik baris 1x2-nya.
# Dua market yang settle identik pada kuotasi yang sama adalah SATU market →
# mempertahankan keduanya membuat satu opini dihitung dua kali di setiap ranking
# hilir (BB rescue, detect_value_bets, panel Analisis AI, blok konsensus arah);
# persis pseudo-diversifikasi yang ditutup audit kelas-2. Ditambah: label "EU
# Handicap 0" di bandar riil = DNB (seri → stake kembali), sementara baris ini
# settle seri = LOSS → user yang mengeksekusi apa yang tertulis memasang bet
# BERBEDA dari yang dievaluasi. Bet outright tetap ada & ter-evaluasi sebagai
# market `1x2` (yang sudah BB-excluded by policy) → tak ada informasi hilang.
#
# Opsi "jadikan DNB sejati" DITOLAK karena data, bukan desain: `dnb` hanya
# di-scrape Sofascore (1xBet tak punya — G2-nya Asian, lihat oneXbet_odds.py),
# volumenya kini kecil. Harga yang tak bisa di-fetch tak bisa dipertaruhkan.
#
# EU_LINE0_LEGACY=1 → pulihkan garis 0 sebagai kandidat (A/B forward + rollback
# tanpa deploy). Math n=0 SENGAJA tidak dihapus supaya arm legacy tetap utuh.
_EU_LINE0_LEGACY = os.environ.get("EU_LINE0_LEGACY", "0") == "1"

# ── Gate xGA: kelayakan dari ASAL DATA, bukan whitelist nama liga (2026-07-29) ──
# Default (0) = whitelist `_XGA_LEAGUES` DILEWATI bila `_resolve_xga` melaporkan
# sumber tepercaya di KEDUA sisi ("ws" = model WhoScored; "xg_model" = xGA riil
# venue/musim yang terbukti != avg_goals_against). Sebelumnya kelayakan murni dari
# NAMA liga → 15 liga ber-xGA RIIL di-null 0.00: tahap 1 Brasileirão Série A & MLS
# (lewat jalur WhoScored), tahap 2 Liga Profesional, J1 League, Allsvenskan, Liga
# BetPlay, Chilean Primera, Chinese Super League, Eliteserien, LigaPro Ecuador,
# Liga 1 Peru, Austrian Bundesliga, Danish Superliga, Brasileirão Série B,
# Uruguayan Primera.
# Uji diskriminatif: NOL tim di 15 liga itu yang `xga_per_match`-nya ==
# `avg_goals_against` → datanya xGA, bukan proxy gol kebobolan.
# Opsi "tambah 15 nama ke whitelist" DITOLAK: daftar manual sudah usang DUA KALI
# (audit kelas-1 #4, lalu 2026-07-29) — daftar yang harus diingat manusia itu
# hutang, bukan gate.
# Dampak terukur (A/B 16 match upcoming): 3 pick BTTS berubah, DUA ARAH; 0 best_bet
# berubah → efek nyata tapi kecil. Korpus retro TAK bisa mengadili perubahan ini
# (prediksi pra-2026-07-29 di 15 liga itu lahir dengan xGA di-null) → forward A/B
# adalah satu-satunya jalan, dan itu mustahil tanpa killswitch ini.
#
# Catatan scope: yang di-legacy-kan HANYA aturan keputusan gate di bawah. Tiga hal
# lain dari commit yang sama adalah BUG FIX dan berlaku di KEDUA arm:
#   (i)   tag 3-tingkat `_resolve_xga` (llm_service) — klasifikasi sumber yang
#         benar/salah secara objektif, bukan pilihan kebijakan;
#   (ii)  doktrin zero-sentinel — venue xGA 0.0 tak lagi diambil `_first_not_none`
#         sebagai NILAI (ini mengubah nilai xGA juga di liga whitelist);
#   (iii) kwargs `home_xga_source`/`away_xga_source` + log `[gate] xGA source`.
# Tak ada kode yang jadi UNREACHABLE di arm default (whitelist & cabang null hidup
# di kedua arm), jadi anotasi "jangan dihapus" ala EU_LINE0_LEGACY tidak dipasang.
#
# XGA_GATE_LEGACY=1 → kelayakan kembali murni dari `_XGA_LEAGUES` (perilaku
# pra-2026-07-29) → A/B forward + rollback tanpa deploy. Tag sumber SENGAJA tetap
# dihitung & dicatat di arm legacy supaya divergensi antar-arm terbaca dari log
# produksi tanpa perlu run kedua.
_XGA_GATE_LEGACY = os.environ.get("XGA_GATE_LEGACY", "0") == "1"

# AH_SHALLOW_GATE: 1=aktif (block -0.25/+0.25/-0.50 dari BB saat O/U=Under), 0=off
_AH_SHALLOW_GATE_CFG = int(os.environ.get("AH_SHALLOW_GATE", "1"))

# AH_NEAR_LEVEL_GATE: 1=aktif (gate AH saat |line| < 0.50), 0=off.
# Lihat blok bukti di titik gate-nya (`AH_NEAR_LEVEL_LINE_NO_EDGE`).
_AH_NEAR_LEVEL_GATE_CFG = int(os.environ.get("AH_NEAR_LEVEL_GATE", "1"))

# Vokabulari alasan gate BTTS — ditulis ke EKOR reasoning sebagai
# `[btts-gate:<alasan> p=<p_yes> thr=<ambang_efektif>]`.
#
# KENAPA ADA: audit 2026-08-07 menemukan bahwa dari kandidat `p_yes ≥ 50%`, yang
# DILOLOSKAN cascade hit 64,6% (n=686) sementara yang DITOLAK lalu dibalik jadi
# pick `No` hit 47,3% (n=1.154) — di bawah lempar koin di 4 dari 5 bucket. Tapi
# **88% penolakan tak meninggalkan jejak apa pun di korpus**, sehingga pertanyaan
# lanjutannya — gate MANA yang merusak — tak bisa dijawab tanpa menjalankan ulang
# seluruh pipeline. Tag ini menutup lubang itu. Sejak directional-v2, tag juga
# menjadi alasan abstain: sebuah gate tidak lagi membalik arah menjadi taruhan
# lawan, melainkan membuat market berstatus ``No Bet``.
#
# Tag merekam keputusan CASCADE, bukan pick final. Konflik ContraMarket dan
# cross-market menambah alasan No Bet sendiri, jadi reasoning menyimpan keduanya.
# Baris pra-2026-08-07 tak ber-tag → ketiadaan tag berarti "tak terekam", bukan
# di-default ke tebakan.
_BTTS_GATE_REASONS = frozenset({
    # lolos → Yes
    "pass",              # cascade utama meloloskan (xGA / form-blend / poisson)
    "bypass",            # p_yes ≥ ambang bypass → Yes tanpa syarat
    "gray_rescue",       # p_yes di bawah ambang tapi KEDUA xGA > 1.3 → flip ke Yes
    "drought_override",  # drought tapi p_yes ≥60 & kedua xGA > 1.2
    # ditolak → No, KANDIDAT (p_yes ≥ ambang dasar) — inilah yang diaudit
    "xga_low",           # gate xGA: salah satu sisi di bawah _xga_thr
    "lam_away",          # λ_away < 0.90 membatalkan xGA gate yang sudah lulus
    "form_blend",        # tanpa xGA: blend 60/40 Poisson+form < 52%
    "poisson_noxga",     # tanpa xGA & tanpa form history: p_yes < ambang no-xGA
    "lopsided",          # ambang dinaikkan 50→60 oleh lopsided gate, p_yes jatuh di antaranya
    "cup_leg1",          # ambang dinaikkan oleh cup leg-1, p_yes jatuh di antaranya
    "drought",           # scoring drought, syarat override tak terpenuhi
    # ditolak → No, BUKAN kandidat
    "below_thr",         # p_yes di bawah ambang DASAR → No yang genuine
})

# Alasan di bawah adalah kebijakan *abstain*, bukan bukti bahwa event lawannya
# lebih mungkin. Arah selalu diputuskan dari ``effective_p_yes``; alasan ini
# hanya menghapus kandidat dari Best Bet dan value-bet. ``below_thr`` sengaja
# tidak ada: P(No) yang benar-benar > 50% tetap sebuah arah model, bukan gate.
_BTTS_NO_BET_REASONS = frozenset({
    "xga_low",
    "lam_away",
    "form_blend",
    "poisson_noxga",
    "lopsided",
    "cup_leg1",
    "drought",
    "gray_rescue",
    "contra_market",
    "cross_market",
})

# Ambang DASAR pick Yes. Dipisah jadi konstanta supaya atribusi "ditolak karena
# ambang dinaikkan" (lopsided/cup_leg1) bisa dibedakan dari "genuine di bawah
# ambang" — keduanya mendarat di cabang `else` yang sama dan tanpa ini tampak identik.
_BTTS_BASE_YES_THR = 50.0

# xGA has an upstream owner when opponent venue xGA has already changed the
# lambda pair.  The old BTTS reblend then used the same defensive information a
# second time after the score matrix.  This version is carried in the frozen
# BTTS probability payload, not in LLM treatment identity.
_BTTS_XGA_OWNERSHIP_POLICY_VERSION = "btts_xga_upstream_owner_shadow_only_v1"
_LEGACY_BTTS_XGA_MIN_SCORE_PROBABILITY = 34.0
_LEGACY_BTTS_XGA_MIN_VALUE = 1.2
_LEGACY_BTTS_XGA_DIVERGENCE_PP = 10.0
_LEGACY_BTTS_XGA_BLEND_WEIGHT = 0.40


def _btts_xga_shadow_observation(
    *,
    poisson_data: dict,
    canonical_probability: float,
    home_xga: float,
    away_xga: float,
    has_drought: bool,
) -> dict:
    """Freeze retired xGA-reblend counterfactual without mutating BTTS.

    Regardless of whether a direct lambda owner can be proven, the legacy
    downstream reblend is shadow-only.  That fail-closed fallback avoids
    elevating a non-PIT-validated alternate model to a production probability.
    """
    input_ownership = poisson_data.get("xga_signal_ownership") or {}
    home = dict(input_ownership.get("home") or {})
    away = dict(input_ownership.get("away") or {})
    available = home_xga > 0 and away_xga > 0
    consumed = bool(home.get("xga_consumed_upstream_lambda")) or bool(
        away.get("xga_consumed_upstream_lambda")
    )
    # This is deliberately stricter than "some source supplied a flag".  A
    # downstream residual model would need PIT evidence for both defensive
    # sides before it could ever become a production owner.
    pit_valid = bool(
        home.get("xga_signal_pit_valid") is True
        and away.get("xga_signal_pit_valid") is True
    )
    same_signal = bool(home.get("xga_same_signal_as_upstream")) and bool(
        away.get("xga_same_signal_as_upstream")
    )
    # An xGA value with another provider/source is not silently declared a
    # duplicate.  It remains shadow-only pending a separately validated
    # residual model; neither branch may mutate the production event price.
    owner = "NONE" if not available else (
        "UPSTREAM_LAMBDA" if consumed and same_signal else "SHADOW_ONLY"
    )
    candidate = (
        canonical_probability >= _LEGACY_BTTS_XGA_MIN_SCORE_PROBABILITY
        and home_xga >= _LEGACY_BTTS_XGA_MIN_VALUE
        and away_xga >= _LEGACY_BTTS_XGA_MIN_VALUE
        and not has_drought
    )
    signal_probability = None
    legacy_triggered = False
    legacy_after = canonical_probability
    if candidate:
        score_away = (1.0 - math.exp(-home_xga)) * 100.0
        score_home = (1.0 - math.exp(-away_xga)) * 100.0
        signal_probability = score_away * score_home / 100.0
        legacy_triggered = abs(signal_probability - canonical_probability) > _LEGACY_BTTS_XGA_DIVERGENCE_PP
        if legacy_triggered:
            legacy_after = round(
                (1.0 - _LEGACY_BTTS_XGA_BLEND_WEIGHT) * canonical_probability
                + _LEGACY_BTTS_XGA_BLEND_WEIGHT * signal_probability,
                1,
            )

    for side, value in ((home, home_xga), (away, away_xga)):
        side["xga_signal_available"] = bool(value > 0)
        side["xga_downstream_candidate"] = bool(candidate)
        side["xga_probability_owner"] = owner
        side["xga_policy_effect"] = "NONE_ON_PROBABILITY"

    return {
        "policy_version": _BTTS_XGA_OWNERSHIP_POLICY_VERSION,
        # Canonical top-level ownership contract.  The older, per-side fields
        # remain below so historical diagnostic readers keep working.
        "xga_available": available,
        "xga_pit_valid": pit_valid,
        "xga_consumed_upstream_lambda": consumed,
        "xga_upstream_lineage": {
            "home": home.get("xga_upstream_source"),
            "away": away.get("xga_upstream_source"),
        },
        "xga_downstream_signal_available": available,
        "xga_probability_owner": owner,
        "xga_policy_effect": "NONE_ON_PROBABILITY",
        "production_effect": "NONE",
        "home": home,
        "away": away,
        "xga_home": home_xga if home_xga > 0 else None,
        "xga_away": away_xga if away_xga > 0 else None,
        "xga_signal_probability": round(signal_probability, 4) if signal_probability is not None else None,
        "legacy_xga_signal_probability": round(signal_probability, 4) if signal_probability is not None else None,
        "xga_triggered": legacy_triggered,
        "legacy_xga_blend_triggered": legacy_triggered,
        "legacy_xga_blend_weight": _LEGACY_BTTS_XGA_BLEND_WEIGHT,
        "legacy_xga_probability_before": canonical_probability,
        "legacy_xga_probability_after": legacy_after,
        "legacy_xga_blend_probability": legacy_after,
        "legacy_xga_delta_pp": round(legacy_after - canonical_probability, 4),
        "xga_same_signal_as_upstream": same_signal,
    }

# Setengah-lebar zona ragu confidence, diukur dari titik NETRAL 50% — bukan dari
# `_BTTS_BASE_YES_THR`. Angkanya kebetulan sama-sama berpangkal di 50, maknanya
# tidak: yang satu ambang GATE (pick Yes atau tidak), yang satu titik lempar-koin
# untuk SIZING. Menyatukannya adalah kesalahan "kategori terlalu kasar" yang sudah
# dua kali jadi bug di repo ini (`_XGA_LEAGUES`, tag biner ws-vs-proxy).
#
# Band lama ditulis `50.0 <= _p_btts_yes <= 57.0` — menguji sisi YES, bukan sisi
# yang DIPILIH. Cerminannya (p_yes ∈ [43,50) dengan pick No, sama-sama ≤7pp dari
# lempar koin) lolos clamp: korpus 2026-08-08 mencatat conf >0,57 pada 20,0% dari
# n=850 kelompok cerminan vs 5,0% dari n=1014 kelompok yang dijaga — sementara
# hit-nya justru lebih rendah (48,7% vs 51,4%). Jadi proteksinya bukan cuma
# asimetris, ia absen persis di sisi yang lebih membutuhkannya.
_BTTS_BORDERLINE_PP = 7.0

# AH_AWAY_M025_EXCLUDE: exclusion `Away -0.25` dari best-bet. Default **1 (aktif)**.
# Sempat di-set 0 pada 2026-08-07 atas angka 63,8% stake-weighted, lalu DIPULIHKAN
# hari yang sama: angka itu dari populasi BB-only (subset yang sudah memenangkan
# argmax) — bias seleksi. Di populasi penuh (n=736) stake-weighted 53,1%, masih di
# bawah ambang 55%. Lihat blok komentar di titik pemakaian.
# Sengaja TERPISAH dari `AH_SHALLOW_GATE`: satu toggle untuk dua seleksi yang
# buktinya berbeda kelas membuat rollback salah satu memaksa rollback keduanya.
_AH_AWAY_M025_EXCLUDE_CFG = int(os.environ.get("AH_AWAY_M025_EXCLUDE", "1"))

# AH_SNAP_LEGACY=1 memulihkan perilaku pra-2026-08-09: garis AH dipilih murni dari
# `ah_table` tanpa memedulikan apakah bandar benar-benar menguotasinya.
#
# Kenapa jalur lama itu ditinggalkan — terukur, bukan dugaan: di 33 match upcoming
# ber-ladder, **33/33** target produksi TIDAK ada di ladder bandar (dan di tabel
# `ah_forward_evaluations`, arm `legacy_production` 27/27 `MISSING_EXACT_QUOTE`
# sementara arm `exact_shadow` 25/27 `VALID`). Mekanismenya: model memilih
# ±0.25/±0.50/±0.75 sementara ladder 1xBet untuk match-match itu berisi
# `0.0, ±1.0, ±1.5, −2.0…`. Akibatnya `edge` selalu tak diketahui → seluruh
# konsumen ber-edge (routing FwB DISAGREE, carve-out tier-gate, BB edge-fallback)
# mati, dan garis yang direkomendasikan tak bisa dipasang di harga yang dinyatakan.
#
# Killswitch WAJIB ada di sini karena ini perubahan KEBIJAKAN (kontrak taruhan yang
# direkomendasikan berubah), bukan sekadar menyinkronkan angka dengan gate yang
# sudah ada. Default kode = snap AKTIF; ditaruh di kode, bukan `.env` (gitignored →
# keputusan tak terekam di version control).
_AH_SNAP_LEGACY = os.environ.get("AH_SNAP_LEGACY", "0").lower() in ("1", "true", "yes")
_AH_SELECTOR_ARM = TARGET_MATCHED_EXACT_SELECTOR_ARM
_AH_LEGACY_SELECTOR_ARM = "legacy_target_depth_v1"

# ─── Python-First Market Selection ─────────────────────────────────────────────

def _calibrate_confidence(prob_pct: float, edge: float = 0.0, market: str = "") -> float:
    """Map model probability % + edge → RAW confidence (6-tier table).

    PENTING — jangan apply Platt di sini. Dulu ada jalur Platt
    (sigmoid(a × prob + b)) di fungsi ini SEKALIGUS remap Platt final di akhir
    _python_select_markets → dobel transformasi (koefisien di-fit utk SATU
    pemetaan conf→P(benar), di domain stored-confidence BUKAN model-prob) +
    parameter edge terbuang. Efek riil: 1x2 (a=0.913, b=-0.471) punya titik
    tetap sigmoid ≈0.50 → hampir semua conf 1x2 kolaps ke floor 0.52.
    Platt kini HANYA di remap final (satu kali, domain sesuai fit).

    Post-calibration caps (applied after this function, in _python_select_markets):
      Over lines:         max 0.73  (backtest: Over2.5 conf=0.76 = 56%, same as 0.73)
      AH quarter-ball:    max 0.70  (backtest: AH ±0.25/±0.75 conf=0.76 = 33%)
      Under lines:        no cap    (Under3.5 = 94%, Under2.5 = 72% — allow up to 0.76)
    """
    if prob_pct >= 70 and edge >= 8: return 0.76
    if prob_pct >= 70:               return 0.73
    if prob_pct >= 62 and edge >= 6: return 0.70
    if prob_pct >= 60:               return 0.67
    if prob_pct >= 55 and edge >= 5: return 0.65
    if prob_pct >= 50 and edge >= 4: return 0.62
    return 0.57


# ── Minimum eligible pick odds (risk/reward filter) ──────────────────────────
# Odds < 1.30 → implied >77% → absolute EV terlalu kecil, variance per unit tinggi.
# Berlaku untuk AH, O/U, BTTS, EU. 1x2 tidak difilter (directional pick tetap berguna).
_MIN_PICK_ODDS: float = float(os.environ.get("MIN_PICK_ODDS", "1.30"))


def _interp_ladder_odds(lines: "list[dict] | None", target: float, key: str) -> "float | None":
    """Odds untuk `target` line dari ladder via interpolasi LINEAR di ruang implied-prob
    (1/odds → interp → balik ke odds; odds non-linear). Exact match apa adanya; di luar
    rentang → clamp endpoint. Skip entri tanpa odds valid (>1.0). Dipakai utk garis AH/OU
    yang tak diquote persis (quarter-line). Mirror ai_analysis_service._interp_odds —
    jaga sinkron bila salah satu diubah."""
    pts = []
    for e in (lines or []):
        ln, od = e.get("line"), e.get(key)
        if ln is None or not isinstance(od, (int, float)) or od <= 1.0:
            continue
        pts.append((float(ln), float(od)))
    if not pts:
        return None
    pts.sort()
    for ln, od in pts:
        if abs(ln - target) < 1e-9:
            return od
    if target <= pts[0][0]:
        return pts[0][1]
    if target >= pts[-1][0]:
        return pts[-1][1]
    for i in range(1, len(pts)):
        (l1, o1), (l2, o2) = pts[i - 1], pts[i]
        if l1 <= target <= l2 and l2 > l1:
            p1, p2 = 1.0 / o1, 1.0 / o2
            p = p1 + (p2 - p1) * (target - l1) / (l2 - l1)
            return 1.0 / p if p > 0 else None
    return None

# ── RBF: Handicap Type Structural Bonus (Hegarty & Whelan 2024) ──────────────
# Bettors lose systematically more on .5 lines (no refund possible) than integer
# lines (full refund) or .75/.25 lines (half refund). Average loss rates across
# 84k+ matches: integer=3.24%, end.75=3.57%, end.25=3.61%, end.5=4.16%.
# Bonus applied as effective-pct tiebreaker during line selection ONLY —
# never touches reported model_pct, confidence, or edge downstream.
_AH_TYPE_BONUS: dict[float, float] = {
    0.00:  0.92,   # integer — lowest vig, full refund possible
    0.75:  0.00,   # .75 ball — baseline (3.57%)
    0.25: -0.04,   # .25 ball — marginally worse (3.61%)
    0.50: -0.92,   # half-goal — highest vig, no refund (not in our candidates but future-proof)
}


def _ah_eff_pct(line_key: str, model_pct: float) -> float:
    """Return model_pct adjusted by handicap type structural bonus (tiebreaker only)."""
    try:
        frac = round(abs(float(line_key)) % 1, 2)
        return model_pct + _AH_TYPE_BONUS.get(frac, 0.0)
    except (ValueError, TypeError):
        return model_pct


def _eu_push_trap_probability(
    margin_distribution: dict | None,
    side: str,
    lam_home: float,
    lam_away: float,
) -> float:
    """Return P(the selected EU +1 side loses by exactly one).

    The production score engine already emits an adaptive, normalised margin
    distribution shared by 1X2, AH and EU.  Use it here too: an old diagnostic
    implementation rebuilt a fixed 0..6 independent-Poisson grid, which could
    disagree with the NB/DC ensemble and discard tail mass.  The fallback only
    preserves compatibility for legacy callers that do not supply a margin
    distribution; normal production data always carries the canonical source.
    """
    if side not in {"Home", "Away"}:
        return 0.0
    target_margin = -1 if side == "Home" else 1
    parsed: dict[int, float] = {}
    for raw_margin, raw_probability in (margin_distribution or {}).items():
        try:
            margin, probability = int(raw_margin), float(raw_probability)
        except (TypeError, ValueError):
            parsed = {}
            break
        if not math.isfinite(probability) or probability < 0.0:
            parsed = {}
            break
        parsed[margin] = parsed.get(margin, 0.0) + probability
    mass = sum(parsed.values())
    if mass > 0.0 and math.isfinite(mass):
        return max(0.0, min(1.0, parsed.get(target_margin, 0.0) / mass))

    # Compatibility-only fallback for incomplete legacy diagnostic payloads.
    # It is never used by the canonical ensemble production path.
    if lam_home < 0.0 or lam_away < 0.0:
        return 0.0
    if side == "Home":
        return sum(
            (math.exp(-lam_home) * lam_home ** j / math.factorial(j))
            * (math.exp(-lam_away) * lam_away ** (j + 1) / math.factorial(j + 1))
            for j in range(7)
        )
    return sum(
        (math.exp(-lam_home) * lam_home ** (j + 1) / math.factorial(j + 1))
        * (math.exp(-lam_away) * lam_away ** j / math.factorial(j))
        for j in range(7)
    )


from backend.services.ou_replay_service import capture_selector


@capture_selector
def _python_select_markets(
    poisson_data: dict,
    market_odds: dict | None,
    h2h: list[dict],
    turn1_verdict: str,
    home_team: str,
    away_team: str,
    turn1_1x2: str = "",
    turn1_ou: str = "",
    turn1_ou_conv: str = "",   # O/U lean conviction dari Turn 1 ("strong"|"moderate"|"lean"|"")
    turn1_ah_side: str = "",
    turn1_1x2_conv: str = "",  # Sprint 1: self-reported LLM conviction ("strong"|"moderate"|"lean"|"")
    turn1_ah_conv: str = "",
    # Observabilitas arm Turn 1 (2026-08-01) — di-set `llm_service`, murni
    # PENANDA: tidak dibaca gate mana pun, hanya ikut ke reasoning agar arm bisa
    # direkonstruksi dari korpus tanpa re-run. Default "" → baris pra-2026-08-01
    # dan pemanggil lama tidak berubah bentuknya (tak ada tag yang ditambahkan).
    #   turn1_arm      : structured+logprobs | structured | legacy | legacy_fallback
    #                    | single_shot | off
    #   turn1_conv_src : logprobs | logprobs_degenerate | self_report | regex | none
    turn1_arm: str = "",
    turn1_conv_src: str = "",
    # Self-consistency vote share (SHADOW, 2026-08-05) — proporsi sampel Turn 1 yang
    # sepakat dgn pick kanonik. PENANDA MURNI, tidak dibaca gate mana pun.
    # SENGAJA field terpisah, BUKAN nilai baru untuk `turn1_conv_src`: di mode shadow
    # conviction tetap disetir sumber lama (logprobs_degenerate/self_report), jadi
    # menulis `conv_src=vote_shadow` akan MEMBOHONGI audit korpus tentang apa yang
    # sebenarnya menggerakkan keputusan. `conv_src=vote` baru sah dipakai kalau vote
    # dipromosikan jadi penyetir conviction.
    turn1_vote_share: float | None = None,
    home_off_mom: float | None = None,
    home_def_mom: float | None = None,
    away_off_mom: float | None = None,
    away_def_mom: float | None = None,
    home_xga_pm: float | None = None,
    away_xga_pm: float | None = None,
    # Asal nilai xGA di atas, dari `_resolve_xga` (llm_service): "ws" = xGA model
    # WhoScored (tervalidasi apps & tag kompetisi) vs "proxy" = gol kebobolan.
    # None/"proxy" → perlakuan lama (whitelist liga berlaku).
    home_xga_source: str | None = None,
    away_xga_source: str | None = None,
    home_streaks: dict | None = None,
    away_streaks: dict | None = None,
    cup_context: dict | None = None,
    uefa_phase_policy: dict | None = None,
    match_league: str | None = None,
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    n_home_matches: int | None = None,
    n_away_matches: int | None = None,
    home_form: str | None = None,
    away_form: str | None = None,
    home_avg_shots: float | None = None,
    away_avg_shots: float | None = None,
    league_ha_ratio: float | None = None,
    home_btts_rate: float | None = None,
    away_btts_rate: float | None = None,
    home_sc_features: dict | None = None,  # {"dvi","spt","cai","ibq","tci"}
    away_sc_features: dict | None = None,
    home_aerial_def: float | None = None,  # raw sc_aerial_duels_won_pct
    away_aerial_def: float | None = None,
    # ── DCI (Defensive Convergence Index) inputs ──
    home_ppda: float | None = None,
    away_ppda: float | None = None,
    home_xg_home_pm: float | None = None,    # home team's xG/match playing AT HOME
    away_xg_away_pm: float | None = None,    # away team's xG/match playing AWAY
    home_gf_home_pm: float | None = None,    # fallback for missing xG
    away_gf_away_pm: float | None = None,
    home_position: int | None = None,
    away_position: int | None = None,
    # `legacy` preserves the established LLM-primary 1X2 selector.  `bounded`
    # makes Python the sole decision authority; Turn 1 can then alter only the
    # final recommendation confidence through a signed, bounded signal.
    # Callers must opt in explicitly to the historical hybrid counterfactual.
    # The default remains Python-authoritative even if a caller accidentally
    # supplies an LLM assessment.
    one_x_two_policy_mode: str = "bounded",
    one_x_two_experimental_policy_weight: float = 0.015,
    legacy_diagnostic_authorized: bool = False,
    ou_probability_policy: str = "canonical",
    ou_disabled_rules: tuple[str, ...] = (),
    ah_direction_policy: str = AH_DIRECTION_POLICY,
) -> dict:
    """
    Python-driven market selection.  In the bounded 1X2 arm Python owns the
    1X2 direction/probability; all line selection and every other market stay
    on their existing policy.
    Output format compatible with _save_predictions() flat dict.
    """
    # UEFA club competitions: gate-gate yang di-tune dari liga domestik tidak valid di sini.
    # Backtest: Europa League AH 44% (lebih buruk dari random) → disable gates spesifik.
    _is_uefa_club = match_league in {
        "Champions League", "Europa League", "Conference League",
        "CONMEBOL Libertadores", "CONMEBOL Sudamericana",
        "AFC Champions League Elite", "Concacaf Champions Cup",
    }
    _uefa_policy = dict(uefa_phase_policy or {})
    _uefa_phase_active = bool(
        (
            _uefa_policy.get("effective_arm") == "PHASE"
            or (
                _uefa_policy.get("effective_arm") is None
                and _uefa_policy.get("status") == "ACTIVE"
            )
        )
        and _uefa_policy.get("phase_adjustment_applied")
        and _uefa_policy.get("used_for_final_prediction")
    )

    p1x2 = poisson_data.get("p1x2", {})
    ph   = float(p1x2.get("home", 33.3))
    pd_  = float(p1x2.get("draw", 33.3))
    pa   = float(p1x2.get("away", 33.3))
    p_btts_yes = float(poisson_data.get("p_btts", {}).get("yes", 50.0))
    from backend.core.ou_probability import canonical_table, probability as ou_probability, settlement as ou_settlement, PROBABILITY_POLICY_VERSION, LEGACY_POLICY_VERSION
    if ou_probability_policy not in {"canonical", "legacy_diagnostic"}:
        raise ValueError("UNKNOWN_OU_PROBABILITY_POLICY")
    _ou_canonical_error = None
    try:
        ou_table = canonical_table(poisson_data.get("total_distribution"))
    except (ValueError, TypeError) as exc:
        _ou_canonical_error = str(exc)
        ou_table = {}  # analysis placeholders are gated before ranking
    if ou_probability_policy == "legacy_diagnostic":
        ou_table = dict((poisson_data.get("ou_legacy_diagnostic") or {}).get("ou_table") or poisson_data.get("ou_table") or {})
    _ou_rules = frozenset(ou_disabled_rules)
    if not _ou_rules.issubset({"gap", "h2h", "xga", "dci", "pl_redirect", "cross_market"}):
        raise ValueError("UNKNOWN_OU_ABLATION")
    at_table = poisson_data.get("at_table", {})
    ah_table = poisson_data.get("ah_table", {})
    eu_table = poisson_data.get("eu_table", {})
    lam_home = float(poisson_data.get("lambda_home", 1.3))
    lam_away = float(poisson_data.get("lambda_away", 1.3))
    lam_gap  = abs(lam_home - lam_away)
    lam_sum  = lam_home + lam_away
    # "Sisi tim yang lebih kuat" bukan selalu outcome 1X2 paling mungkin: pada
    # match ketat, Draw bisa menjadi argmax walau Away sedikit di atas Home.
    # Handicap/EU hanya menerima sisi Home/Away, sedangkan semua keputusan 1X2
    # wajib memakai argmax tiga outcome agar Draw tidak diklasifikasikan Away.
    poisson_side_fav = "Home" if ph >= pa else "Away"
    poisson_fav = poisson_side_fav   # EU HDP tetap hanya memakai Home/Away.
    # Rounded ensemble probabilities can tie.  Draw takes precedence whenever
    # it shares the maximum, matching the draw-zone policy below; Home keeps
    # the historic tie-break only for a Home/Away tie without Draw.
    _draw_is_highest = pd_ >= ph and pd_ >= pa
    poisson_1x2_pick = (
        "Draw" if _draw_is_highest
        else ("Home" if ph >= pa else "Away")
    )

    # ── 1X2 — Hybrid LLM + Python ──
    # LLM Turn 1 direction dipakai sebagai pick awal — LLM punya konteks kualitatif
    # (injury, motivasi, taktik, berita terkini) yang tidak tercermin di Poisson.
    # Python kemudian menerapkan gates / override / caps berdasarkan statistik.
    #
    # Per-league historical win rates (dari data pasar & statistik liga):
    _LEAGUE_1X2_BASELINE: dict[str, dict[str, float]] = {
        "Premier League":    {"Home": 46.0, "Draw": 26.0, "Away": 28.0},
        "Championship":      {"Home": 47.0, "Draw": 26.0, "Away": 27.0},
        "League One":        {"Home": 46.0, "Draw": 27.0, "Away": 27.0},
        "League Two":        {"Home": 44.0, "Draw": 27.0, "Away": 29.0},
        "La Liga":           {"Home": 45.0, "Draw": 27.0, "Away": 28.0},
        "Serie A":           {"Home": 44.0, "Draw": 28.0, "Away": 28.0},
        "Bundesliga":        {"Home": 48.0, "Draw": 26.0, "Away": 26.0},
        "Ligue 1":           {"Home": 46.0, "Draw": 27.0, "Away": 27.0},
        # UEFA clubs: calibrated from 1,106 matches (2023/24 + 2024/25 + 2025/26).
        # UCL draw rate only 16% (high-scoring), UEL 21%, UECL 19%.
        "Champions League":  {"Home": 51.0, "Draw": 16.0, "Away": 33.0},
        "Europa League":     {"Home": 50.0, "Draw": 21.0, "Away": 29.0},
        "Conference League": {"Home": 47.0, "Draw": 19.0, "Away": 34.0},
    }
    _DEFAULT_1X2_BL = {"Home": 46.0, "Draw": 26.0, "Away": 28.0}
    _bl_1x2 = (
        _LEAGUE_1X2_BASELINE.get(match_league or "", _DEFAULT_1X2_BL)
        if match_league else _DEFAULT_1X2_BL
    )
    if _uefa_policy:
        _policy_prior = dict(_uefa_policy.get("one_x_two_prior") or {})
        if _policy_prior:
            _bl_1x2 = {
                "Home": float(_policy_prior.get("home", _bl_1x2["Home"])),
                "Draw": float(_policy_prior.get("draw", _bl_1x2["Draw"])),
                "Away": float(_policy_prior.get("away", _bl_1x2["Away"])),
            }

    # [Knockout] Leg-specific 1x2 shift from 1,106 UEFA matches:
    # Leg 1: away-friendly (UCL away 35% vs overall 33%). Leg 2: home-dominant (UCL home 57%).
    if (
        cup_context and not _uefa_policy
        and match_league in {"Champions League", "Europa League", "Conference League"}
    ):
        _is_ko_leg1 = cup_context.get("first_leg") is None and not cup_context.get("single_match")
        _is_ko_leg2 = cup_context.get("first_leg") is not None
        if _is_ko_leg1:
            # Leg 1: away teams play conservatively but steal results
            _bl_1x2 = {
                "Home": _bl_1x2["Home"] - 5.0,
                "Draw": _bl_1x2["Draw"] + 3.0,
                "Away": _bl_1x2["Away"] + 2.0,
            }
            logger.info(f"[Knockout] Leg 1 1x2 shift: Home-5, Draw+3, Away+2 ({match_league})")
        elif _is_ko_leg2:
            # Leg 2: home team pushes hard
            _bl_1x2 = {
                "Home": _bl_1x2["Home"] + 5.0,
                "Draw": _bl_1x2["Draw"] - 3.0,
                "Away": _bl_1x2["Away"] - 2.0,
            }
            logger.info(f"[Knockout] Leg 2 1x2 shift: Home+5, Draw-3, Away-2 ({match_league})")

    _bounded_1x2 = one_x_two_policy_mode == "bounded"
    if one_x_two_policy_mode not in {"legacy", "bounded"}:
        raise ValueError(f"UNKNOWN_1X2_POLICY_MODE: {one_x_two_policy_mode!r}")
    if one_x_two_policy_mode == "legacy" and not legacy_diagnostic_authorized:
        raise ValueError("LEGACY_1X2_DIAGNOSTIC_AUTHORIZATION_REQUIRED")
    # Ambil arah dari LLM Turn 1; bounded arm deliberately does not grant this
    # value decision authority.
    _llm_valid = turn1_1x2 in ("Home", "Away", "Draw")
    # Cleanup dead-code (moderate audit, 2026-07-04): dulu ada rencana two-tier
    # ambiguity (<3pp coinflip / 3-7pp moderate / >=8pp normal) via
    # _true_coinflip/_moderate_ambig/_match_ambiguous — didefinisikan tapi tak
    # pernah dipakai (superseded oleh cap tunggal abs(ph-pa)<5.0→conf<=0.57 di
    # bawah, lihat generic caps setelah 1x2 confidence calibration). Dihapus
    # supaya komentar tak menyesatkan; _ph_pa_gap dipertahankan (dipakai logging
    # DISAGREE + cap di bawah).
    _ph_pa_gap = abs(ph - pa)

    # Draw zone: draw probability genuine + match tidak didominasi satu tim.
    # Gate tunggal: pd >= 26% DAN draw tertinggi di antara 3 outcomes DAN tidak ada tim dominan.
    # (Jalur 23%-ambiguous dihapus — terlalu toleran, memunculkan banyak false draw di match ketat.)
    # WAJIB _draw_is_highest — tanpanya bisa trigger untuk Home=38%/Draw=26%/Away=36%.
    # Guard: ph/pa >= 50% → tim ada dominasi jelas → bukan draw zone.
    _draw_zone = (
        pd_ >= 26.0 and _draw_is_highest and ph < 50.0 and pa < 50.0
    )

    # ── LLM-Poisson agreement signals ──
    _llm_poi_agree = _llm_valid and turn1_1x2 == poisson_1x2_pick
    _scenario_d = (
        _llm_valid
        and turn1_1x2 == "Draw"
        and poisson_1x2_pick == "Away"
    )

    # ── LLM conviction signal dari Turn 1 verdict text ──
    # "Home advantage" / "Away likely" = strong → trust LLM direction
    # "Close match" / "balanced" = weak → Python draw override boleh fire
    _verdict_lower = turn1_verdict.lower() if turn1_verdict else ""
    if any(kw in _verdict_lower for kw in ("home advantage", "away likely", "home favou", "away favou", "strong")):
        _llm_conviction = "strong"
    elif any(kw in _verdict_lower for kw in ("close match", "balanced", "neutral", "even", "tight", "competitive")):
        _llm_conviction = "weak"
    else:
        _llm_conviction = "unknown"

    # ── Bad-form confidence cap ──────────────────────────────────────────────────
    # Sentinel mismatch (fix 2026-08-15): `calculate_form` mengembalikan STRING
    # "N/A" saat nol laga — bukan None, bukan "". Guard lama `if not form_str`
    # karena itu TAK PERNAH kena, dan `"N/A".upper().count("W")` = 0 sehingga tim
    # yang BELUM MAIN SAMA SEKALI dihukum sebagai form buruk. Komentar aslinya
    # ("unknown → jangan trigger gate") sudah menyatakan niatnya fail-OPEN; yang
    # salah sentinelnya, bukan kebijakannya. Terukur saat ditemukan: 148 dari 413
    # sisi-home fixture 7 hari ke depan ber-form "N/A" (36%).
    #
    # Ambang "≤1 menang" juga baru bermakna bila jendelanya cukup panjang. Dengan
    # 1 laga ia vacuously true — Union St.-Gilloise MENANG satu-satunya laganya
    # dan tetap kena `wins=1≤1` (2026-08-15). Dengan 2 laga, "≤1 dari 2" = 50%,
    # yang bukan form buruk. Minimum 3 adalah titik pertama di mana "≤1 menang"
    # benar-benar berarti di bawah rata-rata (≤33%), dan angkanya mengikuti
    # konvensi L5 yang SUDAH dipakai repo ini (`L5=disabled(0/3)` di seasonal
    # blend) — bukan knob baru yang harus dikalibrasi.
    #
    # Penghitungan per-KARAKTER, bukan per-token: `calculate_form` memberi
    # "W W D L W" (berspasi) sementara pemanggil lain bisa memberi "WWDLW", dan
    # filter token akan diam-diam mengubah bentuk kedua jadi "tak diketahui".
    #
    # TANPA killswitch: tak ada "arm kebijakan lama" yang layak dipertahankan —
    # menghukum tim yang belum bermain bukan kebijakan yang pernah dipilih siapa
    # pun. Rollback = revert commit.
    _UNKNOWN_L5_WINS = 99
    _MIN_FORM_SAMPLE = 3

    def _count_l5_wins(form_str: str | None) -> int:
        results = [ch for ch in (form_str or "").upper() if ch in ("W", "D", "L")]
        if len(results) < _MIN_FORM_SAMPLE:
            return _UNKNOWN_L5_WINS  # bukti tak cukup → jangan trigger gate
        return results.count("W")

    _home_l5_wins = _count_l5_wins(home_form)
    _away_l5_wins = _count_l5_wins(away_form)

    _bad_form_flag = (
        poisson_side_fav == "Home"
        and _home_l5_wins <= 1
        and lam_gap < 1.0
        and ph < 60.0
    )
    if _bad_form_flag:
        logger.info(
            f"[PySelect] Bad-form cap: home L5 wins={_home_l5_wins}≤1, "
            f"lam_gap={lam_gap:.2f}<1.0, ph={ph:.1f}%<60% → conf cap 0.57"
        )

    # ── LLM-primary 1x2 direction (Framework B) ──────────────────────────────────
    # Backtest 1228 match (qwen3.5:4b): LLM=60.9% vs Poi=56.4%
    # Agreement (69.7%): 69.2% acc. Disagree: LLM wins 156:100.
    # Scenario D (LLM=Draw+Poi=Away): override ke Poisson (46% vs 27%).
    if _bounded_1x2:
        pick_1x2 = poisson_1x2_pick
        logger.info(
            "[1X2-Bounded] Python authority: pick=%s (H=%.1f D=%.1f A=%.1f)",
            pick_1x2, ph, pd_, pa,
        )
    elif _llm_valid:
        # Sprint 2: Scenario D override dihilangkan. Analysis 300-match (3 OOS runs)
        # tunjukkan LLM Draw picks hit 10/11 = 91% dengan GPT-4o-mini (vs qwen baseline 27%).
        # Trust LLM Draw direction bahkan di Scenario D. Guard: conviction=lean skip
        # (LLM uncertain, fallback ke Poisson Away masih logical).
        if _scenario_d and turn1_1x2_conv == "lean":
            pick_1x2 = "Away"
            logger.info(
                f"[PySelect] Scenario D + lean conviction → pick Away (LLM uncertain)"
            )
        else:
            pick_1x2 = turn1_1x2
            if _scenario_d:
                logger.info(
                    f"[PySelect] Scenario D trust LLM Draw (conviction={turn1_1x2_conv or 'default'}, "
                    f"300-match data: LLM Draw = 91% hit)"
                )
            if _llm_poi_agree:
                logger.info(
                    f"[PySelect] LLM+Poi AGREE: {pick_1x2} "
                    f"(ph={ph:.1f}% pd={pd_:.1f}% pa={pa:.1f}%)"
                )
            else:
                logger.info(
                    f"[PySelect] LLM DIVERGE: LLM={turn1_1x2} vs Poi={poisson_1x2_pick} "
                    f"(ph={ph:.1f}% pd={pd_:.1f}% pa={pa:.1f}%, gap={_ph_pa_gap:.1f}pp)"
                )
    else:
        # LLM off (backtest/empty) → Poisson fallback identik dgn sebelumnya
        if _draw_zone:
            pick_1x2 = "Draw"
            logger.info(
                f"[PySelect] LLM off → Draw zone: pd={pd_:.1f}%>=26%, "
                f"ph={ph:.1f}% pa={pa:.1f}% < 50% → Draw"
            )
        else:
            pick_1x2 = poisson_1x2_pick
            logger.info(f"[PySelect] LLM off → Poisson: {poisson_1x2_pick}")

    # [0.6] NT lintas-konfederasi: trust Poisson opponent-adjusted saat DISAGREE.
    # Deep-dive 2026-06-13 (620 match NT): pipeline LLM-primary menang tipis di
    # disagreement keseluruhan (61:54) → override menyeluruh DITOLAK. TAPI di
    # lintas-konfederasi: pipeline 40% (n=20), 1/9 di beda-pick vs Poisson DC-NT
    # 55%, 4/9; harness PIT independen (n=202): adj 53.5% vs raw 35.1%. Bias
    # strength-of-schedule = fenomena lintas-konfederasi by definition → override
    # SEMPIT di situ saja; intra-konfederasi tetap LLM-primary. Syarat dc_source
    # == "nt" memastikan Poisson yang dipercaya memang versi terkoreksi (kalau
    # DC-NT gate menolak (minnow), Poisson masih raw → LLM tetap primary).
    _nt_xconf_override = False
    _nt_label_deferred = False   # cacat #3: [0.6a] defer (no-ladder) → guard akhir suppress
    if (not _bounded_1x2 and _llm_valid and not _llm_poi_agree and not _scenario_d
            and pick_1x2 != poisson_1x2_pick
            and poisson_data.get("dc_source") == "nt"):
        try:
            from backend.core.math.dc_ratings_nt import confederation_of as _conf_of
            _hcf, _acf = _conf_of(home_team), _conf_of(away_team)
        except Exception:
            _hcf = _acf = None
        if _hcf and _acf and _hcf != _acf:
            # [0.6a] FALLBACK label-patch (cacat #1): jalur UTAMA kini λ-anchor di
            # llm_service [NT-MktAnchor] — shrink λ DC-NT→pasar saat konsensus, bikin
            # SEMUA market koheren. Bila λ-anchor fired, λ sudah Home-favored →
            # _llm_poi_agree=True → blok override ini tak dimasuki (sub-cabang ini
            # unreachable). Sub-cabang tetap ada utk kasus DEGRADASI: ladder
            # totals/spreads absen (λ pasar tak bisa diturunkan) tapi h2h ada →
            # patch arah 1x2 saja (EU/O-U/BTTS tetap DC-NT — incoherent, tapi lebih
            # baik dari override flip ke arah salah).
            # Defer ke konsensus LLM+pasar: kalau pick LLM == favorit pasar
            # (argmax implied h2h) DAN pasar condong ke pick LLM ≥10pp di atas pick
            # DC-NT → JANGAN override. Teori: 2 sinyal kurang-independen (pasar efisien
            # + LLM kualitatif) vs 1 model. Validasi DC-NT 54.5% (n=303 PIT) berdiri di
            # populasi UMUM; deferral hanya menyentuh sub-sel langka di mana market likuid
            # ADA & LLM independen setuju dgn pasar (audit 15769: LLM=Home,strong +
            # pasar USA 45.9% vs DC-NT Paraguay → override flip ke arah SALAH). Fires
            # jarang (≈5/366 NT x-confed punya odds); co-fire dgn divergence guard
            # (cap conf + suppress value-bet). UNVALIDATED (korpus NT-odds n≈5) →
            # re-cek saat korpus numpuk.
            _h2h_o = (market_odds or {}).get("h2h") or {}
            _imp = {
                "Home": _h2h_o.get("implied_home"),
                "Draw": _h2h_o.get("implied_draw"),
                "Away": _h2h_o.get("implied_away"),
            }
            _mkt_liquid = _imp["Home"] is not None and _imp["Away"] is not None
            _mkt_fav = max((k for k in _imp if _imp[k] is not None),
                           key=lambda k: _imp[k], default=None) if _mkt_liquid else None
            _llm_pick = pick_1x2   # blm di-override → masih pick LLM
            _lead_pp = ((_imp.get(_llm_pick) or 0.0) - (_imp.get(poisson_1x2_pick) or 0.0)) * 100 \
                if _mkt_liquid else 0.0
            if _mkt_liquid and _llm_pick == _mkt_fav and _lead_pp >= 10.0:
                # cacat #3: arah 1x2 di-defer ke LLM/pasar, TAPI ph/pd/pa + EU/O-U/BTTS
                # masih DC-NT (incoherent). Tandai → guard akhir cap conf + suppress
                # value-bet (tutup celah 10-15pp di jalur no-ladder; λ-anchor sudah
                # menutupnya di jalur ladder).
                _nt_label_deferred = True
                logger.info(
                    f"[PySelect] NT x-confed override SKIPPED — konsensus LLM+pasar: "
                    f"LLM={_llm_pick}=mkt_fav (implied {(_imp[_llm_pick] or 0)*100:.1f}% vs "
                    f"DC-NT {poisson_1x2_pick} {(_imp.get(poisson_1x2_pick) or 0)*100:.1f}%, lead {_lead_pp:+.1f}pp) "
                    f"→ trust 2-vs-1, arah TAK di-flip, no-bet ({_hcf} vs {_acf})"
                )
            else:
                logger.info(
                    f"[PySelect] NT x-confed override: LLM={pick_1x2} → Poisson(adj)={poisson_1x2_pick} "
                    f"({_hcf} vs {_acf}; PIT adj 54.5% vs raw 42.9%, n=303)"
                )
                pick_1x2 = poisson_1x2_pick
                _nt_xconf_override = True

    # [0.5] Draw override — Python inject Draw ketika _draw_zone aktif + LLM conviction tidak kuat
    # Guard: LLM conviction "strong" → trust LLM direction, skip override.
    # Kondisi override identik dengan jalur LLM-off di atas (pd >= 26%, draw tertinggi, tak ada dominasi).
    if not _bounded_1x2 and _llm_valid and _draw_zone and pick_1x2 != "Draw":
        if _llm_conviction in ("weak", "unknown"):
            _old_pick = pick_1x2
            pick_1x2 = "Draw"
            logger.info(
                f"[PySelect] Draw override: {_old_pick}→Draw "
                f"(pd={pd_:.1f}%>=26%, conv={_llm_conviction}, verdict='{turn1_verdict[:40]}')"
            )

    # [1] Draw safety net — override jika Poisson draw prob sangat rendah
    if pick_1x2 == "Draw" and pd_ < 20.0 and not _draw_is_highest:
        logger.info(
            f"[PySelect] Draw safety: pd={pd_:.1f}%<20% dan bukan tertinggi "
            f"→ override ke {poisson_1x2_pick}"
        )
        pick_1x2 = poisson_1x2_pick

    # [2] Home skeptic gate — hindari Home pick yang lemah ketika lambda gap kecil.
    # Backtest: ph 45-50% dengan lam_gap 0.29-0.41 = 67% wrong rate.
    # Gate diperluas: lam_gap < 0.3→0.5, ph < 45→50 untuk catch zona terparah.
    # GUARD: hanya flip ke Away jika pa >= ph (Away memang lebih probable).
    if pick_1x2 == "Home" and lam_gap < 0.5 and ph < 50.0 and pa >= ph - 5.0:
        _skeptic_new = "Draw" if (pd_ >= 25.0 and _draw_is_highest) else "Away"
        if not _bounded_1x2 and _llm_poi_agree:
            # LLM+Poisson agree Home (69.2% acc) → skip skeptic
            logger.info(
                f"[PySelect] Home skeptic (skip): LLM+Poi agree Home "
                f"(69.2% backtest acc) → trust agreement"
            )
        elif (not _bounded_1x2 and _llm_valid and turn1_1x2 == "Home"
              and turn1_1x2_conv != "lean"):
            # Sprint 2: LLM-primary preservation. Jika LLM picks Home dengan non-lean conviction,
            # trust LLM direction — Home skeptic dikalibrasi pre-LLM, sekarang LLM provide signal.
            # Analysis 300-match: DISAGREE → LLM 53% vs Poi override 11% (besar sekali gap).
            logger.info(
                f"[PySelect] Home skeptic (skip): LLM picks Home (conviction={turn1_1x2_conv or 'default'}) "
                f"→ trust LLM (DISAGREE/Poi-override acc 11% per 300-match analysis)"
            )
        elif _skeptic_new == "Away" and ph > pa:
            # Home masih lebih probable dari Away — jangan flip, biarkan conf cap menangani
            logger.info(
                f"[PySelect] Home skeptic (skip): lam_gap={lam_gap:.2f}<0.5 tapi "
                f"ph={ph:.1f}% > pa={pa:.1f}% → tetap Home (conf akan di-cap)"
            )
        else:
            logger.info(
                f"[PySelect] Home skeptic: lam_gap={lam_gap:.2f}<0.5, ph={ph:.1f}%<50%, "
                f"pa={pa:.1f}% → {_skeptic_new}"
            )
            pick_1x2 = _skeptic_new

    # poisson_side_fav tetap = sisi statistik Home/Away. Tidak di-overwrite oleh
    # pick_1x2 agar AH/EU downstream tidak tercemar oleh 1x2 gates.
    # AH follows its own expected-margin policy; EU follows poisson_fav.

    model_pct_1x2 = ph if pick_1x2 == "Home" else (pa if pick_1x2 == "Away" else pd_)

    # [5] Bookmaker odds untuk edge calculation + edge-flip jika negative edge besar
    h2h_odds = (market_odds or {}).get("h2h", {})
    _1x2_noodds_tag = ""
    _draw_value_flip_shadow: dict | None = None
    _draw_value_shadow_tag = ""
    if h2h_odds:
        implied_home = float(h2h_odds.get("implied_home", _bl_1x2["Home"] / 100)) * 100
        implied_draw = float(h2h_odds.get("implied_draw", _bl_1x2["Draw"] / 100)) * 100
        implied_away = float(h2h_odds.get("implied_away", _bl_1x2["Away"] / 100)) * 100

        implied_1x2 = (
            implied_home if pick_1x2 == "Home" else
            implied_away if pick_1x2 == "Away" else
            implied_draw
        )
        _current_odds_edge = model_pct_1x2 - implied_1x2

        # Bookmaker odds edge-flip (simplified): jika pick kita punya negative edge besar
        # tapi sisi lain (H/A) punya positive edge → flip ke value pick.
        #
        # Away-strength guard (league-agnostic): jika Poisson sendiri menunjukkan Away
        # lebih kuat (λ_away ≥ λ_home, atau pa ≥ 35%), jangan flip ke Home hanya karena
        # odds terlihat "value" — itu biasanya public money bias, bukan mispricing nyata.
        _away_statistically_strong = (
            (lam_away >= lam_home) or       # Away expected lebih banyak gol
            (pa >= 35.0) or                 # Away punya win prob cukup tinggi
            (implied_away - pa > 15.0)      # Bookmaker jauh lebih yakin Away dari Poisson
                                            # → Poisson underestimate Away, jangan flip ke Home
        )

        if _current_odds_edge < -5.0:
            _odds_edges = {"Home": ph - implied_home, "Away": pa - implied_away}
            _best_ha = max(_odds_edges, key=lambda k: _odds_edges[k])
            _best_ha_edge = _odds_edges[_best_ha]
            _best_ha_pct = ph if _best_ha == "Home" else pa
            # Jika flip ke Home tapi Away lebih kuat secara statistik → blokir
            _flip_blocked = (_best_ha == "Home" and _away_statistically_strong)
            # Jika model dan pasar setuju arah (keduanya favor outcome yg sama) → blokir flip.
            # Negative edge berarti "tidak ada value bet", bukan "arah salah".
            _flip_against_poisson = (
                (_best_ha == "Away" and ph > pa) or   # Poisson favor Home, jangan flip ke Away
                (_best_ha == "Home" and pa > ph)       # Poisson favor Away, jangan flip ke Home
            )
            # Sprint 2 fix: blokir odds-flip kalau LLM+Poisson DISAGREE dengan conviction non-lean.
            # Analysis 300-match: DISAGREE → odds-flip ke Poi direction = 0/13 hit rate (disaster).
            # Sprint 2.1 bugfix: extended to include LLM=Draw direction. 4 matches previously
            # overridden from LLM=Draw → final=Home/Away actually ended as Draw (0/4 hit).
            # Trust LLM-primary principle regardless of direction (Home/Draw/Away).
            _flip_against_llm = (
                not _bounded_1x2
                and _llm_valid
                and not _llm_poi_agree
                and turn1_1x2 in ("Home", "Draw", "Away")
                and _best_ha != turn1_1x2
                and turn1_1x2_conv != "lean"
            )
            if _flip_blocked:
                logger.info(
                    f"[PySelect] odds-flip BLOCKED: flip→Home tapi Away lebih kuat "
                    f"(λ_away={lam_away:.2f} vs λ_home={lam_home:.2f}, pa={pa:.1f}%)"
                )
            elif _flip_against_poisson:
                logger.info(
                    f"[PySelect] odds-flip BLOCKED: Poisson dan pasar setuju arah "
                    f"(ph={ph:.1f}% vs pa={pa:.1f}%), negative edge bukan sinyal arah salah"
                )
            elif _flip_against_llm:
                logger.info(
                    f"[PySelect] odds-flip BLOCKED: LLM picks {turn1_1x2} "
                    f"(conviction={turn1_1x2_conv or 'default'}), Sprint 2 guard "
                    f"(DISAGREE→Poi-flip 0/13 hit per 300-match analysis)"
                )
            elif _best_ha_edge > 0 and _best_ha != pick_1x2 and _best_ha_pct >= 28.0:
                logger.info(
                    f"[PySelect] 1X2 odds-flip: {pick_1x2}(odds_edge={_current_odds_edge:+.1f}%) "
                    f"→ {_best_ha}(odds_edge={_best_ha_edge:+.1f}%)"
                )
                pick_1x2 = _best_ha
                model_pct_1x2 = _best_ha_pct
                implied_1x2 = implied_home if _best_ha == "Home" else implied_away

        # The production odds-flip intentionally evaluates only Home/Away.  Do
        # not change the pick until forward evidence exists, but preserve a
        # complete counterfactual whenever Draw was the omitted best-value leg.
        _draw_edge = pd_ - implied_draw
        _best_home_away_edge = max(ph - implied_home, pa - implied_away)
        _final_pick_edge = model_pct_1x2 - implied_1x2
        if (
            _current_odds_edge < -5.0
            and pick_1x2 != "Draw"
            and _draw_edge > 0.0
            and _draw_edge > _best_home_away_edge
        ):
            _draw_value_flip_shadow = {
                "candidate": "Draw",
                "model_probability": round(pd_ / 100.0, 8),
                "implied_probability": round(implied_draw / 100.0, 8),
                "edge": round(_draw_edge, 1),
                "production_prediction": pick_1x2,
                "production_edge": round(_final_pick_edge, 1),
                "reason": "h2h_odds_flip_home_away_only",
            }
            _draw_value_shadow_tag = (
                f" [DRAW-VALUE-SHADOW candidate=Draw edge={_draw_edge:+.1f}% "
                f"production={pick_1x2} edge={_final_pick_edge:+.1f}%]"
            )
            logger.info(
                f"[PySelect] draw-value shadow: Draw edge={_draw_edge:+.1f}% "
                f"> best H/A={_best_home_away_edge:+.1f}% while production stays {pick_1x2}"
            )
    else:
        implied_1x2 = _bl_1x2.get(pick_1x2, 46.0)
        # Audit kelas-2: tag-only (KEEP-FLAGGED). edge_1x2 vs baseline liga tetap
        # dihitung — tanpa quote ia hanya konteks; 1X2 BB-hard-excluded, odds-flip
        # ada di dalam `if h2h_odds`, dan value-bet skip tanpa odds.
        # Uji sinyal: edge-vs-baseline tak menambah info di atas model% (LRT negatif).
        _1x2_noodds_tag = " [1x2-no-odds: implied=baseline liga]"

    edge_1x2 = round(model_pct_1x2 - implied_1x2, 1)

    # [4] Confidence calibration dengan agreement-based modifiers:
    conf_1x2 = _calibrate_confidence(model_pct_1x2, edge=edge_1x2, market="1x2")

    # ── Agreement-based modifiers (legacy arm) ────────────────────────────────
    # AGREE boost +0.03 = PRODUCTION tapi ketat: hanya saat LLM arah == model arah; tak flip
    # pick; tak menembus cap (caps min() jalan SETELAH → auto-clamp); guard/suppressed nanti
    # batalkan (di-track blocked_reason). DISAGREE penalty TETAP shadow (tak diterapkan).
    # _fwb_delta = nilai shadow (intent); _fwb_applied_intent = boost ditambahkan ke conf.
    # BELUM terbukti nambah skill OOS → forward eval (shadow vs production) wajib.
    _LLM_BOOST_ON = os.getenv("LLM_CONFIDENCE_BOOST_ENABLED", "true").lower() in ("1", "true", "yes")
    _LLM_BOOST_MAX = float(os.getenv("LLM_CONFIDENCE_BOOST_MAX", "0.03"))
    _fwb_delta = 0.0
    _fwb_applied_intent = False
    _conf_pre_fwb = conf_1x2
    if not _bounded_1x2 and _llm_valid:
        if _llm_poi_agree:
            if model_pct_1x2 >= 80.0:
                # Extreme-favourite variance cap (Coventry 0-0 Sheff Wed: ph=87% → 0-0,
                # semua market kalah). Cap TETAP produksi; boost diserap cap → delta 0.
                conf_1x2 = min(conf_1x2, 0.70)
            else:
                _fwb_delta = min(_LLM_BOOST_MAX, 0.03)    # AGREE boost
                if _LLM_BOOST_ON:
                    conf_1x2 = min(conf_1x2 + _fwb_delta, 0.76)   # PRODUCTION apply
                    _fwb_applied_intent = True
        elif _scenario_d:
            # Scenario D override → modest confidence (cap, bukan boost) → TETAP produksi
            conf_1x2 = min(conf_1x2, 0.62)
        else:
            # Disagreement penalty → SHADOW (produksi tak di-penalti)
            _fwb_delta = -(0.025 if _llm_conviction == "weak" else 0.015)
    # Keep the pre-cap value separate from the reported final confidence.  The
    # reconciliation block later can then state whether the boost survived all
    # risk caps instead of merely whether it was attempted here.
    _conf_after_fwb_pre_cap = conf_1x2

    # ── Generic caps (tetap berlaku setelah agreement modifiers) ──
    _risk_cap_1x2 = 1.0
    if lam_gap < 0.3:
        conf_1x2 = min(conf_1x2, 0.60)
        _risk_cap_1x2 = min(_risk_cap_1x2, 0.60)
    if abs(ph - pa) < 5.0:
        conf_1x2 = min(conf_1x2, 0.57)
        _risk_cap_1x2 = min(_risk_cap_1x2, 0.57)
    if abs(edge_1x2) < 3.0:
        conf_1x2 = min(conf_1x2, 0.57)
        _risk_cap_1x2 = min(_risk_cap_1x2, 0.57)
    if _bad_form_flag:
        conf_1x2 = min(conf_1x2, 0.57)
        _risk_cap_1x2 = min(_risk_cap_1x2, 0.57)
    # Draw override inherently uncertain → cap confidence
    _draw_overrode = (
        not _bounded_1x2
        and pick_1x2 == "Draw"
        and turn1_1x2 != "Draw"
        and _llm_valid
    )
    if _draw_overrode:
        conf_1x2 = min(conf_1x2, 0.62)
        _risk_cap_1x2 = min(_risk_cap_1x2, 0.62)

    _llm_signal = "legacy"
    _bounded_delta_requested = 0.0
    _bounded_delta_applied = 0.0
    _confidence_before_llm = conf_1x2

    # ── Form-vs-λ DISAGREEMENT flag → conf haircut kecil (PRODUCTION; bukan λ/flip) ──
    # Adjusted L5 form (recency+competition) berlawanan arah dgn pick model → turunkan
    # kepercayaan SEDIKIT. Aturan keras: TIDAK flip pick, TIDAK ubah λ, TIDAK suppress VB.
    _form_disagree = False
    _form_hc = 0.0
    _l5adj = (poisson_data.get("l5_adjusted") or {})
    _ha = (_l5adj.get("home") or {}).get("adjusted_l5_points")
    _aa = (_l5adj.get("away") or {}).get("adjusted_l5_points")
    if (os.environ.get("L5_FORM_DISAGREEMENT_ENABLED", "true").lower() in ("1", "true", "yes")
            and _ha is not None and _aa is not None and pick_1x2 in ("Home", "Away")):
        _form_dir = "Home" if _ha - _aa >= 1.0 else ("Away" if _aa - _ha >= 1.0 else None)
        if _form_dir and _form_dir != pick_1x2:
            _form_hc = float(os.environ.get("L5_FORM_DISAGREEMENT_HAIRCUT", "0.02"))
            _old_cf = conf_1x2
            conf_1x2 = round(max(0.52, conf_1x2 - _form_hc), 4)
            _form_disagree = True
            logger.info(
                f"[Form-Disagree] adj-form condong {_form_dir} (H={_ha} A={_aa}) lawan pick "
                f"{pick_1x2} → conf {_old_cf:.3f}→{conf_1x2:.3f} (haircut {_form_hc}, no flip/λ)")
    poisson_data["l5_form_disagreement"] = {"flag": _form_disagree, "haircut": _form_hc,
                                            "home_adj_pts": _ha, "away_adj_pts": _aa}

    # Bounded arm deliberately runs after every deterministic confidence haircut
    # and then reapplies the same risk cap.  It cannot change model probability,
    # edge, direction, a hard gate, or cross the global confidence floor.
    if _bounded_1x2:
        _confidence_before_llm = conf_1x2
        _llm_signal = llm_signal(
            llm_pick=turn1_1x2,
            python_pick=pick_1x2,
            available=_llm_valid,
        )
        _bounded_delta_requested = experimental_policy_weight(
            _llm_signal, one_x_two_experimental_policy_weight,
        )
        _candidate_conf = _confidence_before_llm + _bounded_delta_requested
        conf_1x2 = round(max(0.52, min(_candidate_conf, _risk_cap_1x2)), 4)
        _bounded_delta_applied = round(conf_1x2 - _confidence_before_llm, 4)
        _conf_after_fwb_pre_cap = conf_1x2
        logger.info(
            "[1X2-Bounded] signal=%s LLM=%s Python=%s conf %.3f→%.3f requested=%+.3f applied=%+.3f",
            _llm_signal, turn1_1x2 or "-", pick_1x2, _confidence_before_llm,
            conf_1x2, _bounded_delta_requested, _bounded_delta_applied,
        )

    _agree_tag = (
        f"BOUNDED_{_llm_signal.upper()}" if _bounded_1x2 else
        ("AGREE" if _llm_poi_agree else "SCENARIO_D" if _scenario_d
         else "DRAW_OVERRIDE" if _draw_overrode
         else "NT_XCONF_POI" if _nt_xconf_override
         else "DISAGREE" if _llm_valid else "LLM_OFF")
    )

    # Gate tracking — pisahkan sentinel "di-gate ke 0.52" dari "memang lemah".
    # Di-set di tiap titik collapse; flag final `gated` ditentukan sebelum Platt
    # (reason ada DAN conf masih ≤0.52 — boost setelah gate membatalkan flag).
    _gate_reason_ou: str | None = None
    _gate_reason_ah: str | None = None
    _gate_reason_eu: str | None = None

    # shadow tag: DELTA modifier FwB yg di-shadow-kan (#3 rekonstruksi dari conf final)
    _shadow_tag = f" [fwb_delta={_fwb_delta:+.3f}]" if abs(_fwb_delta) > 1e-6 else ""
    _fdis_tag = f" [form-disagree {_form_hc:.2f}]" if _form_disagree else ""
    # ── Tag arm Turn 1 ────────────────────────────────────────────────────────
    # Ditaruh di EKOR reasoning (idiom repo untuk tag) supaya parser lama tak
    # patah: `analysis_phase1.py` mencocokkan `conv=weak`, dan backtest/ablation
    # membaca `model=…% vs implied=…%` — dua-duanya di posisi yang tak bergeser.
    #
    # `conv_pick` SENGAJA ikut walau terlihat redundan dengan `conv=` di depan:
    # keduanya sinyal BERBEDA yang bisa BERLAWANAN. `conv=` adalah
    # `_llm_conviction`, hasil keyword-match pada `overall_assessment`; sedangkan
    # yang men-drive gate Home-skeptic (:812) dan Scenario D adalah
    # `turn1_1x2_conv`, conviction per-pick. Terverifikasi berbeda di match 22924
    # (verdict "Home advantage"→conv=strong, tapi pick conviction "lean") → audit
    # korpus yang hanya membaca `conv=` sedang membaca variabel yang salah.
    _t1_arm_tag = (
        f" [t1:{turn1_arm or '?'} conv_src={turn1_conv_src or '?'} "
        f"conv_pick={turn1_1x2_conv or '-'}"
        + (f" vote_share={turn1_vote_share:.2f}" if turn1_vote_share is not None else "")
        + "]"
        if (turn1_arm or turn1_conv_src) else ""
    )
    _1x2_odds_key = {"Home": "home", "Draw": "draw", "Away": "away"}.get(pick_1x2)
    _1x2_entry_odds = h2h_odds.get(_1x2_odds_key) if _1x2_odds_key else None
    _1x2_executable = valid_executable_odds(_1x2_entry_odds)
    result_1x2 = {
        "prediction": pick_1x2,
        # Exact probability is a model fact; confidence is a separate
        # risk-calibrated recommendation score and may be capped below it.
        "model_probability": round(model_pct_1x2 / 100.0, 8),
        "confidence": conf_1x2,
        "confidence_basis": "risk_adjusted",
        "draw_value_flip_shadow": _draw_value_flip_shadow,
        "fwb_shadow_delta": round(_fwb_delta, 4),
        "form_disagreement_flag": _form_disagree,
        "form_disagreement_haircut": _form_hc,
        "selection_authority": "python_deterministic" if _bounded_1x2 else "legacy_hybrid",
        "llm_signal": _llm_signal,
        # This is policy-owned heuristic display adjustment, NOT a probability
        # forecast emitted by DeepSeek and not an economic eligibility input.
        "experimental_policy_weight_requested": round(_bounded_delta_requested, 4),
        "experimental_policy_weight_applied": round(_bounded_delta_applied, 4),
        "confidence_before_llm": round(_confidence_before_llm, 4),
        "confidence_after_llm": round(conf_1x2, 4),
        "entry_odds": float(_1x2_entry_odds) if _1x2_executable else None,
        "quote_source": "exact_h2h" if _1x2_executable else "missing",
        "execution_status": "EXECUTABLE" if _1x2_executable else "ANALYSIS_ONLY",
        "reasoning": (
            f"{'Python' if _bounded_1x2 else 'LLM'}={pick_1x2 if _bounded_1x2 else (turn1_1x2 or 'n/a')} "
            f"LLM={turn1_1x2 or 'n/a'} Poi={poisson_1x2_pick} [{_agree_tag}] conv={_llm_conviction} → final={pick_1x2}; "
            f"Poisson: H={ph:.1f}% D={pd_:.1f}% A={pa:.1f}%; "
            f"λ_gap={lam_gap:.2f}; "
            f"model={model_pct_1x2:.1f}% vs implied={implied_1x2:.1f}% → edge={edge_1x2:+.1f}%"
            + _1x2_noodds_tag + _draw_value_shadow_tag + _shadow_tag + _fdis_tag + _t1_arm_tag
        ),
    }

    # ── BTTS (100% Python) ──
    home_nss = (home_streaks or {}).get("no_score_streak", 0)
    away_nss = (away_streaks or {}).get("no_score_streak", 0)
    has_drought = (home_nss >= 2) or (away_nss >= 2)
    h_xga = float(home_xga_pm or 0)
    a_xga = float(away_xga_pm or 0)

    # Null-kan xGA jika league tidak di-cover Understat.
    # Tim yang baru turun kelas (mis. Almere di Eerste Divisie) masih punya xGA dari liga lama
    # di DB — data stale itu bisa bikin gate salah asumsikan "ada xGA coverage".
    # Tier 3 (NT) diturunkan dari sumber kanonik `_NT_COMPETITIONS`, tidak lagi
    # didaftar manual. FIX (audit kelas-1 #4): daftar hardcoded lama memuat 3 nama
    # yang TIDAK PERNAH cocok dengan nama liga di DB — "Asian Cup", "UEFA European
    # Championship", "International Friendlies" (kanonik: "AFC Asian Cup", "EURO",
    # "FIFA Friendlies") — plus "CONCACAF Gold Cup" yang tak dikenal sistem,
    # "CONMEBOL WC Qualifiers" dobel, dan "CONCACAF Nations League" yang hilang.
    # Akibatnya xGA di-null diam-diam untuk kompetisi tersebut → seluruh gate xGA
    # BTTS mati, persis kebalikan dari maksud komentar Tier 3 di bawah.
    from backend.core.config import _NT_COMPETITIONS as _NT_XGA_COMP
    _XGA_LEAGUES = {
        # Tier 1: Understat native (high quality xG tracking)
        "Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1",
        "Eredivisie", "Russian Premier League",
        # Tier 2: thestatsdontlie coverage (100% teams, reliable xG)
        "Championship", "League One", "League Two",       # English lower
        "2. Bundesliga", "Serie B", "Ligue 2",            # Second divisions
        "Süper Lig", "Scottish Premiership",               # Full coverage leagues
        "Primeira Liga", "Ekstraklasa",                    # Iberian + Polish
        "Eerste Divisie", "Pro League",                    # Dutch/Belgian
    } | _NT_XGA_COMP
    # Tier 3: NT competitions — xGA dari synthetic Sofascore stats (sc_xg_per_match)
    # atau xg_per_match aggregate; tidak ada Understat tapi xGA riil tersedia via nt_service.
    #
    # FIX (2026-07-29): daftar di atas hanya mengenali xGA dari Understat/TSDL, jadi
    # dua liga TIER A — "Brasileirão Série A" & "MLS" — ke-null padahal 20/20 dan
    # 30/30 timnya punya `ws_xga_per_match` (keanggotaan Tier A LITERALLY didefinisikan
    # oleh ws_xga>0). Menambah dua nama akan usang lagi; kelayakan kini diturunkan
    # dari ASAL DATA: bila `_resolve_xga` melaporkan sumber tepercaya ("ws" = xGA model
    # WhoScored, sudah tervalidasi apps≥2 + tag kompetisi == match ini), whitelist
    # tak perlu dilewati sama sekali dan liga baru ikut otomatis.
    #
    # Syarat KEDUA sisi tepercaya — bukan salah satu. h_xga & a_xga dipakai bersama
    # (P(away cetak|h_xga) × P(home cetak|a_xga)); mencampur xGA model di satu sisi
    # dengan proxy gol-kebobolan di sisi lain = mixed-anchor bias, kelas kesalahan
    # yang sama yang ditutup audit kelas-2 untuk anchor EU.
    # "ws" = xGA model WhoScored; "xg_model" = xGA RIIL dari agregat MatchStatistics
    # (venue) atau musim Understat/TSDL yang terbukti BUKAN salinan gol kebobolan.
    # "proxy"/None = gol kebobolan → whitelist tetap berlaku.
    _TRUSTED_XGA_SOURCES = {"ws", "xg_model"}
    _xga_both_trusted = (
        home_xga_source in _TRUSTED_XGA_SOURCES
        and away_xga_source in _TRUSTED_XGA_SOURCES
    )
    # Killswitch: di arm legacy tag sumber TIDAK ikut memutuskan → whitelist jadi
    # satu-satunya penentu, dan kondisi di bawah tereduksi persis ke bentuk
    # pra-2026-07-29. `_xga_both_trusted` sengaja TIDAK dipalsukan (mis. dengan
    # mengosongkan _TRUSTED_XGA_SOURCES di arm legacy): variabel itu adalah klaim
    # FAKTUAL tentang data, dan mengubah artinya membuat killswitch ini diam-diam
    # ikut mengubah pembaca lain yang ditambahkan nanti.
    _xga_gate_bypass = _xga_both_trusted and not _XGA_GATE_LEGACY
    if match_league and match_league not in _XGA_LEAGUES and not _xga_gate_bypass:
        h_xga = 0.0
        a_xga = 0.0
        if _xga_both_trusted:
            # Hanya mungkin di arm legacy → divergensi antar-arm terbaca dari log
            # produksi tanpa perlu menjalankan ulang match-nya.
            logger.info(
                f"[PySelect] xGA nulled [XGA_GATE_LEGACY=1]: league='{match_league}' "
                f"di luar whitelist; sumber tepercaya (home={home_xga_source}, "
                f"away={away_xga_source}) SENGAJA diabaikan di arm legacy"
            )
        else:
            logger.info(
                f"[PySelect] xGA nulled: league='{match_league}' di luar whitelist xGA "
                f"dan sumber tak tepercaya (home={home_xga_source or 'n/a'}, "
                f"away={away_xga_source or 'n/a'}) → treat as no-xGA"
            )
    elif match_league and match_league not in _XGA_LEAGUES:
        logger.info(
            f"[PySelect] xGA DIPERTAHANKAN di luar whitelist: league='{match_league}' "
            f"sumber tepercaya kedua sisi (home={home_xga_source}, away={away_xga_source}) "
            f"→ h_xga={h_xga:.2f} a_xga={a_xga:.2f}"
        )

    # ── xGA ownership ────────────────────────────────────────────────────────
    # The normalized score matrix is already a function of xGA whenever the
    # opponent-xGA lambda adjustment owns that signal.  The legacy post-matrix
    # 60/40 reblend used the same defensive information again.  It is retained
    # only as a frozen research counterfactual, never as a production mutation.
    _p_btts_yes = p_btts_yes
    _score_matrix_probability = p_btts_yes
    _uefa_btts_effect = 0.0
    if _uefa_phase_active:
        _phase_btts_before = _p_btts_yes
        _p_btts_yes = apply_logit_delta(
            _p_btts_yes,
            float(_uefa_policy.get("btts_logit_delta") or 0.0),
        )
        _uefa_btts_effect = round(_p_btts_yes - _phase_btts_before, 4)
        logger.info(
            "[UefaPhase-BTTS] phase=%s logit_delta=%+.4f %.1f%%→%.1f%%",
            _uefa_policy.get("phase_key"),
            float(_uefa_policy.get("btts_logit_delta") or 0.0),
            _phase_btts_before,
            _p_btts_yes,
        )
    _xga_effect = 0.0
    _cup_effect = 0.0
    _form_effect = 0.0
    _btts_xga_blend_note = ""

    # Legacy GAP-BTTS is quarantined from production selection.  Its historical
    # fit read mutable season aggregates, so it may be logged for diagnosis but
    # must not affect probability, confidence, edge, gates, or Best Bet.  The
    # replacement is a separately frozen PIT shadow arm.
    _gap_btts_pct = float(poisson_data.get("gap_btts_pct") or -1)
    _btts_disagreement = None
    if _gap_btts_pct > 0:
        logger.info(
            "[PySelect] BTTS legacy GAP quarantined: Ensemble=%.1f%% GAP=%.1f%% "
            "(diagnostic-only; no production effect)",
            p_btts_yes, _gap_btts_pct,
        )
    _btts_xga_observation = _btts_xga_shadow_observation(
        poisson_data=poisson_data,
        canonical_probability=p_btts_yes,
        home_xga=h_xga,
        away_xga=a_xga,
        has_drought=has_drought,
    )
    poisson_data["btts_xga_ownership"] = _btts_xga_observation
    if _btts_xga_observation["xga_triggered"]:
        _btts_xga_blend_note = (
            " [xGA-reblend shadow-only: "
            f"Poisson={p_btts_yes:.1f}% xGA-implied={_btts_xga_observation['xga_signal_probability']:.1f}% "
            f"legacy_eff={_btts_xga_observation['legacy_xga_probability_after']:.1f}% "
            f"owner={_btts_xga_observation['xga_probability_owner']}]"
        )
        logger.info(
            "[PySelect] BTTS xGA reblend suppressed: Poisson=%.1f%% xGA-implied=%.1f%% "
            "legacy_eff=%.1f%% owner=%s (diagnostic-only; no production effect)",
            p_btts_yes,
            _btts_xga_observation["xga_signal_probability"],
            _btts_xga_observation["legacy_xga_probability_after"],
            _btts_xga_observation["xga_probability_owner"],
        )

    # [Cup-BTTS] Penalty untuk cup matches — tim lebih defensive, BTTS lower than league average
    _p_btts_before_cup = _p_btts_yes
    _cup_btts_leg2_boosted = False  # True jika Leg 2 boost aktif (kedua tim harus menyerang)
    if cup_context and not _uefa_policy:
        _tie_format = str(cup_context.get("tie_format") or "").upper()
        _is_canonical_unknown = _tie_format == "UNKNOWN"
        _is_leg1 = (
            _tie_format == "TWO_LEG"
            and cup_context.get("leg_number") == 1
        ) if _tie_format else cup_context.get("first_leg") is None
        _is_single_match = cup_context.get("single_match", False)
        _comp_type = cup_context.get("competition_type", "")
        _agg = cup_context.get("aggregate")
        if _is_canonical_unknown:
            # Unknown is evidence absence, not evidence of a first leg. Keep
            # legacy cup handling for payloads without the canonical field.
            logger.info("[Cup-BTTS] Tie format unknown — leg-specific adjustment skipped")
        elif _is_leg1 and _is_single_match:
            # Single-match competition (NT qualifiers, group stage, dll) — tidak ada konsep Leg 1.
            # Tidak ada leg ke-2 yang perlu dijaga, penalty tidak berlaku.
            logger.info(f"[Cup-BTTS] Single-match competition — Leg 1 penalty skipped")
        elif _is_leg1:
            # Leg 1: kedua tim jaga clean sheet → BTTS probability diturunkan
            # UCL/UEL/UECL: mild penalty only (actual BTTS 55-57%, not defensive).
            # Old ×0.80 killed BTTS accuracy (42.6% UCL). Now ×0.94 for UEFA club.
            _cup_btts_factor = 0.94 if _comp_type == "uefa" else 0.88
            _p_btts_yes_before = _p_btts_yes
            _p_btts_yes = round(_p_btts_yes * _cup_btts_factor, 1)
            logger.info(
                f"[Cup-BTTS] Leg 1 penalty ×{_cup_btts_factor} ({_comp_type}): "
                f"{_p_btts_yes_before:.1f}% → {_p_btts_yes:.1f}%"
            )
        elif _agg:
            # Leg 2: per-competition boost from 1,106 matches.
            # UCL leg 2 BTTS=67.3% (vs 56.1% leg 1 = +20%). UEL +6%. UECL DROPS.
            _BTTS_LEG2_BOOST = {
                "Champions League":  {"trailing": 1.15, "level": 1.20},
                "Europa League":     {"trailing": 1.08, "level": 1.10},
                "Conference League": {"trailing": 1.00, "level": 1.00},  # BTTS drops in leg 2
            }
            _boosts = _BTTS_LEG2_BOOST.get(match_league, {"trailing": 1.08, "level": 1.05})
            leader = _agg.get("leader")
            if leader in ("home", "away"):
                _factor = _boosts["trailing"]
                if _factor > 1.0:
                    _p_btts_yes = round(min(_p_btts_yes * _factor, 85.0), 1)
                    _cup_btts_leg2_boosted = True
                logger.info(f"[Cup-BTTS] Leg 2 {leader} leads — BTTS ×{_factor} → {_p_btts_yes:.1f}% ({match_league})")
            elif leader == "level":
                # Level aggregate: both teams must attack (UCL: 4.0 goals, 77.8% BTTS)
                _factor = _boosts["level"]
                if _factor > 1.0:
                    _p_btts_yes = round(min(_p_btts_yes * _factor, 85.0), 1)
                    _cup_btts_leg2_boosted = True
                logger.info(f"[Cup-BTTS] Leg 2 level agg — BTTS ×{_factor} → {_p_btts_yes:.1f}% ({match_league})")

    # The xGA ownership change intentionally does not absorb, reorder, or
    # otherwise reinterpret independent cup policy.  Freeze only its actual
    # net effect for forward decomposition.
    _cup_effect = round(_p_btts_yes - _p_btts_before_cup, 4)

    # Per-league BTTS Yes historical rate — dari data pasar bookmaker
    # Dipakai sebagai implied baseline untuk gap calculation (ganti flat 50%)
    # Update: tambah liga baru dari backtest_full (actual BTTS rate empiris)
    _LEAGUE_BTTS_BASELINE: dict[str, float] = {
        "Premier League":    59.0,   # actual BTTS Yes = 59% (backtest 871 matches)
        "Bundesliga":        61.0,   # backtest: 61% actual
        "La Liga":           63.0,   # backtest: 63% actual
        "Serie A":           48.0,
        "Ligue 1":           46.0,   # backtest: 46% actual
        "Eredivisie":        68.0,   # backtest: 68% actual
        "Süper Lig":         56.0,   # backtest: 56% actual
        "Primeira Liga":     56.0,   # backtest: 56% actual
        "Championship":      50.0,
        "League One":        49.0,
        "League Two":        48.0,
        # J1 League — sebelumnya TIDAK terdaftar sehingga memakai default 50.0
        # tanpa satu pun bukti tentang liga ini. Angka 55.0 = musim BERJALAN
        # 2026 (n=202, parsial). Provenance-nya SENGAJA ditulis lengkap karena
        # ia lebih lemah dari entri lain di tabel ini (PL 871 laga, UEFA 1.106):
        #   2024  n=380 (20 tim, musim penuh) → 53.2%
        #   2025  n=454 (22 tim!)             → 45.8%  ← TERCEMAR, jangan dipakai
        #   2026  n=202 (20 tim, parsial)     → 55.0%
        # Bucket 2025 memuat ~21 laga kandang per tim untuk 22 tim, padahal J1
        # 20 tim × 19 kandang → ada ~74 laga bukan-liga berlabel 'J1 League'.
        # Gabungan yang bersih (2024+2026, n=582) = 53.8%. Jadi 55.0 adalah
        # batas ATAS dari rentang yang masuk akal, bukan titik tengahnya.
        # Tak mengubah `_xga_thr` (50/53.8/55 sama-sama < 58 → tetap 1.2);
        # yang bergeser adalah gate No-skeptic dan implied fallback BTTS.
        "J1 League":         55.0,
        # UEFA clubs: actual BTTS from 1,106 matches — higher than domestic
        "Champions League":  57.0,
        "Europa League":     55.0,
        "Conference League": 53.0,
        # NT/International: underdog teams score consolation goals frequently;
        # Group Stage = high motivation both sides; DC-NT underestimates λ_away.
        # WC 2026 actual: 25/44 BTTS Yes = 56.8% avg 3.05 goals/match.
        "FIFA World Cup":         57.0,
        "EURO":                   54.0,
        "Copa America":           50.0,
        "UEFA Nations League":    53.0,
        "CONCACAF Nations League":52.0,
        "Africa Cup of Nations":  50.0,
        "AFC Asian Cup":          50.0,
        "FIFA Friendlies":        54.0,
        "UEFA WC Qualifiers":     52.0,
        "CONMEBOL WC Qualifiers": 52.0,
        "CONCACAF WC Qualifiers": 51.0,
        "AFC WC Qualifiers":      51.0,
        "CAF WC Qualifiers":      50.0,
    }
    _btts_league_baseline_raw = (
        _LEAGUE_BTTS_BASELINE.get(match_league or "", 50.0)
        if match_league else 50.0
    )
    # Team-level venue BTTS rate: geometric mean of home team's home rate × away team's away rate.
    # More refined than league baseline — captures team-specific BTTS tendencies.
    # Fallback to league baseline if either team has < 5 venue matches.
    if home_btts_rate is not None and away_btts_rate is not None:
        import math as _m
        _btts_league_baseline = round(_m.sqrt(home_btts_rate * away_btts_rate) * 100, 1)
        logger.debug(
            f"[BTTS] Team-level baseline: sqrt({home_btts_rate:.2f}×{away_btts_rate:.2f})×100 "
            f"= {_btts_league_baseline:.1f}% (league={_btts_league_baseline_raw:.0f}%)"
        )
    else:
        _btts_league_baseline = _btts_league_baseline_raw

    # Threshold dinaikkan 42% → 50%:
    # Data: BTTS Yes di range 42-50% akurasi hanya ~46% (di bawah baseline).
    # Hanya pick BTTS Yes jika model confidence >= 50%.
    _btts_yes_threshold = (
        float(_uefa_policy.get("btts_threshold", _BTTS_BASE_YES_THR))
        if _uefa_policy else _BTTS_BASE_YES_THR
    )
    _btts_bypass_thr   = 65.0   # p_btts_yes ≥ ini → unconditional Yes
    # Observabilitas gate (lihat _BTTS_GATE_REASONS). `_btts_thr_raiser` mencatat
    # SIAPA yang menaikkan ambang; semantik last-wins, mengikuti ambangnya sendiri.
    _btts_gate_reason = None
    _btts_thr_raiser = None
    # Lopsided gate: salah satu tim sangat dominan (win prob ≥65%) →
    # underdog lebih mungkin clean sheet; naikkan KEDUA threshold dan bypass.
    _fav_win_prob = max(ph, pa)
    # Lopsided gate: naikkan threshold hanya untuk match BENAR-BENAR dominan.
    # Threshold dinaikkan 72% → 76%: backtest menunjukkan match di 72-75% masih sering
    # berakhir BTTS (consolation goal, underdog cetak 1) → gate terlalu agresif.
    # Guard λ_sum: jika total gol ekspektasi ≥ 3.0, kedua tim cenderung cetak meski lopsided
    # → skip lopsided gate (high-scoring match = underdog sering dapat gol konsesi).
    _lopsided_gate_ok = _fav_win_prob >= 76.0 and lam_sum < 3.0
    if _lopsided_gate_ok and not _cup_btts_leg2_boosted:
        _btts_yes_threshold = max(_btts_yes_threshold, 60.0)
        _btts_bypass_thr    = 70.0
        _btts_thr_raiser = "lopsided"
        logger.info(
            f"[PySelect] BTTS lopsided gate: max(ph,pa)={_fav_win_prob:.1f}%≥76% λ_sum={lam_sum:.2f}<3.0 "
            f"→ threshold {_btts_yes_threshold:.0f}%, bypass {_btts_bypass_thr:.0f}%"
        )
    elif _fav_win_prob >= 76.0 and lam_sum >= 3.0 and not _cup_btts_leg2_boosted:
        logger.info(
            f"[PySelect] BTTS lopsided gate SKIPPED: fav={_fav_win_prob:.1f}%≥76% "
            f"tapi λ_sum={lam_sum:.2f}≥3.0 (high-scoring) → kedua tim cenderung cetak"
        )
    elif _fav_win_prob >= 76.0 and _cup_btts_leg2_boosted:
        logger.info(
            f"[PySelect] BTTS lopsided gate SKIPPED: Leg 2 boost aktif "
            f"(ph/pa={_fav_win_prob:.1f}% tapi kedua tim harus menyerang di Leg 2)"
        )
    if (
        cup_context
        and not _uefa_policy
        and cup_context.get("first_leg") is None
        and not cup_context.get("single_match", False)
        and str(cup_context.get("tie_format") or "").upper() != "UNKNOWN"
        and (
            not cup_context.get("tie_format")
            or (
                str(cup_context.get("tie_format")).upper() == "TWO_LEG"
                and cup_context.get("leg_number") == 1
            )
        )
    ):
        # UEFA club: BTTS actual 55-57%, don't over-penalize with high threshold
        _is_uefa_club_btts = match_league in {
            "Champions League", "Europa League", "Conference League",
        }
        _cup_leg1_threshold = 53.0 if _is_uefa_club_btts else 60.0
        _old_btts_yes_threshold = _btts_yes_threshold
        _btts_yes_threshold = max(_btts_yes_threshold, _cup_leg1_threshold)
        if _btts_yes_threshold > _old_btts_yes_threshold:
            _btts_thr_raiser = "cup_leg1"
        logger.info(
            f"[Cup-BTTS] Leg 1 threshold: {_old_btts_yes_threshold:.0f}% "
            f"→ {_btts_yes_threshold:.0f}% (cup={_cup_leg1_threshold:.0f}%, "
            f"effective BTTS={_p_btts_yes:.1f}%)"
        )

    # _has_xga: True jika league punya xG data (PL, Bundesliga, dll).
    # Championship/lower leagues: h_xga/a_xga ≈ 0 → jangan pakai xGA sebagai gate.
    _has_xga = h_xga >= 0.5 and a_xga >= 0.5

    if has_drought:
        # Scoring drought: butuh xGA sangat tinggi (kedua tim) untuk override ke Yes
        pick_btts = "Yes" if (_p_btts_yes >= 60.0 and _has_xga and h_xga > 1.2 and a_xga > 1.2) else "No"
        _btts_gate_reason = "drought_override" if pick_btts == "Yes" else "drought"
    elif _p_btts_yes >= _btts_bypass_thr:
        pick_btts = "Yes"
        _btts_gate_reason = "bypass"
    elif _p_btts_yes >= _btts_yes_threshold:  # >= 50%
        # Liga dengan xGA data: gate xGA berbasis league BTTS baseline.
        # Liga high-BTTS (baseline ≥ 58%: Eredivisie, La Liga, Bundesliga):
        #   threshold xGA lebih rendah (1.0) karena kedua tim cenderung attack.
        # Liga low-mid BTTS (baseline < 58%: PL, Serie A, dll):
        #   threshold 1.2 — butuh konfirmasi xGA lebih kuat.
        # Liga tanpa xGA: fallback Poisson, turunkan dari 58% → 53%
        #   (backtest: Championship/lower-tier tanpa xGA = 1% Yes picks vs 50% actual).
        # Exception: Leg 2 boost aktif = sinyal implisit "kedua tim harus mencetak".
        if _has_xga:
            # Tier-based xGA threshold:
            #   - High-baseline (≥58%: Eredivisie/LaLiga/Bundesliga): 1.0 (kedua tim attacking)
            #   - Low-baseline TOP-tier (PL/SerieA/Ligue1): 1.2 (butuh konfirmasi xGA kuat)
            #   - Low-baseline LOWER-tier (Championship/League One/Two/2.Bundes/SerieB/Ligue2):
            #     1.0 — xGA scale di lower-div lebih rendah (finishing quality lower).
            #     Threshold 1.2 fixed = systematic FN: backtest 31 lower-div match,
            #     15 FN dengan home_xga 0.83-1.13 (di bawah 1.2) padahal actual Yes 68%.
            _LOWER_TIER_BTTS = {
                "Championship", "League One", "League Two",
                "2. Bundesliga", "Serie B", "Ligue 2", "La Liga 2",
            }
            if _btts_league_baseline >= 58.0:
                _xga_thr = 1.0
            elif match_league in _LOWER_TIER_BTTS:
                _xga_thr = 1.0
            else:
                _xga_thr = 1.2
            _both_attack_ok = h_xga > _xga_thr and a_xga > _xga_thr
            if not _both_attack_ok:
                _btts_gate_reason = "xga_low"
            if _both_attack_ok != (h_xga > 1.2 and a_xga > 1.2):
                logger.info(
                    f"[BTTS-xGA] League baseline={_btts_league_baseline:.0f}% → "
                    f"xGA threshold={_xga_thr:.1f} (h={h_xga:.2f} a={a_xga:.2f})"
                )
            # Guard λ_away: meski xGA gate lulus, jika λ_away sangat rendah (< 0.85),
            # away team tidak diharapkan mencetak → block BTTS Yes.
            # High h_xga bisa berasal dari home team yang sering dibobol tim kuat,
            # bukan cerminan kemampuan tim away ini secara spesifik.
            # (Pattern: Real Sociedad vs Levante — h_xga=2.06 karena Sociedad defensif
            #  lemah secara season avg, tapi Levante away λ rendah → actual 2-0 clean sheet)
            if _both_attack_ok and lam_away < 0.90:
                _both_attack_ok = False
                _btts_gate_reason = "lam_away"
                logger.info(
                    f"[BTTS-LamGuard] λ_away={lam_away:.2f}<0.90 → "
                    f"away team terlalu lemah menyerang → both_attack_ok=False"
                )
        else:
            # Liga tanpa xGA (Championship, League One, 2. Bundesliga, Ligue 2, dll):
            # Gunakan form-based BTTS baseline (geometric mean team venue BTTS rates)
            # sebagai secondary signal. _btts_league_baseline sudah berisi geometric
            # mean jika home_btts_rate + away_btts_rate tersedia (dihitung di atas).
            # Blend: 40% Poisson + 60% form → form lebih dominan karena tanpa xGA,
            # Poisson hanya bergantung lambda season yang bisa overestimate BTTS.
            # (Pattern: Kaiserslautern vs Düsseldorf — Poi=64% tapi actual No. Form=49.2%
            #  lebih akurat karena Düsseldorf avg scored 0.96/match sangat rendah.)
            if home_btts_rate is not None and away_btts_rate is not None:
                # Blend 60/40 (Poisson-dominant) — form rate per team di lower-div berbasis
                # sample kecil & sering bias rendah karena early-season noise (banyak 0-0/1-0
                # di n<10). Bobot Poisson lebih besar = adaptif terhadap λ season-level yang
                # lebih stabil. Threshold 52% (sebelumnya 56%) — backtest 31 match lower-div:
                # 15 FN dengan ensemble avg 51.2%, banyak di range 50-58% diblok oleh threshold
                # lama. Actual Yes rate Championship/League One = 83-88% di sample.
                # FIX (2026-08-08): hasil blend MENIMPA `_p_btts_yes`.
                # Dulu disimpan di `_p_btts_blended` yang hanya dibaca gate di bawah
                # dan ditulis sebagai `eff=` — sementara `model_pct`/`edge`/`conf`
                # tetap memakai nilai un-blended. Terukur 161 dari 162 baris korpus:
                # nilai `eff=` tak pernah jadi `model=`. Kasus terparah (id=245379):
                # gate memutus dari eff=44,1% → pick No, tapi melaporkan P(Yes)=58%
                # → sistem memasang No sambil menyatakan P(No)=42%.
                # Dua saudara kandungnya (GAP-fallback & xGA-blend, di atas) memang
                # menimpa `_p_btts_yes` — jadi ini kelalaian, bukan pilihan desain.
                # KEPUTUSAN GATE TIDAK BERGESER: baris `_both_attack_ok` membaca
                # angka yang sama persis seperti sebelumnya.
                _poi_before_form = _p_btts_yes   # pra-blend — HANYA untuk note & log
                _p_btts_before_form = _p_btts_yes
                _p_btts_yes = round(0.60 * _p_btts_yes + 0.40 * _btts_league_baseline, 1)
                _form_effect = round(_p_btts_yes - _p_btts_before_form, 4)
                _btts_xga_blend_note += (
                    f" [no-xGA form-blend: Poi={_poi_before_form:.1f}% "
                    f"formBTTS={_btts_league_baseline:.1f}% → eff={_p_btts_yes:.1f}%]"
                )
                logger.info(
                    f"[BTTS-NoXGA] No xGA data — form-blend (60/40): Poi={_poi_before_form:.1f}% "
                    f"form={_btts_league_baseline:.1f}% → eff={_p_btts_yes:.1f}%"
                )
                _both_attack_ok = _p_btts_yes >= 52.0 or _cup_btts_leg2_boosted
                if not _both_attack_ok:
                    _btts_gate_reason = "form_blend"
            else:
                # Tidak ada xGA dan tidak ada form history → fallback Poisson.
                # NT (WC/EURO/dll): threshold 50% karena underdog sering score
                # consolation; DC-NT underestimate λ_away secara sistematis.
                # Non-NT: 52% (Poisson tanpa xGA lebih noisy).
                from backend.core.config import _NT_COMPETITIONS as _NT_COMP_BTTS
                _is_nt_match = match_league in _NT_COMP_BTTS
                _no_xga_thr = 50.0 if _is_nt_match else 52.0
                _both_attack_ok = _p_btts_yes >= _no_xga_thr or _cup_btts_leg2_boosted
                if not _both_attack_ok:
                    _btts_gate_reason = "poisson_noxga"
                if _is_nt_match and _both_attack_ok != (_p_btts_yes >= 52.0):
                    logger.info(
                        f"[BTTS-NT] NT no-xGA threshold relaxed: 52%→50% "
                        f"(p_yes={_p_btts_yes:.1f}% → both_attack_ok={_both_attack_ok})"
                    )
        pick_btts = "Yes" if _both_attack_ok else "No"
        if _both_attack_ok:
            _btts_gate_reason = "pass"
    else:
        # Gray zone No rescue: p_btts_yes < threshold tapi kedua tim xGA tinggi
        # (kedua defense bocor) → Poisson underestimate BTTS karena model terlalu
        # bergantung pada λ ratio. Flip ke Yes di confidence rendah.
        # Syarat: p_btts_yes >= 40% (bukan match ultra-defensive), _has_xga,
        # KEDUA xGA > 1.3 (home AND away concede banyak), tidak drought.
        if (
            _p_btts_yes >= 40.0
            and _has_xga
            and h_xga > 1.3
            and a_xga > 1.3
            and not has_drought
            and not _is_uefa_club  # UEFA: gate ini tidak tervalidasi di knockout format
        ):
            pick_btts = "Yes"
            _btts_gate_reason = "gray_rescue"
            logger.info(
                f"[PySelect] BTTS gray-zone rescue: p_yes={_p_btts_yes:.1f}% "
                f"h_xga={h_xga:.2f}>1.3 a_xga={a_xga:.2f}>1.3 → flip No→Yes (leaky defenses)"
            )
        else:
            pick_btts = "No"
            # Bedakan "genuine di bawah ambang" dari "ambang DINAIKKAN gate lain".
            # Keduanya mendarat di cabang ini; tanpa pemisahan itu, penolakan oleh
            # lopsided/cup_leg1 tak bisa dibedakan dari No yang memang wajar.
            _btts_gate_reason = (
                _btts_thr_raiser
                if (_btts_thr_raiser and _p_btts_yes >= _BTTS_BASE_YES_THR)
                else "below_thr"
            )
    # Keputusan cascade di atas dipertahankan semata-mata untuk MENILAI kualitas
    # kandidat dan memberi alasan abstain. Ia tidak boleh memutus arah taruhan.
    # Contoh bug lama: P(Yes)=51.5% + xGA rendah berakhir sebagai pick No dengan
    # P(No)=48.5%. Arah sekarang satu-satunya fungsi dari probabilitas final.
    _cascade_gate_reason = _btts_gate_reason
    _btts_gate_reasons: list[str] = []
    if _cascade_gate_reason in _BTTS_NO_BET_REASONS:
        _btts_gate_reasons.append(_cascade_gate_reason)
    pick_btts = "Yes" if _p_btts_yes >= _BTTS_BASE_YES_THR else "No"

    # BTTS No skeptic gate: jika P(Yes) > league baseline tapi arah model adalah No
    # → confidence capped. Ini bukan pembalik arah.
    if pick_btts == "No" and _p_btts_yes > _btts_league_baseline:
        logger.info(
            f"[PySelect] BTTS No skeptic: p_yes={_p_btts_yes:.1f}% > baseline={_btts_league_baseline:.0f}% → conf capped"
        )

    # ── Contra-market gate (NT-ONLY) ──────────────────────────────────────────
    # Jika arah model No tapi market net lean Yes dan model ≥5pp lebih
    # conservative, ini adalah konflik data. Jangan membalik arah ke Yes (pasar
    # bukan bukti probabilitas model); tandai sebagai No Bet agar keputusan dapat
    # dievaluasi forward tanpa taruhan lawan yang artifisial.
    # Rationale: DC-NT systematically underestimate λ_away underdog; market
    # (liquid WC/major NT) lebih cepat update dari model. Gap ≥5pp = signal nyata,
    # bukan noise round-trip devig. Tidak berlaku saat market juga lean No.
    # FIX audit #3 (2026-07-03): scope NT-only. Dulu gate ini fire di SEMUA liga
    # padahal rationale & evidence murni DC-NT — di liga domestik ini anchoring
    # pick ke pasar tepat saat model divergen (validate_market_divergence.py:
    # di liga, divergensi besar → model MENANG → jangan flip ikut pasar).
    from backend.core.config import _NT_COMPETITIONS as _NT_COMP_CM
    _cm_btts_real = (market_odds or {}).get("btts") or {}
    _cm_implied_yes = (
        float(_cm_btts_real["implied_yes"]) * 100
        if _cm_btts_real.get("implied_yes") is not None else None
    )
    if (
        pick_btts == "No"
        and match_league in _NT_COMP_CM                # NT-only (audit #3)
        and _cm_implied_yes is not None
        and _cm_implied_yes > 50.0                     # market net lean Yes
        and _p_btts_yes < _cm_implied_yes - 5.0        # model ≥5pp lebih conservative
    ):
        _btts_gate_reasons.append("contra_market")
        _btts_xga_blend_note += (
            f" [ContraMarket-no-bet: mkt_yes={_cm_implied_yes:.1f}%>50% "
            f"model_yes={_p_btts_yes:.1f}% gap={_cm_implied_yes - _p_btts_yes:.1f}pp → No Bet]"
        )
        logger.info(
            f"[BTTS-ContraMarket] No Bet: mkt_implied_yes={_cm_implied_yes:.1f}%>50% "
            f"model_yes={_p_btts_yes:.1f}% (gap={_cm_implied_yes - _p_btts_yes:.1f}pp≥5pp) "
            f"→ direction model dipertahankan, konflik di-abstain"
        )

    model_pct_btts = _p_btts_yes if pick_btts == "Yes" else (100.0 - _p_btts_yes)
    # Implied BTTS per-pick: odds RIIL (Shin de-vig) bila ada, else baseline liga/tim.
    # FIX (2 bug): (1) dulu implied=baseline → abaikan odds riil (inkonsisten
    # detect_value_bets); (2) utk pick No, baseline=P(Yes) dipakai langsung →
    # edge No salah (bandingin P(No) model vs P(Yes) baseline, meleset bila
    # baseline≠50) → fallback No kini komplemen 100−baseline.
    _btts_real = (market_odds or {}).get("btts") or {}
    # Audit kelas-2: BTTS = KEEP-FLAGGED. Baseline sqrt-team terbukti genuinely
    # informatif (kalibrasi monoton vs outcome riil; ortogonal terhadap model,
    # corr −0.03) → edge-vs-baseline TIDAK di-nol-kan (beda dari EU/O-U). Flag ini
    # hanya mem-guard konsumen yang rationale-nya menuntut PASAR riil (BB
    # edge-fallback, BB-MinConv) — mekanisme conviction by-design (|edge|<5→0.57,
    # No-skeptic, No-eligibility, EdgeCap-sbg-divergence-cap) tetap pakai baseline.
    _btts_has_real_odds = _btts_real.get("implied_yes") is not None

    def _btts_implied(pk: str) -> float:
        _k = "implied_yes" if pk == "Yes" else "implied_no"
        if _btts_real.get(_k) is not None:
            return round(float(_btts_real[_k]) * 100, 1)
        return _btts_league_baseline if pk == "Yes" else round(100.0 - _btts_league_baseline, 1)

    implied_btts = _btts_implied(pick_btts)
    # Zona ragu (±7pp dari lempar koin): turunkan confidence mencerminkan
    # ketidakpastian. SIMETRIS di sekitar 50 — band lama `50 ≤ _p_btts_yes ≤ 57`
    # menguji sisi YES, bukan sisi yang DIPILIH, sehingga pick No dengan
    # p_yes ∈ [43,50) lolos meski sama-sama borderline (lihat _BTTS_BORDERLINE_PP).
    _edge_btts_raw = round(model_pct_btts - implied_btts, 1)
    conf_btts = (
        0.57 if abs(_p_btts_yes - 50.0) <= _BTTS_BORDERLINE_PP
        else _calibrate_confidence(model_pct_btts, edge=_edge_btts_raw, market="btts")
    )
    edge_btts = _edge_btts_raw
    # Jika edge BTTS < 5% vs league baseline → tidak ada conviction, paksa confidence ke minimum
    if abs(edge_btts) < 5.0:
        conf_btts = 0.57
    # No skeptic gate: p_yes > baseline tapi pick No → confidence max 0.57
    if pick_btts == "No" and _p_btts_yes > _btts_league_baseline:
        conf_btts = min(conf_btts, 0.57)
    # ── SC Set-Piece Threat → BTTS conf boost ──
    # Tim dengan set-piece threat tinggi vs opponent dengan aerial defense lemah
    # → tambahan signal BTTS Yes (lebih kemungkinan kedua tim cetak gol).
    from backend.core.math.sc_features import spt_btts_boost
    if pick_btts == "Yes":
        h_spt = (home_sc_features or {}).get("spt")
        a_spt = (away_sc_features or {}).get("spt")
        # Both teams' SPT vs opposite team's aerial defense
        h_boost = spt_btts_boost(h_spt, away_aerial_def)
        a_boost = spt_btts_boost(a_spt, home_aerial_def)
        _spt_total = h_boost + a_boost
        if _spt_total > 0:
            _old_btts = conf_btts
            # Cap 0.70 membatasi SEBERAPA JAUH boost boleh mendorong, BUKAN nilai
            # akhirnya. Dulu `min(conf + boost, 0.70)` dikenakan ke HASIL
            # penjumlahan → begitu conf sudah di atas 0.70, cabang ini justru
            # MEMOTONG: terukur 2026-08-02 (match 23565) `0.760 + 0.024 → 0.700`,
            # net **−0.06**. Artinya fitur set-piece MENGHUKUM justru match yang
            # ancaman bola matinya kuat — kebalikan maksudnya, dan match identik
            # tanpa data SPT malah keluar lebih percaya diri (0.760).
            # Catatan: 0.70 di sini BUKAN plafon umum BTTS — cap BTTS lain di file
            # ini 0.57/0.60/0.62/`_nt_cap`, dan 0.70 hanya muncul di baris ini.
            conf_btts = max(conf_btts, min(conf_btts + _spt_total, 0.70))
            _spt_applied = round(conf_btts - _old_btts, 4)
            logger.info(
                f"[SC-SPT] BTTS Yes boost: H_spt={h_spt} A_spt={a_spt} "
                f"→ conf {_old_btts:.3f}→{conf_btts:.3f} "
                # Laporkan boost yang DIMAKSUD dan yang BENAR-BENAR mendarat —
                # versi lama hanya mencetak `+{_spt_total}` sehingga log berbunyi
                # "+0.024" sambil menampilkan angka yang turun.
                f"(boost={_spt_total:+.3f} diterapkan={_spt_applied:+.3f}"
                + ("; di-cap 0.70" if _spt_applied + 1e-9 < _spt_total else "")
                + ")"
            )

    # #2: BTTS submodel-disagreement flag + haircut (Ensemble vs GAP-BTTS)
    _btts_disagree_note = ""
    _btts_dis_lvl, _btts_dis_cut = _totals_disagree_level(_btts_disagreement)
    if _btts_dis_lvl > 0:
        _old_cb = conf_btts
        conf_btts = round(max(0.52, conf_btts - _btts_dis_cut), 4)
        _lbl = "severe" if _btts_dis_lvl == 2 else "notable"
        _btts_disagree_note = f" [Totals-Disagree {_lbl} Δ={_btts_disagreement:.1f}pp conf-{_btts_dis_cut:.2f}]"
        logger.info(
            f"[Totals-Disagree] BTTS Ensemble={p_btts_yes:.1f}% vs GAP={_gap_btts_pct:.1f}% "
            f"Δ={_btts_disagreement:.1f}pp ({_lbl}) → conf {_old_cb:.3f}→{conf_btts:.3f}"
        )

    # Gate = abstain. Confidence 0.52 is a sentinel for a structurally
    # ineligible market, not an estimate of the selected direction's accuracy.
    _btts_is_gated = bool(_btts_gate_reasons)
    _btts_primary_gate_reason = _btts_gate_reasons[0] if _btts_gate_reasons else None
    if _btts_is_gated:
        conf_btts = 0.52

    _btts_odds_key = "home_odds" if pick_btts == "Yes" else "away_odds"
    _btts_implied_key = "implied_yes" if pick_btts == "Yes" else "implied_no"
    _btts_entry_odds = _btts_real.get(_btts_odds_key)
    _btts_executable = (
        valid_executable_odds(_btts_entry_odds)
        and _btts_real.get(_btts_implied_key) is not None
    )

    result_btts = {
        "prediction": pick_btts, "confidence": conf_btts,
        # model_pct/edge eksplisit, paritas dgn result_ou. Observabilitas saja untuk
        # sekarang: `_build_prediction_rows` menyalin field per-nama sehingga keduanya
        # TIDAK ikut ke tabel Prediction, dan `detect_value_bets` (yang membaca baris ORM)
        # tetap regex-parse `reasoning`. Berguna kalau nanti angka ini dipersist.
        "model_pct": round(model_pct_btts, 1),
        "edge": edge_btts,
        "implied_source": "market_summary" if _btts_real.get(_btts_implied_key) is not None else "league_prior",
        "entry_odds": float(_btts_entry_odds) if _btts_executable else None,
        "quote_source": "exact_btts" if _btts_executable else "missing",
        "execution_status": "EXECUTABLE" if _btts_executable else "ANALYSIS_ONLY",
        "gated": _btts_is_gated,
        "gate_reason": _btts_primary_gate_reason,
        "gate_reasons": list(_btts_gate_reasons),
        "reasoning": (
            f"Ensemble BTTS={p_btts_yes:.1f}%{_btts_xga_blend_note}; home xGA={h_xga:.2f} away xGA={a_xga:.2f}; "
            f"pick={pick_btts} model={model_pct_btts:.1f}% vs implied={implied_btts:.1f}%"
            f"[{'mkt' if _btts_real.get('implied_yes' if pick_btts == 'Yes' else 'implied_no') is not None else 'league'}]"
            f" → edge={edge_btts:+.1f}%{_btts_disagree_note}"
            # Tag gate di EKOR (idiom repo, sama dgn `[t1:…]`). Parser lama tak
            # bergeser: tak memuat token `model=`/`implied=`, jadi
            # `odds_service._parse_model_prob` (ambil `model=` TERAKHIR) dan
            # `_edge_from_reasoning` di panel AI tetap membaca nilai yang sama.
            + (f" [btts-gate:{_btts_gate_reason}"
               f" p={_p_btts_yes:.1f} thr={_btts_yes_threshold:.1f}]"
               if _btts_gate_reason else "")
        ),
    }
    # ``p_btts`` is the ensemble-level input and may intentionally differ from
    # the final production event probability after the explicitly documented
    # xGA/cup/form BTTS policies above.  Freeze both sides of the *published*
    # binary distribution so forward evaluation never pairs a final pick with a
    # pre-policy probability.  This is observability/provenance only; it does
    # not alter a prediction, gate, quote, or economic decision.
    poisson_data["p_btts_production"] = {
        "yes": round(_p_btts_yes, 1),
        "no": round(100.0 - _p_btts_yes, 1),
        "score_matrix_probability": round(_score_matrix_probability, 1),
        "xga_effect": _xga_effect,
        "cup_effect": _cup_effect,
        "uefa_phase_effect": _uefa_btts_effect,
        "form_effect": _form_effect,
        "final_production_probability": round(_p_btts_yes, 1),
        "source": "market_selector_btts_v1",
        # This binds the frozen market probability to the exact score-matrix
        # policy that seeded it.  It is additive: historical snapshots retain
        # their original payload and evaluator fallback behavior.
        "probability_policy_version": poisson_data.get(
            "btts_probability_policy_version", "btts_legacy_unknown"
        ),
        "xga_ownership_policy_version": _btts_xga_observation["policy_version"],
        "xga_probability_owner": _btts_xga_observation["xga_probability_owner"],
        "xga_policy_effect": _btts_xga_observation["xga_policy_effect"],
        "xga_ownership": _btts_xga_observation,
    }

    # ── Over/Under — 100% Python, tidak bergantung LLM ──
    # Primer: λ_sum threshold, di-blend dengan GAP P(Over 2.5) jika tersedia.
    # GAP (Wheatcroft 2020) berbasis shots+corners — lebih stabil dari λ untuk O/U direction.
    # Blend 50/50: P_blend = 0.5 * P_poisson_o25 + 0.5 * P_gap_o25
    # [1] Cup: naikkan threshold O/U ke 2.8 — knockout match cenderung low-scoring
    # PL threshold dinaikkan 2.65 → 2.80: backtest menunjukkan Over picks PL hanya 49%
    # akibat defensive quality mutual cancellation (strong attack vs strong defense = low scoring).
    # Non-cup non-PL threshold: 2.65
    _PL_HIGH_THRESHOLD_LEAGUES = {"Premier League"}
    _policy_o25_probability = float(ou_table.get("2.5", 50.0))
    _uefa_o25_effect = 0.0
    if _uefa_phase_active and ou_probability_policy == "legacy_diagnostic":
        _phase_o25_before = _policy_o25_probability
        _policy_o25_probability = apply_logit_delta(
            _policy_o25_probability,
            float(_uefa_policy.get("over_2_5_logit_delta") or 0.0),
        )
        _uefa_o25_effect = round(
            _policy_o25_probability - _phase_o25_before, 4,
        )
        logger.info(
            "[UefaPhase-OU] phase=%s logit_delta=%+.4f %.1f%%→%.1f%%",
            _uefa_policy.get("phase_key"),
            float(_uefa_policy.get("over_2_5_logit_delta") or 0.0),
            _phase_o25_before,
            _policy_o25_probability,
        )
    if _uefa_policy:
        _ou_threshold = None
        ou_dir = "Over" if _policy_o25_probability >= 50.0 else "Under"
    elif cup_context:
        _ou_threshold = 2.80
    elif match_league in _PL_HIGH_THRESHOLD_LEAGUES:
        _ou_threshold = 2.80
        logger.info(f"[OU] PL threshold 2.80: λ_sum={lam_sum:.2f} (backtest: PL Over 49% accuracy)")
    else:
        _ou_threshold = 2.65
    if not _uefa_policy:
        ou_dir = "Over" if lam_sum >= _ou_threshold else "Under"

    _ou_rule_trace = [{"rule": "lambda_direction", "direction": ou_dir, "lambda_sum": lam_sum}]

    # GAP blend: jika gap_ou_pct tersedia, blend dengan Poisson P(Over 2.5) untuk arah O/U
    # Weight dikontrol oleh GAP_WEIGHT_OU di config.py (default 0.70), tapi disesuaikan
    # berdasarkan kualitas shots data:
    #   - avg_shots real (Sofascore/WhoScored):     0.70 (full weight — GAP fit EPL real shots)
    #   - xGA dari Understat (liga cover):           0.50 (medium — tidak ada shot count)
    #   - shots estimasi dari goals proxy:           0.30 (minimal — proxy kasar)
    from backend.core.config import GAP_WEIGHT_OU as _GAP_WEIGHT_OU
    _LEAGUES_WITH_UNDERSTAT_XGA = {
        "Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1",
        "Eredivisie", "Russian Premier League", "Primeira Liga", "Süper Lig",
        # Championship/L1/L2 tidak tercover Understat → goals proxy tier (weight 0.30)
        # Fix: "Super Lig" → "Süper Lig" (typo)
    }
    _both_real_shots = bool(home_avg_shots) and bool(away_avg_shots)
    _has_understat_xga = bool(match_league and match_league in _LEAGUES_WITH_UNDERSTAT_XGA)
    # PL GAP disable: backtest 122 PL matches shows GAP avg identical for Over 3.5
    # (43.1%) and Under 3.5 (43.1%) matches → zero discriminative power.
    # GAP drags λ_sum-based Over → Under without adding signal → pure noise for PL.
    _GAP_DISABLED_LEAGUES = {"Premier League"}
    if match_league in _GAP_DISABLED_LEAGUES:
        _eff_gap_weight = 0.0
        logger.info(f"[GAP] Disabled for {match_league} (zero discriminative power for O/U)")
    elif _both_real_shots:
        _eff_gap_weight = _GAP_WEIGHT_OU                    # full: real shots data
    elif _has_understat_xga:
        _eff_gap_weight = min(_GAP_WEIGHT_OU, 0.50)         # medium: xG only, no shot count
    else:
        _eff_gap_weight = min(_GAP_WEIGHT_OU, 0.30)         # minimal: shots from goals proxy

    _gap_ou_pct = -1.0 if "gap" in _ou_rules else float(poisson_data.get("gap_ou_pct") or -1)
    _gap_blend_note = ""
    _poi_gap_divergence = None   # #2: di-hoist (dipakai utk disagreement flag/haircut O/U)
    _p_blend_o25: float | None = None
    if _gap_ou_pct >= 0:
        _p_poisson_o25 = _policy_o25_probability
        # Divergence-aware blend: ketika Poisson & GAP berbeda signifikan (|Δ| ≥ 20pp),
        # reduce GAP weight ke max 0.40. Mencegah GAP override Poisson di match di mana
        # kedua model sangat tidak setuju (biasanya sinyal noise di salah satu).
        # Backtest: Braga vs Porto (Poi=63%, GAP=37% → blend 45% → Under salah, actual Over)
        # Lorient vs Lens (Poi=64%, GAP=42% → blend 49% → Under salah, actual Over)
        _poi_gap_divergence = abs(_p_poisson_o25 - _gap_ou_pct)
        if _poi_gap_divergence >= 20.0:
            _old_gap_w = _eff_gap_weight
            _eff_gap_weight = min(_eff_gap_weight, 0.40)
            if _old_gap_w != _eff_gap_weight:
                logger.info(
                    f"[GAP-Divergence] Poi={_p_poisson_o25:.1f}% vs GAP={_gap_ou_pct:.1f}% "
                    f"Δ={_poi_gap_divergence:.1f}pp ≥ 20 → weight {_old_gap_w:.2f}→{_eff_gap_weight:.2f}"
                )
        _p_blend_o25   = round((1.0 - _eff_gap_weight) * _p_poisson_o25 + _eff_gap_weight * _gap_ou_pct, 1)
        _ou_dir_blend  = "Over" if _p_blend_o25 >= 50.0 else "Under"
        _shots_tier = "real_shots" if _both_real_shots else ("understat_xg" if _has_understat_xga else "goals_proxy")
        if _ou_dir_blend != ou_dir:
            logger.info(
                f"[GAP-Blend] Poisson P(O2.5)={_p_poisson_o25:.1f}% + GAP={_gap_ou_pct:.1f}% "
                f"w={_eff_gap_weight:.2f}({_shots_tier}) → blend={_p_blend_o25:.1f}% → override {ou_dir}→{_ou_dir_blend}"
            )
            ou_dir = _ou_dir_blend
        else:
            logger.info(
                f"[GAP-Blend] Poisson P(O2.5)={_p_poisson_o25:.1f}% + GAP={_gap_ou_pct:.1f}% "
                f"w={_eff_gap_weight:.2f}({_shots_tier}) → blend={_p_blend_o25:.1f}% → direction={ou_dir} (unchanged)"
            )
        _gap_blend_note = f" GAP={_gap_ou_pct:.1f}% blend={_p_blend_o25:.1f}%"
    if cup_context and lam_sum < 2.8 and lam_sum >= 2.5:
        logger.info(f"[Cup-1] O/U threshold 2.8: λ_sum={lam_sum:.2f} < 2.8 → Under")
    elif not cup_context and lam_sum < 2.65 and lam_sum >= 2.5:
        logger.info(f"[OU-1] Threshold 2.65: λ_sum={lam_sum:.2f} in grey zone → Under")

    _ou_rule_trace.append({"rule": "gap", "enabled": "gap" not in _ou_rules, "direction": ou_dir, "blend_over_25_pct": _p_blend_o25})

    # H2H override
    h2h_totals = [
        (m.get("home_score", 0) or 0) + (m.get("away_score", 0) or 0)
        for m in h2h
        if m.get("home_score") is not None and m.get("away_score") is not None
    ]
    h2h_avg, h2h_o25_rate = 0.0, 0.0
    if h2h_totals and "h2h" not in _ou_rules:
        h2h_avg = sum(h2h_totals) / len(h2h_totals)
        h2h_o25_rate = sum(1 for g in h2h_totals if g > 2.5) / len(h2h_totals) * 100
        # Minimum 3 H2H matches agar bisa override lambda direction
        # Guard tambahan: lam_sum >= 2.2 dan GAP blend tidak terlalu Under (<45%)
        # Mencegah H2H override ketika current form / λ sangat bertentangan dengan historis.
        _h2h_gap_ok = _gap_ou_pct < 0 or _p_blend_o25 >= 45.0  # GAP tidak ada atau tidak terlalu Under
        if _is_uefa_club:
            logger.info(
                f"[H2H-UEFA] H2H O/U override disabled untuk {match_league} "
                f"(gate tidak tervalidasi di format knockout/multi-leg)"
            )
        elif len(h2h_totals) >= 5 and h2h_avg >= 3.0 and h2h_o25_rate >= 70 and lam_sum >= 2.2 and _h2h_gap_ok:
            logger.info(
                f"[H2H-Over] H2H avg={h2h_avg:.2f} gol/match, O2.5%={h2h_o25_rate:.0f}% "
                f"(≥5 match, avg≥3.0, rate≥70%, lam={lam_sum:.2f}) → force Over"
            )
            ou_dir = "Over"
        elif len(h2h_totals) >= 5 and h2h_avg >= 3.0 and h2h_o25_rate >= 70 and (lam_sum < 2.2 or not _h2h_gap_ok):
            _gap_blend_display = (
                f"{_p_blend_o25:.1f}%" if _p_blend_o25 is not None else "unavailable"
            )
            logger.info(
                f"[H2H-Over] SKIPPED: H2H avg={h2h_avg:.2f} O2.5%={h2h_o25_rate:.0f}% "
                f"tapi λ_sum={lam_sum:.2f}<2.2 atau GAP blend={_gap_blend_display}<45% "
                "→ abaikan H2H override"
            )
        # [B] H2H low-scoring override → Under: H2H konsisten rendah lebih reliable dari λ
        elif len(h2h_totals) >= 5 and h2h_avg < 2.0 and h2h_o25_rate <= 33:
            prev_ou_dir = ou_dir
            ou_dir = "Under"
            logger.info(
                f"[B-H2H-Under] H2H avg={h2h_avg:.2f} gol/match, O2.5%={h2h_o25_rate:.0f}% "
                f"(≥5 match, avg<2.0, O2.5%≤33%) → force Under (was {prev_ou_dir})"
            )
    _ou_rule_trace.append({"rule": "h2h", "enabled": "h2h" not in _ou_rules, "direction": ou_dir, "average_total": h2h_avg})

    # xGA-implied total cross-check (setelah H2H override, sebelum line scan)
    # h_xga = Villarreal home xGA = expected goals by away team at this venue
    # a_xga = Elche away xGA   = expected goals by home team vs this opponent
    # Divergensi > 0.5 gol antara λ_sum dan xGA-total yang arahnya beda → blend 30% xGA
    _xga_total_implied = h_xga + a_xga  # reuse h_xga/a_xga dari BTTS block di atas
    if "xga" not in _ou_rules and _xga_total_implied > 0.5 and abs(_xga_total_implied - lam_sum) > 0.5:
        _xga_ou_dir = "Over" if _xga_total_implied >= 2.5 else "Under"
        if ou_dir != _xga_ou_dir:
            # Arah bertentangan: blend 70% λ_sum + 30% xGA-total untuk keputusan final
            _blended_total = round(0.70 * lam_sum + 0.30 * _xga_total_implied, 2)
            ou_dir = "Over" if _blended_total >= 2.55 else "Under"
            logger.info(
                f"[PySelect] O/U xGA-cross-check: λ_sum={lam_sum:.2f} "
                f"xGA-total={_xga_total_implied:.2f} → blend={_blended_total:.2f} → {ou_dir}"
            )
    _ou_rule_trace.append({"rule": "xga", "enabled": "xga" not in _ou_rules, "direction": ou_dir, "implied_total": _xga_total_implied})

    # ── DCI (Defensive Convergence Index) — tactical equilibrium override ──
    # Empirical validation — DIUKUR ULANG 2026-09-25 dengan filter as-of
    # (`validate_dci.py`: team_stats/standings season-matched + snapshot-dedup
    # `updated_at <= match_date`, H2H hanya < tanggal laga, lambda_sum asli dari
    # reasoning, flip Over→Under direkonstruksi). n Over=946 (incl. 23 flip) /
    # Under=1801, hanya baris n_components>=2:
    #   Over : <0.55 = 61.8% | 0.55-0.65 = 43.1% | 0.65-0.75 = 35.3% | ≥0.75 = 46.8%
    #   Under: <0.55 = 66.7% | 0.55-0.65 = 71.9% | 0.65-0.75 = 75.0% | ≥0.75 = 69.0%
    # Uji marginal vs lambda_sum (logit P(benar) ~ lambda_sum + DCI):
    #   Over  b2 = -1.81 (LRT p=6.4e-06) → DCI menambah info DI ATAS lambda_sum
    #   Under b2 = +1.02 (LRT p=0.001)
    # Jadi ambang flip 0.65 didukung. TAPI klaim lama "Over 28.6% / Under 78.3%
    # di DCI≥0.75" (dari skrip pra-as-of yang bocor look-ahead) TIDAK
    # ter-reproduksi (≥0.75: Over 46.8% n=47, Under 69.0% n=113). Ambang 0.75
    # tak pernah dipakai produksi (flip di 0.65) — jangan jadikan dasar
    # "hard ban" tanpa data baru.
    # Mechanism: mid-table×mid-table single-points-system fixtures induce a Nash-stable
    # defensive equilibrium (Kahneman-Tversky 1979 prospect theory: marginal disutility
    # of conceding at 1-1 ≫ marginal utility of scoring 2-1). The resulting score
    # distribution is mode-driven (1-0/1-1) rather than mean-driven; Poisson + GAP +
    # Dixon-Coles rho all systematically over-predict Over here.
    from backend.core.math.dci import compute_dci as _compute_dci
    _LEAGUE_SIZES = {
        "Premier League": 20, "La Liga": 20, "Serie A": 20, "Bundesliga": 18,
        "Ligue 1": 18, "Eredivisie": 18, "Liga Portugal": 18, "Süper Lig": 19,
        "2. Bundesliga": 18, "La Liga 2": 22, "Serie B": 20, "Ligue 2": 18,
        "Championship": 24, "League One": 24, "League Two": 24,
        "Eerste Divisie": 20, "Pro League": 16, "Austrian Bundesliga": 12,
        "Eliteserien": 16, "Allsvenskan": 16, "J1 League": 20, "Liga 1": 18,
        "Brasileirão Série A": 20, "Brasileirão Série B": 20, "MLS": 30,
        "Ekstraklasa": 18, "Danish Superliga": 12, "Fortuna Liga": 16,
        # Liga Tier B ber-slug ESPN mati / standings-kosong. Ukuran = jumlah tim
        # musim ini dari tabel Sofascore, supaya `standing_mid` (DCI) tak selalu
        # None: `_standing_mid` butuh `league_size` selain posisi kedua tim.
        "HNL": 10, "Egyptian Premier League": 20, "K League 1": 12,
        "Qatar Stars League": 12, "SuperLiga": 14, "Arabian Gulf League": 14,
        "Romanian Superliga": 16,
    }
    _dci_result = _compute_dci(
        home_ppda=home_ppda,
        away_ppda=away_ppda,
        home_xg_home_pm=home_xg_home_pm,
        away_xg_away_pm=away_xg_away_pm,
        home_gf_pm=home_gf_home_pm,
        away_gf_pm=away_gf_away_pm,
        home_position=home_position,
        away_position=away_position,
        league_size=_LEAGUE_SIZES.get(match_league or ""),
        h2h=h2h,
    )
    _dci_score = _dci_result.score
    _dci_active = "dci" not in _ou_rules and _dci_result.n_components >= 2  # require ≥2 real components
    _dci_note = ""
    _dci_flipped = False
    if _dci_active:
        _dci_note = f" DCI={_dci_score:.2f}({_dci_result.n_components}c)"
        # Hard flip: high DCI Over → Under
        # Threshold 0.65 — conservative buffer above 0.55 binary-split boundary.
        # Skip flip in cup/UEFA contexts: knockout dynamics violate equilibrium assumption
        # (trailing team must attack → asymmetric urgency).
        if _dci_score >= 0.65 and ou_dir == "Over" and not cup_context and not _is_uefa_club:
            _prev_dir = ou_dir
            ou_dir = "Under"
            _dci_flipped = True
            _dci_note += f" [FLIP {_prev_dir}→Under]"
            logger.info(
                f"[DCI-Flip] DCI={_dci_score:.2f} components={_dci_result.components} "
                f"weights={_dci_result.weights_used} → flip {_prev_dir}→Under "
                f"(as-of: Over acc 42.4% DCI≥0.55 vs 61.8% <0.55; "
                f"≥0.75=46.8% n=47, klaim 28.6% lama tak reproduksi)"
            )
        else:
            logger.info(
                f"[DCI] DCI={_dci_score:.2f} components={_dci_result.components} "
                f"ou_dir={ou_dir} (no flip)"
            )

    _ou_rule_trace.append({"rule": "dci", "enabled": _dci_active, "direction": ou_dir, "score": _dci_score, "flipped": _dci_flipped})

    # Scan all lines to find best edge in chosen direction.
    # Hanya gunakan .5 standard lines (1.5, 2.5, 3.5) — EXCLUDE quarter at_table lines.
    # Alasan: at_table quarter lines (2.25, 2.75, 3.25) evaluate IDENTIK dengan .5 adjacent line
    # untuk integer scoring (total < 2.25 ≡ total < 2.5 ≡ total ≤ 2), tapi punya implied
    # baseline berbeda → phantom edge. Exclude juga whole-number lines (2.0, 3.0) karena
    # ou_table["2.0"]==ou_table["2.5"] secara numerik tapi baseline 68% vs 53% → phantom Under 2.0.
    _OU_VALID_LINES = {"1.5", "2.5", "3.5"}
    all_ou_lines: list[tuple[float, float, str]] = []
    for ls, pct in ou_table.items():
        if ls not in _OU_VALID_LINES:
            continue
        try:
            all_ou_lines.append((float(ls), float(pct), ls))
        except (ValueError, TypeError):
            pass

    # Per-league implied probability (Over) — from literature/aggregated bookmaker data.
    # Baseline ini dipakai saat match odds tidak tersedia.
    # Nilai per liga berdasarkan historical avg goals & market survey:
    #   PL/Bundesliga: high-scoring → Over 2.5 implied lebih tinggi (~55%)
    #   Serie A/Ligue 1: defensive → Over 2.5 implied lebih rendah (~51%)
    #   Championship/lower: moderate (~52%)
    _LEAGUE_IMPLIED_OVER: dict[str, dict[float, float]] = {
        "Premier League":   {1.5: 84.0, 2.5: 55.0, 3.5: 26.0},
        "Bundesliga":       {1.5: 85.0, 2.5: 56.0, 3.5: 27.0},
        "La Liga":          {1.5: 82.0, 2.5: 52.0, 3.5: 23.0},
        "Serie A":          {1.5: 81.0, 2.5: 51.0, 3.5: 22.0},
        "Ligue 1":          {1.5: 81.0, 2.5: 51.0, 3.5: 22.0},
        "Championship":     {1.5: 83.0, 2.5: 53.0, 3.5: 24.0},
        "League One":       {1.5: 82.0, 2.5: 52.0, 3.5: 23.0},
        "League Two":       {1.5: 81.0, 2.5: 51.0, 3.5: 22.0},
    }
    _DEFAULT_IMPLIED_OVER = {1.5: 83.0, 2.5: 53.0, 3.5: 24.0}
    _TYPICAL_IMPLIED_OVER: dict[float, float] = (
        _LEAGUE_IMPLIED_OVER.get(match_league or "", _DEFAULT_IMPLIED_OVER)
        if match_league else _DEFAULT_IMPLIED_OVER
    )

    # Lantai garis 2.5 — 1.5 tak pernah dipilih.
    #
    # ALASANNYA BUKAN "phantom edge" (klaim komentar lama, dan itu KELIRU: garis
    # 1.5 dikuotasi bandar di 888 baris `match_odds`, jadi implied-nya riil —
    # bukan konstanta seperti kasus quarter/whole-number di atas). Diukur
    # 2026-08-06 di 3.723 prediksi O/U + 835 laga selesai ber-kuotasi 1.5:
    #
    #   1. Lantai ini nyaris tak mengikat. Under 1.5 lolos ambang seleksi Pass 2
    #      (≥55%) hanya di 48/3.723 laga = 1,29% (Pass 1 ≥60%: 0,73%) — butuh
    #      λ_sum ≤1,52. Yang membuang 1.5 di 98,7% laga adalah ambang prob,
    #      bukan baris ini.
    #   2. Di 1,3% sisanya pasar TERKALIBRASI, jadi tak ada yang bisa dipanen:
    #      aktual 24,3% vs implied de-vig 24,5%, tiap bucket implied jatuh di
    #      dalam CI aktualnya, ROI flat −5,8% ≈ persis vig.
    #
    # Jadi lantai ini higienitas (mempersempit permukaan di market yang belum
    # punya edge terbukti — resolusi O/U 0,0038), BUKAN koreksi bias.
    #
    # Kapan layak ditinjau ulang: bucket λ_sum 1,2-1,6 menunjukkan Under 1.5
    # menang 55,0% (n=60) sementara implied di bucket ber-kuotasi terendah 44,2%
    # — selisih ~11pp. TAPI hanya n=2 laga di sana yang punya kuotasi 1.5 riil,
    # jadi itu belum terukur. Prasyarat sebelum lantai ini dicabut: kumpulkan
    # odds garis 1.5 untuk laga λ rendah sampai n≥50, lalu ukur ROI-nya.
    #
    # Catatan: Over 1.5 TIDAK dibuang oleh baris ini melainkan oleh gate MinOdds
    # 1.30 (`_MIN_PICK_ODDS`) — harga rata-ratanya 1,26 dan 68% kuotasi di bawah
    # gate. Over/Under 0.5 gugur lebih dulu secara aritmetika (P(Under 0.5) rata2
    # 7,9% → 0/3.723 lolos ambang; Over 0.5 rata2 1,05 → 99% di bawah MinOdds).
    all_ou_lines = [(lv, pct, ls) for lv, pct, ls in all_ou_lines if lv >= 2.5]

    totals_odds = (market_odds or {}).get("totals", {})
    totals_line_float = None
    if totals_odds:
        try:
            totals_line_float = float(str(totals_odds.get("line", 2.5)))
        except (ValueError, TypeError):
            pass
    # Ladder implied RIIL per-garis (1xBet/Sofascore kasih full ladder). Sumber
    # SAMA dgn detect_value_bets → bikin edge market-selection konsisten.
    _totals_lines = (market_odds or {}).get("totals_lines") or []

    def _ou_implied_pct(lv: float, direction: str) -> tuple[float, bool, str]:
        """Implied% (0-100) garis lv + arah. Prioritas: (1) quote exact,
        (2) interpolasi informatif, (3) hardcoded league-avg.
        Return (implied%, is_executable, source).

        source ∈ {exact_ladder, exact_main, interpolated, constant}.
        `constant` = resolver mengembalikan "missing" dan kita mensubstitusi
        `_TYPICAL_IMPLIED_OVER` — dinamai dari nilai yang BENAR-BENAR dilaporkan,
        bukan dari kegagalan lookup-nya, supaya tag hilir tidak berbohong soal
        angka yang ditampilkannya.
        FIX: dulu garis non-main pakai hardcoded walau ladder riil tersedia →
        edge inflated (mis. Under 3.5 implied 76% hardcoded vs 80% riil = +4pp palsu)."""
        _quote = resolve_totals_quote(lv, direction, totals_odds, _totals_lines)
        if _quote["implied_prob"] is not None:
            return (round(float(_quote["implied_prob"]) * 100, 1),
                    bool(_quote["executable"]), str(_quote["source"]))
        base_over = _TYPICAL_IMPLIED_OVER.get(lv, 50.0)
        return (base_over if direction == "Over" else 100.0 - base_over), False, "constant"

    def _score_line(lv: float, pct: float) -> tuple[float, float]:
        """Return (model_pct, gap_vs_implied) untuk satu line."""
        if lv == 2.5 and _OU_PROB_SOURCE_CFG == "blend" and _p_blend_o25 is not None:
            pct = float(_p_blend_o25)   # arm: prob O2.5 = blend (sama sumber dgn arah)
        elif lv == 2.5 and _uefa_policy:
            pct = _policy_o25_probability
        mp = pct if ou_dir == "Over" else (100.0 - pct)
        baseline, _, _ = _ou_implied_pct(lv, ou_dir)
        return mp, mp - baseline

    # FIX audit #6 (2026-07-03): default arah-AWARE. Dulu init = ou_table["2.5"]
    # = P(Over 2.5) tanpa peduli ou_dir → bila Pass 1 & Pass 2 dua-duanya gagal
    # (semua mp < 55, mis. arah dipaksa Under oleh H2H/DCI di λ_sum tinggi),
    # pick "Under 2.5" dilaporkan dengan model_pct = P(Over) → edge/conf sampah
    # (P(O)=65 → edge phantom +7 padahal P(U)=35 → edge riil −23).
    _p_o25_default = (
        float(_p_blend_o25)
        if (_OU_PROB_SOURCE_CFG == "blend" and _p_blend_o25 is not None)
        else _policy_o25_probability
    )
    best_ou_line = "2.5"
    best_ou_model_pct = _p_o25_default if ou_dir == "Over" else (100.0 - _p_o25_default)
    best_ou_gap = -999.0

    # GAP line cap: jika blend P(O2.5) < 60% → jangan ambil Over 3.5 (terlalu agresif)
    # Logika: kalau blend hanya 57% untuk O2.5, tidak masuk akal pilih O3.5 (butuh lebih banyak gol)
    # Pakai _p_blend_o25 (blend divergence-aware yang sama dipakai utk arah O/U) — bukan
    # re-compute 50/50 kasar yang mengabaikan _eff_gap_weight. Short-circuit _gap_ou_pct>=0
    # menjamin _p_blend_o25 sudah ter-assign. Kini konsisten dgn log [GAP-LineCap] di bawah.
    _gap_line_cap = _gap_ou_pct >= 0 and _p_blend_o25 < 60.0

    # Pass 1: hanya kandidat dengan model confidence >= 60%
    for lv, pct, ls in all_ou_lines:
        # GAP line cap: skip Over 3.5 jika blend rendah
        if _gap_line_cap and ou_dir == "Over" and lv >= 3.5:
            logger.info(f"[GAP-LineCap] Skip Over {ls} — blend P(O2.5)={_p_blend_o25:.1f}%<60% (GAP={_gap_ou_pct:.1f}%)")
            continue
        mp, gap = _score_line(lv, pct)
        if mp >= 60.0 and gap > best_ou_gap:
            best_ou_gap = gap
            best_ou_line = ls
            best_ou_model_pct = mp

    # Pass 2 (fallback): tidak ada yang lolos 60% → ambil model_pct tertinggi dengan gate 55%
    # Lantai 2.5 tetap berlaku di sini — lihat alasan terukur di blok lantai di atas.
    # Justru Pass 2-lah yang paling mungkin mendarat di 1.5 kalau lantai dicabut
    # (Pass 1 ≥60% cuma 0,73% laga, Pass 2 ≥55% 1,29%), jadi menghilangkan filter
    # di sini akan membatalkan lantai itu sendiri.
    if best_ou_gap == -999.0:
        all_fallback = [(float(l), float(p), l) for l, p in ou_table.items()
                        if l in _OU_VALID_LINES and float(l) >= 2.5]
        for lv, pct, ls in all_fallback:
            if _gap_line_cap and ou_dir == "Over" and lv >= 3.5:
                continue
            mp, gap = _score_line(lv, pct)
            if mp >= 55.0 and mp > best_ou_model_pct:
                best_ou_model_pct = mp
                best_ou_line = ls
                best_ou_gap = gap

    _ou_rule_trace.append({"rule": "line_scan", "direction": ou_dir, "line": best_ou_line, "model_pct": best_ou_model_pct})

    # Fix H: PL Over 2.5 → Under 3.5 redirect
    # Under 3.5 structurally superior di PL karena xG efficiency = 0.911 (teams create
    # chances tapi konversi rendah → λ_sum overestimate total goals).
    # Backtest 122 PL: Under 3.5 beats Over 2.5 di SEMUA threshold < 3.1.
    # λ_sum ≥ 3.1: Over 2.5 market-level (56%>52%) tapi BB regression (73.8%→70.5%)
    # karena Over 2.5 gets selected as BB (higher edge) with lower accuracy → redirect tetap.
    if "pl_redirect" not in _ou_rules and match_league == "Premier League" and ou_dir == "Over" and best_ou_line == "2.5":
        ou_dir = "Under"
        best_ou_line = "3.5"
        best_ou_model_pct = 100.0 - float(ou_table.get("3.5", 50.0))
        logger.info(
            f"[PL-OU-Redirect] Over 2.5 → Under 3.5 (λ_sum={lam_sum:.2f}, "
            f"model P(U3.5)={best_ou_model_pct:.1f}%)"
        )

    _ou_rule_trace.append({"rule": "pl_redirect", "enabled": "pl_redirect" not in _ou_rules, "direction": ou_dir, "line": best_ou_line})

    # ── Invarian arah: pick O/U tak boleh melawan probabilitasnya sendiri ───────
    # Arah diambil dari λ_sum (ambang 2.65/2.80) sedangkan probabilitasnya dari
    # P(O2.5). Di jalur fallback (tak ada garis lolos ≥55%) keduanya bisa berselisih:
    # λ=2.65 → P(O2.5)=49,4% (<50) → pick "Over" yang modelnya sendiri nilai lebih
    # mungkin "Under". Terukur 2026-09-20: 58 dari 386 pick settled (15%) terbit
    # "Over 2.5" dengan model_pct≈47%. Arah dibalik agar konsisten dengan
    # probabilitas (komplemennya di garis yang sama), dan dicatat eksplisit supaya
    # audit tak membaca pick yang bertentangan sendiri di DB/forward-eval.
    # Jalur scan (mp≥55) dan PL-redirect (mp≈70) tak pernah memicunya.
    if best_ou_model_pct < 50.0:
        _prev_ou_dir = ou_dir
        ou_dir = "Over" if ou_dir == "Under" else "Under"
        best_ou_model_pct = 100.0 - best_ou_model_pct
        _ou_rule_trace.append({
            "rule": "direction_probability_consistency",
            "flipped_from": _prev_ou_dir, "direction": ou_dir,
            "model_pct": round(best_ou_model_pct, 1),
        })
        logger.info(
            f"[OU-DIR-CONSISTENCY] {_prev_ou_dir} {best_ou_line} model_pct="
            f"{100.0 - best_ou_model_pct:.1f}%<50 → flip ke {ou_dir} "
            f"(model_pct={best_ou_model_pct:.1f}%)"
        )

    # implied garis terpilih: prioritas ladder riil → main line → hardcoded.
    implied_ou, _ou_implied_real, _ou_implied_src = _ou_implied_pct(float(best_ou_line), ou_dir)

    def _ou_execution_contract(direction: str) -> dict[str, object]:
        """Expose whether the selected O/U line has a bookable exact quote.

        Selection may still use an interpolated or constant probability for
        analysis, but downstream persistence and presentation must not mistake
        that estimate for an executable bookmaker price.
        """
        quote = resolve_totals_quote(float(best_ou_line), direction, totals_odds, _totals_lines)
        executable = bool(quote["executable"])
        return {
            "execution_status": "EXECUTABLE" if executable else "ANALYSIS_ONLY",
            "quote_source": str(quote["source"]),
            "entry_odds": quote["raw_odds"] if executable else None,
        }

    _ou_execution = _ou_execution_contract(ou_dir)
    # _ou_has_real_odds: True jika implied garis terpilih dari odds RIIL (ladder/main)
    _ou_has_real_odds = _ou_implied_real
    _ou_line_exact_match = _ou_has_real_odds
    # _ou_has_any_odds: bookmaker punya O/U odds (main ATAU ladder) → edge floor aktif
    _ou_has_any_odds = bool((totals_odds and totals_line_float) or _totals_lines)
    # Anchor pasar: diterapkan SEBELUM edge dihitung, sehingga edge_ou (=λ·edge mentah)
    # dan semua turunannya (conf, gate floor, persistence) ikut konsisten.
    _ou_anchor_below_half = False
    if _OU_MARKET_ANCHOR_LAMBDA_CFG < 1.0 and _ou_has_real_odds:
        best_ou_model_pct, _ou_anchor_below_half = _anchor_ou_probability(
            best_ou_model_pct, implied_ou, _ou_rule_trace)
    edge_ou = round(best_ou_model_pct - implied_ou, 1)
    # Audit kelas-2: implied garis pilihan BUKAN kuotasi riil (hardcoded league-avg)
    # → edge di-NOL-kan (unknown), pola AH fix #4. Uji sinyal korpus: edge-vs-
    # konstanta O/U nol informasi setelah kontrol garis+arah (LRT p=0.60) DAN
    # bias komposisi struktural (Under 3.5 tak pernah bisa edge positif vs
    # konstanta 73-78 → pick terkalibrasi terbaik ter-hard-exclude dari BB).
    def _ou_build_noodds_tag(source: str, has_real: bool) -> str:
        """Tag O/U saat implied BUKAN kuotasi yang bisa dieksekusi.

        `src=` dibawa masuk karena DUA kondisi yang sangat berbeda dulu memakai
        label yang sama persis: implied hasil INTERPOLASI (turunan pasar — angka
        yang ditampilkan masih membawa informasi bandar) vs implied KONSTANTA
        league-avg (bukan informasi pasar sama sekali). Keduanya sama-sama
        edge=0, tapi yang pertama masih layak dibaca manusia dan yang kedua
        tidak — tanpa `src=`, audit korpus tak bisa memisahkannya.

        Dibuat helper (bukan ekspresi inline seperti sebelumnya) karena tag ini
        dipakai di DUA titik: jalur utama dan rebuild pasca cross→Over. Versi
        inline yang lama hanya ada di jalur utama, sehingga tag pasca-flip bisa
        BASI saat realness berubah arah (kuotasi `implied_over` vs
        `implied_under` bisa beda ketersediaan di entri ladder yang sama).
        """
        if has_real or _EDGE_NOODDS_LEGACY:
            return ""
        if _ou_has_any_odds:
            return (f" [OU-line-no-quote src={source}: exact quote tidak tersedia, "
                    "edge di-nol-kan]")
        return f" [OU-no-odds src={source}: implied konstanta, edge di-nol-kan]"

    _ou_noodds_tag = _ou_build_noodds_tag(_ou_implied_src, _ou_has_real_odds)
    if _ou_noodds_tag:
        edge_ou = 0.0
    # `edge_raw` = edge model-vs-pasar SEBELUM hedge keyakinan (Cross-6 ×0,7,
    # DCI-OverPenalty ×0,6). Perekaman ini memisahkan "model melihat value" dari
    # "aturan keyakinan menekan angkanya" — tanpa itu keduanya tak bisa dibedakan,
    # karena `result_ou["edge"]` memikul keduanya sekaligus.
    #
    # TERUKUR 2026-09-24, dan hasilnya MEMBATASI kekhawatiran itu: 42 baris
    # (10,9% kohort, SEMUANYA Over) memang teredam, TAPI hanya 1 di antaranya
    # berpindah bucket gate. Sisanya sudah berada di sisi yang sama tanpa peredam,
    # sebab peredam hanya bisa memindahkan baris yang edge mentahnya jatuh di pita
    # [floor, floor/0,6) — di atas pita itu edge teredam tetap lolos floor, di
    # bawahnya sudah tertahan. Kriteria atas edge MENTAH karena itu memberi set
    # hampir identik (terbit 213 vs 212 baris; ROI −9,6% vs −10,0%; ditahan +8,8%
    # vs +9,2%) dan inversi gate tak berubah sama sekali.
    #
    # Jadi peredam BUKAN tuas publikasi. Saluran sesungguhnya adalah `conf` (yang
    # memang mereka set eksplisit: min 0,55 / ×0,85) dan angka edge yang
    # dipersist. Inversi gate berasal dari sinyal edge model sendiri. Klaim awal
    # "42 baris berpindah karena pengali manual" itu keliru dan dikoreksi di sini.
    #
    # Ini PEREKAMAN, bukan perubahan perilaku: gate, `edge_floored`, dan BB tetap
    # memakai `edge_ou` yang teredam.
    edge_ou_raw = edge_ou
    _ou_edge_dampeners: list[str] = []
    conf_ou = _calibrate_confidence(best_ou_model_pct, edge=edge_ou, market="over_under")

    # ── LLM O/U lean modulation — AUDIT-ONLY (tak menyentuh conf/pick) ─────────
    # LLM menghasilkan "O/U lean: Over/Under (conviction: X)" di Turn 1, tapi
    # lean generik ini TIDAK mengubah confidence maupun pick (lihat "Case 2" di
    # bawah). Yang tersisa hanya tag reasoning agar bisa di-audit dari DB.
    # Catatan: boost/penalty lama di sini DIHAPUS 2026-09-25 — nilainya dihitung
    # tapi tak pernah diaplikasikan (logika mati), sehingga log-nya menyesatkan.
    _llm_ou_valid    = turn1_ou in ("Over", "Under")
    _llm_ou_agree    = _llm_ou_valid and turn1_ou == ou_dir
    _llm_ou_disagree = _llm_ou_valid and turn1_ou != ou_dir
    _llm_ou_tag      = ""   # ditambahkan ke reasoning string agar bisa di-audit dari DB
    # Case 2: generic Turn-1 leans are never allowed to alter an exact O/U
    # candidate. They remain audit-only until a candidate-bound assessment is
    # empirically validated and explicitly promoted.
    if _llm_ou_agree:
        _llm_ou_tag = f" [LLM-OU:GENERIC_SHADOW agree {turn1_ou_conv or 'mod'}]"
        logger.info(
            f"[LLM-OU] AGREE: LLM={turn1_ou}({turn1_ou_conv or 'default'}) model={ou_dir} "
            "→ shadow only; exact candidate required"
        )
    elif _llm_ou_disagree:
        _llm_ou_tag = f" [LLM-OU:GENERIC_SHADOW disagree {turn1_ou_conv or 'mod'}]"
        logger.info(
            f"[LLM-OU] DISAGREE: LLM={turn1_ou}({turn1_ou_conv or 'default'}) model={ou_dir} "
            "→ shadow only; exact candidate required"
        )
    elif _llm_ou_valid:
        _llm_ou_tag = f" [LLM-OU:{turn1_ou}({turn1_ou_conv or '?'})]"

    # Backtest fix: Over 2.5 conf=0.76 dan conf=0.73 sama-sama 56% akurasi.
    # Kenaikan conf 0.73→0.76 tidak prediktif untuk Over lines — model sistematis
    # overestimate scoring probability (terutama EPL). Cap Over conf di 0.73.
    # Under lines sebaliknya: Under 3.5 = 94%, Under 2.5 = 72% → biarkan mencapai 0.76.
    if ou_dir == "Over" and conf_ou > 0.73:
        conf_ou = 0.73
        logger.info(
            f"[PySelect] Over-line conf cap 0.73: {ou_dir} {best_ou_line} "
            f"(backtest: Over2.5 flat 56% at 0.73 vs 0.76)"
        )
    # ── Paul & Weinbach (2002) + Farinella & Moffett (2013): High-Line Under Boost ─
    # Bettors secara behavioral over-bet Over pada game yang "exciting" (high-total) →
    # bookmaker menginflas line lebih tinggi dari nilai sebenarnya → Under jadi structural value.
    # Dari NFL data (1979-2000): Under win rate 58.74% saat line ≥7% di atas mean.
    # Threshold soccer: ≥3.25 (17.5% di atas mean ~2.75). Boost Under confidence 1 tier.
    # Syarat: UNDER pick, bookmaker line ≥ 3.25, model expected total lebih rendah dari line,
    # dan conf belum di tier tertinggi.
    if ou_dir == "Under" and totals_line_float is not None and conf_ou < 0.73:
        try:
            _bk_ou_line = float(totals_line_float)
            _model_total = lam_sum  # model expected total goals
            if _bk_ou_line >= 3.25 and _model_total < _bk_ou_line - 0.15:
                _old_conf_ou = conf_ou
                conf_ou = min(0.73, conf_ou + 0.03)
                logger.info(
                    f"[PySelect] High-line Under boost: bk_line={_bk_ou_line:.2f} ≥ 3.25, "
                    f"model_total={_model_total:.2f} < line-0.15 "
                    f"(Paul&Weinbach 2002 + Farinella&Moffett 2013) → conf {_old_conf_ou:.2f}→{conf_ou:.2f}"
                )
        except (ValueError, TypeError):
            pass

    # [6] Cross-market consistency check: BTTS=No + O/U Over ≥ 2.5 → contradiction
    # Jika model prediksi clean sheet salah satu tim (BTTS No) tapi juga Over 2.5+,
    # itu artinya butuh 3+ gol dengan 1 tim nol → unlikely. Berlaku untuk SEMUA liga (bukan cup saja).
    if "cross_market" not in _ou_rules and pick_btts == "No" and ou_dir == "Over" and float(best_ou_line) >= 2.5:
        _old_conf_ou = conf_ou
        conf_ou = min(conf_ou, 0.55)
        edge_ou = round(edge_ou * 0.7, 1)  # shrink edge juga
        _ou_edge_dampeners.append("Cross-6")
        logger.info(
            f"[Cross-6] Cross-market: BTTS=No + Over{best_ou_line} → contradiction, "
            f"conf_ou {_old_conf_ou:.2f}→{conf_ou:.2f} edge shrunk"
        )

    # ── DCI confidence modulation ────────────────────────────────────────────────
    # Soft penalty/boost based on tactical equilibrium signal. Hard flip already
    # applied earlier; this handles the 0.55 ≤ DCI < 0.65 grey zone + Under boost.
    if _dci_active and _dci_score >= 0.55:
        if ou_dir == "Under":
            _old_conf = conf_ou
            conf_ou = round(min(0.78, conf_ou * 1.05), 4)
            if conf_ou != _old_conf:
                logger.info(
                    f"[DCI-UnderBoost] DCI={_dci_score:.2f} → conf {_old_conf:.3f}→{conf_ou:.3f} "
                    f"(as-of: Under acc 71.9% DCI≥0.55 vs 66.7% <0.55; ≥0.75=69.0%)"
                )
        elif ou_dir == "Over":
            # Reaches here only if cup/UEFA bypassed the flip, or DCI in [0.55, 0.65)
            # NT competitions (WC/qualifiers/continental): avg 3.05 goals/match (WC 2026),
            # attacking tournaments → DCI "defensive equilibrium" signal less applicable.
            # Evidence: WC 2026 Over picks 70% correct (7/10) → soften penalty vs ×0.85.
            from backend.core.config import _NT_COMPETITIONS as _NT_COMP_DCI_OU
            _dci_over_mult = 0.93 if match_league in _NT_COMP_DCI_OU else 0.85
            _old_conf = conf_ou
            conf_ou = round(conf_ou * _dci_over_mult, 4)
            edge_ou = round(edge_ou * 0.6, 1)  # shrink edge — Over is suspect here
            _ou_edge_dampeners.append("DCI-OverPenalty")
            logger.info(
                f"[DCI-OverPenalty] DCI={_dci_score:.2f} mult={_dci_over_mult} → conf {_old_conf:.3f}→{conf_ou:.3f} "
                f"edge shrunk (Over acc: NT=70%, league 42.4% at DCI≥0.55)"
            )

    # ── Edge floor (final guard): cegah O/U jadi best_bet tanpa genuine edge ─────
    # Dipasang SETELAH semua boosts agar tidak ada rule lain yang bypass floor.
    # Edge floor aktif jika bookmaker punya O/U odds di line MANAPUN:
    # - Exact match (model line = bk line): floor = 1.5% (real implied tersedia)
    # - Any odds (bk punya line lain, mis. 2.5 tapi model pilih 3.5): floor = 1.5%
    #   (market pricing ada → hardcoded implied bukan alasan untuk bypass floor)
    # - Tanpa odds sama sekali: floor = 0.0% (fallback toleran)
    # Di bawah floor → conf dikunci ke 0.52 + _ou_edge_floored=True.
    # BB section menggunakan flag ini untuk hard-exclude O/U dari kompetisi best_bet.
    # Audit kelas-2: floor hanya bermakna bila edge diukur vs kuotasi RIIL di garis
    # pilihan. Dulu `any_odds` cukup → phantom NEGATIF (model vs hardcoded 73-78 di
    # Under 3.5) men-floor + BB-exclude pick yang model justru paling yakin. Kini
    # edge non-real sudah 0 → floor dilewati (sentinel −999); edge negatif RIIL
    # tetap floored. Catatan jujur (kritik W3): un-floor kelas phantom = penghapusan
    # mekanisme eksklusi arbitrer, BUKAN "value pulih" — efek netto dipantau forward.
    if _EDGE_NOODDS_LEGACY:
        _ou_edge_floor = _OU_EDGE_FLOOR_CFG if _ou_has_any_odds else 0.0
    else:
        _ou_edge_floor = _OU_EDGE_FLOOR_CFG if _ou_has_real_odds else -999.0
    _ou_edge_floored = False
    # Arm seleksi OU_SUPPRESS_LINES: garis yang disupresi → ABSTAIN (gate), BUKAN
    # re-route. A/B paired (2026-09-25) membuktikan re-route 3.5→2.5 merugikan
    # (−39.2% vs −15.2% pada pick berubah), sedangkan abstain menyisakan 2.5 (−0.9%).
    _ou_suppressed = (
        bool(_OU_SUPPRESS_LINES_CFG)
        and best_ou_line is not None
        and float(best_ou_line) in _OU_SUPPRESS_LINES_CFG
    )
    # Arm OU_LEAGUE_BLOCK: liga yang O/U-nya anti-predictive (win non-gated <50%).
    # ABSTAIN (gate), tidak menyentuh pick/garis — konsisten dgn suppress-line.
    _ou_league_blocked = (
        bool(_OU_LEAGUE_BLOCK_CFG)
        and (match_league or "").strip().lower() in _OU_LEAGUE_BLOCK_CFG
    )
    # Arm EKSPERIMEN OU_LEAGUE_EDGE_CEILING: di liga edge-terbalik, tolak pick ber-edge
    # TERLALU TINGGI (kebalikan edge-floor). ABSTAIN, tidak mengubah pick/garis.
    _ou_league_ceiling = _OU_LEAGUE_EDGE_CEILING_CFG.get((match_league or "").strip().lower())
    _ou_league_ceiling_gated = _ou_league_ceiling is not None and edge_ou > _ou_league_ceiling
    _ou_anchor_gate = _ou_anchor_below_half and edge_ou >= _ou_edge_floor
    if (edge_ou < _ou_edge_floor or _ou_anchor_below_half or _ou_suppressed
            or _ou_league_blocked or _ou_league_ceiling_gated):
        conf_ou = 0.52
        _ou_edge_floored = True
        if _ou_league_ceiling_gated:
            _gate_reason_ou = (
                f"OU-LeagueEdgeCeiling: liga '{match_league}' edge {edge_ou:+.1f}% > "
                f"batas {_ou_league_ceiling:+.1f}% (edge terbalik → abstain)"
            )
            logger.info(
                f"[OU-LeagueEdgeCeiling] {ou_dir} {best_ou_line}: liga '{match_league}' "
                f"edge={edge_ou:+.1f}% > ceiling={_ou_league_ceiling:+.1f}% → conf 0.52, abstain"
            )
        elif _ou_league_blocked:
            _gate_reason_ou = (
                f"OU-LeagueBlock: liga '{match_league}' diblokir arm "
                f"(abstain; audit 2026-09-25 non-gated win <50%)"
            )
            logger.info(
                f"[OU-LeagueBlock] {ou_dir} {best_ou_line}: liga '{match_league}' "
                "diblokir → conf 0.52, abstain dari best_bet"
            )
        elif _ou_suppressed:
            _gate_reason_ou = (
                f"OU-SuppressLine: garis {best_ou_line} disupresi oleh arm "
                f"(abstain; BUKAN re-route)"
            )
            logger.info(
                f"[OU-SuppressLine] {ou_dir} {best_ou_line} disupresi → conf 0.52, "
                "abstain dari best_bet (pick tidak di-re-route)"
            )
        elif _ou_anchor_gate:
            _gate_reason_ou = (
                f"OU-MarketAnchor: anchored model_pct {best_ou_model_pct:.1f}% < 50% "
                f"(λ={_OU_MARKET_ANCHOR_LAMBDA_CFG:.2f})"
            )
            logger.info(
                f"[OU-MarketAnchor] {ou_dir} {best_ou_line}: anchored pct="
                f"{best_ou_model_pct:.1f}% <50 walau edge={edge_ou:+.1f}% ≥ floor="
                f"{_ou_edge_floor:+.1f}% → conf capped 0.52, excluded from best_bet "
                f"(arah TIDAK dibalik: membalik = mengubah pick, bukan mengecilkan edge)"
            )
        else:
            _gate_reason_ou = f"OU-EdgeFloor: edge {edge_ou:+.1f}% < floor {_ou_edge_floor:+.1f}% (no genuine edge)"
            logger.info(
                f"[OU-EdgeFloor] {ou_dir} {best_ou_line}: edge={edge_ou:+.1f}% < floor={_ou_edge_floor:+.1f}% "
                f"({'exact_line' if _ou_line_exact_match else 'bk_line=' + str(totals_line_float) if _ou_has_any_odds else 'no_odds'}) "
                f"→ conf capped 0.52, excluded from best_bet"
            )

    # ── NT O/U minimum confidence floor (pre-Platt) ─────────────────────────────
    # Tanpa real odds, implied O/U = hardcoded league average (palsu) → edge = model − fake.
    # _calibrate_confidence dengan edge palsu + DCI penalty bisa collapse conf ke 0.52-0.55
    # padahal model signal genuine (WC 2026: non-gated O/U 65.6%, conf 0.62-0.65 = 79%).
    # Floor 0.58 hanya berlaku jika: NT competition + tanpa real odds + model yakin (≥60%) + tidak terfloored edge.
    from backend.core.config import _NT_COMPETITIONS as _NT_COMP_OU_FLOOR
    if (match_league in _NT_COMP_OU_FLOOR
            and not _ou_has_any_odds
            and best_ou_model_pct >= 60.0
            and not _ou_edge_floored
            and conf_ou < 0.58):
        _old_conf_ou = conf_ou
        conf_ou = 0.58
        logger.info(
            f"[NT-OU-Floor] {match_league}: conf {_old_conf_ou:.3f}→0.58 "
            f"(no real odds → fake implied → floor applied; model={best_ou_model_pct:.1f}%)"
        )

    # ── Blowout suppression gate ─────────────────────────────────────────────────
    # Ketika λ_mismatch tinggi (satu tim jauh lebih kuat), distribusi gol menjadi
    # heavy-tailed ke kanan — tim favorit bisa cetak 4-5 gol sendirian.
    # Poisson/NB *underestimate* probabilitas skor ekstrem ini → Under pada matchup
    # mismatch sangat sering salah meski edge terlihat bagus vs implied pasar.
    # Kasus: Portugal 2.055 / Uzbekistan 0.778 = 2.64 → Under 3.5 dipilih → Portugal 5-0.
    #
    # Threshold:
    #   NT:     ratio > 2.5  (cross-confed mismatch lebih sering; ξ_NT long half-life flatten gap)
    #   Leagues: ratio > 3.5 (lebih jarang; Liga domestik jarang ada 3.5× gap final-λ)
    # Action: hard-exclude O/U dari best_bet via _ou_edge_floored. Market pick tetap ada
    # (conf tidak di-collapse ke 0.52) — hanya tidak boleh jadi BB rekomendasi taruhan.
    _ou_blowout_gated = False
    if ou_dir == "Under" and not _ou_edge_floored:
        _lam_min = max(0.01, min(lam_home, lam_away))
        _lam_max = max(lam_home, lam_away)
        _lam_mismatch_ratio = _lam_max / _lam_min
        from backend.core.config import _NT_COMPETITIONS as _NT_COMP_BLOWOUT
        _blowout_thresh = 2.5 if match_league in _NT_COMP_BLOWOUT else 3.5
        if _lam_mismatch_ratio >= _blowout_thresh:
            _ou_blowout_gated = True
            logger.info(
                f"[Blowout-Gate] Under {best_ou_line} suppressed: "
                f"λ_mismatch={_lam_mismatch_ratio:.2f} ≥ {_blowout_thresh} "
                f"(λ_home={lam_home:.3f} λ_away={lam_away:.3f}) "
                f"— Poisson underestimates heavy-tailed blowout risk "
                f"({'NT' if match_league in _NT_COMP_BLOWOUT else 'league'} threshold)"
            )

    # #2: O/U submodel-disagreement flag + haircut (Poisson goal-rate vs GAP shot-process)
    _ou_disagree_note = ""
    _ou_dis_lvl, _ou_dis_cut = _totals_disagree_level(_poi_gap_divergence)
    if _ou_dis_lvl > 0:
        _old_co = conf_ou
        conf_ou = round(max(0.52, conf_ou - _ou_dis_cut), 4)
        _lbl = "severe" if _ou_dis_lvl == 2 else "notable"
        _ou_disagree_note = f" [Totals-Disagree {_lbl} Δ={_poi_gap_divergence:.1f}pp conf-{_ou_dis_cut:.2f}]"
        logger.info(
            f"[Totals-Disagree] O/U Poisson vs GAP Δ={_poi_gap_divergence:.1f}pp ({_lbl}) "
            f"→ conf {_old_co:.3f}→{conf_ou:.3f}"
        )

    result_ou = {
        "prediction": ou_dir, "line": best_ou_line,
        "rule_trace": _ou_rule_trace,
        "confidence": conf_ou,
        "model_pct":  round(best_ou_model_pct, 1),
        "edge":       edge_ou,
        "edge_raw":   edge_ou_raw,
        "edge_dampeners": list(_ou_edge_dampeners),
        "edge_floored": _ou_edge_floored,
        # Observabilitas terstruktur (bukan cuma regex atas reasoning). Tak ikut ke
        # tabel Prediction — `_build_prediction_rows` menyalin field per-nama.
        "implied_source": _ou_implied_src,
        **_ou_execution,
        "reasoning": (
            f"λ_sum={lam_sum:.2f} H2H avg={h2h_avg:.1f} O2.5%={h2h_o25_rate:.0f}%{_gap_blend_note}{_dci_note}; "
            f"{ou_dir} {best_ou_line} model={best_ou_model_pct:.1f}% vs implied={implied_ou:.1f}% → edge={edge_ou:+.1f}%"
            + (" [FLOORED]" if _ou_edge_floored else "") + _ou_noodds_tag + _ou_disagree_note + _llm_ou_tag
        ),
    }

    if ou_probability_policy == "canonical" and _ou_canonical_error:
        result_ou.update(gated=True, gate_reason="INVALID_CANONICAL_OU_DISTRIBUTION",
                         bb_excluded=True, best_bet_eligible=False)

    # ── Cross-market validation: BTTS Yes + Under 2.5 ──
    # BTTS Yes + Under 2.5 hanya valid untuk skor persis 1-1.
    # Jika P(1-1) rendah → kombinasi ini "phantom edge" yang menghasilkan 25% accuracy.
    # Fix: jika P(1-1) < 8%, flip pick dengan edge lebih lemah.
    # `_cross_market_narrow_capped` dicatat agar cap 0.57 narrow ikut di-re-enforce
    # pasca-Platt (pola `_post_platt_market_caps`), bukan diregangkan Platt — sama
    # konvensinya dengan cap epistemik data-poor/early-season/NT.
    _cross_market_narrow_capped = False
    if "cross_market" not in _ou_rules and pick_btts == "Yes" and ou_dir == "Under" and best_ou_line == "2.5":
        _top_scores = poisson_data.get("top_scores") or []
        _p_1_1_raw = poisson_data.get("p_1_1_pct")
        if _p_1_1_raw is None:
            _score_1_1 = next(
                (s for s in _top_scores if s.get("score") == "1-1"), None
            )
            if _score_1_1 is not None:
                _p_1_1_raw = _score_1_1.get("prob_pct", _score_1_1.get("prob"))
        _p_1_1 = float(_p_1_1_raw) if _p_1_1_raw is not None else None
        if _p_1_1 is None:
            logger.warning(
                "[Cross-market] BTTS Yes + Under 2.5 detected but P(1-1) is unavailable; "
                "skipping forced flip"
            )
        elif _p_1_1 < 8.0:
            logger.info(
                f"[Cross-market] BTTS Yes + Under 2.5 detected, P(1-1)={_p_1_1:.1f}%"
            )
            # Flip weaker pick to resolve conflict.
            # Audit kelas-2: perbandingan |edge| hanya sah bila KEDUA edge diukur vs
            # pasar riil; campur riil-vs-baseline (atau salah satu 0 pasca-zeroing)
            # = degenerate. Fallback: flip pick ber-conviction (model%) lebih lemah
            # — deterministik & edge-free.
            _cmp_edge_valid = (_btts_has_real_odds and _ou_has_real_odds) or _EDGE_NOODDS_LEGACY
            _btts_weaker = (
                abs(edge_btts) <= abs(edge_ou) if _cmp_edge_valid
                else model_pct_btts <= best_ou_model_pct
            )
            if _btts_weaker:
                # BTTS candidate lebih lemah → jangan flip Yes menjadi No.
                # Konflik BTTS Yes + Under 2.5 ketika P(1-1) rendah adalah alasan
                # untuk abstain, bukan bukti P(No) bertambah. Arah/probabilitas
                # tetap konsisten dengan ``effective_p_yes`` dan market ini tidak
                # boleh menjadi Best Bet ataupun value bet.
                if "cross_market" not in _btts_gate_reasons:
                    _btts_gate_reasons.append("cross_market")
                _btts_is_gated = True
                _btts_primary_gate_reason = _btts_primary_gate_reason or "cross_market"
                conf_btts = 0.52
                result_btts.update({
                    "confidence": conf_btts,
                    "gated": True,
                    "gate_reason": _btts_primary_gate_reason,
                    "gate_reasons": list(_btts_gate_reasons),
                })
                result_btts["reasoning"] = result_btts["reasoning"] + (
                    f" [cross→NoBet: BTTS Yes+Under2.5, P(1-1)={_p_1_1:.1f}%<8%; "
                    f"direction=Yes P(Yes)={model_pct_btts:.1f}% preserved]"
                )
                logger.info(
                    f"[Cross-market] BTTS No Bet (direction=Yes P(Yes)={model_pct_btts:.1f}%, "
                    f"P(1-1)={_p_1_1:.1f}%)"
                )
            else:
                # O/U edge lebih lemah → flip Under 2.5 → Over 2.5
                # FIX audit #2 (2026-07-03): dulu edge pakai best_ou_model_pct yang MASIH
                # P(Under) + implied hardcoded _TYPICAL_IMPLIED_OVER → sign error
                # (P(U2.5)=58% → edge +3% padahal P(O2.5)=42% vs implied riil = −13%)
                # → phantom edge bisa lolos min-conv gate & jadi BB. Kini: model_pct
                # dikomplemen ke arah baru, implied via ladder (_ou_implied_pct),
                # edge floor di-recheck, result dict disinkronkan.
                ou_dir = "Over"
                # Blowout gate dievaluasi saat arah masih Under (blok gate di
                # atas). Arah final adalah Over → gate Under-only tak berlaku
                # lagi. Flag basi akan hard-exclude pick Over dari best_bet
                # padahal rasionya dihitung untuk sisi Under.
                if _ou_blowout_gated:
                    _ou_blowout_gated = False
                    logger.info(
                        "[Cross-market] blowout gate (Under-only) di-reset "
                        "setelah flip Under→Over"
                    )
                best_ou_model_pct = (ou_probability(poisson_data.get("total_distribution"), "Over", float(best_ou_line)) * 100.0 if ou_probability_policy == "canonical" and not _ou_canonical_error else 100.0 - best_ou_model_pct)
                implied_ou, _ou_implied_real, _ou_implied_src = _ou_implied_pct(
                    float(best_ou_line), "Over")
                _ou_has_real_odds = _ou_implied_real
                # Anchor yang sama dgn jalur utama: kalau tidak, jalur pasca-flip
                # memakai edge MENTAH sementara jalur utama memakai edge ter-anchor →
                # satu pick bisa lolos floor di sini tapi tidak di sana.
                _ou_anchor_below_half = False
                if _OU_MARKET_ANCHOR_LAMBDA_CFG < 1.0 and _ou_has_real_odds:
                    best_ou_model_pct, _ou_anchor_below_half = _anchor_ou_probability(
                        best_ou_model_pct, implied_ou, _ou_rule_trace)
                edge_ou = round(best_ou_model_pct - implied_ou, 1)
                # Audit kelas-2: aturan zeroing + floor yang sama dgn jalur utama —
                # realness bisa berubah pasca-flip (key implied_over vs implied_under).
                _tag_after_flip = _ou_build_noodds_tag(_ou_implied_src, _ou_has_real_odds)
                if _tag_after_flip:
                    edge_ou = 0.0
                # Edge dibangun ULANG untuk arah Over → peredam era Under tak lagi
                # berlaku atas angka ini, jadi raw = edge dan daftar dikosongkan.
                edge_ou_raw = edge_ou
                _ou_edge_dampeners = []
                # Tag di `result_ou["reasoning"]` dibangun SEBELUM flip → bisa BASI
                # (sumber/realness milik arah Under). Sinkronkan SEKARANG, sebelum
                # sufiks [cross→Over] ditempel di bawah — kalau tidak, baris hasil
                # flip melaporkan sumber implied arah LAMA sambil menampilkan angka
                # arah BARU, persis kelas "alat ukur yang berbohong" yang bikin
                # `src=` ini ditambahkan.
                if _tag_after_flip != _ou_noodds_tag:
                    result_ou["reasoning"] = (
                        result_ou["reasoning"].replace(_ou_noodds_tag, _tag_after_flip)
                        if _ou_noodds_tag
                        else result_ou["reasoning"] + _tag_after_flip
                    )
                    _ou_noodds_tag = _tag_after_flip
                result_ou["implied_source"] = _ou_implied_src
                _ou_execution = _ou_execution_contract("Over")
                if _EDGE_NOODDS_LEGACY:
                    _ou_edge_floor = _OU_EDGE_FLOOR_CFG if _ou_has_any_odds else 0.0
                else:
                    _ou_edge_floor = _OU_EDGE_FLOOR_CFG if _ou_has_real_odds else -999.0
                # Re-evaluasi floor terhadap edge Over yang BARU dibangun. Flag
                # pra-flip milik arah Under — membawanya basi berarti pick Over
                # ber-edge positif tetap ter-BB-exclude. Konvensi conf sama dgn
                # jalur utama: ter-floor → 0.52 (floor menang atas cap Cross-6
                # 0.55), lolos floor → 0.55 (cap kontradiksi cross-market).
                # `_gate_reason_ou` ikut di-reset supaya alasan gate pra-flip
                # (arah Under) tak menandai pick final Over.
                _ou_edge_floored = False
                _gate_reason_ou = None
                if edge_ou < _ou_edge_floor or _ou_anchor_below_half:
                    _ou_edge_floored = True
                    _ou_anchor_gate = (
                        _ou_anchor_below_half and edge_ou >= _ou_edge_floor
                    )
                    if _ou_anchor_gate:
                        _gate_reason_ou = (
                            f"OU-MarketAnchor: anchored model_pct {best_ou_model_pct:.1f}% < 50% "
                            f"(λ={_OU_MARKET_ANCHOR_LAMBDA_CFG:.2f})"
                        )
                    else:
                        _gate_reason_ou = (
                            f"OU-EdgeFloor: edge {edge_ou:+.1f}% < floor {_ou_edge_floor:+.1f}% "
                            f"(no genuine edge)"
                        )
                    conf_ou = 0.52
                    logger.info(
                        f"[OU-EdgeFloor] post-flip: Over {best_ou_line} edge={edge_ou:+.1f}% "
                        f"< floor={_ou_edge_floor:+.1f}%"
                        + (" (anchor: pct<50%)" if _ou_anchor_below_half else "")
                        + " → conf 0.52, excluded from best_bet"
                    )
                else:
                    conf_ou = 0.55
                # Rekam flip di rule_trace — sebelum ini jalur cross-market tak
                # pernah tercatat, sehingga replay/audit tak bisa membedakan pick
                # Over hasil flip dari pick Over asli. `result_ou["rule_trace"]`
                # menunjuk list yang sama, jadi append ini ikut terpersist.
                _ou_rule_trace.append({
                    "rule": "cross_market",
                    "flip": "Under→Over",
                    "direction": ou_dir,
                    "line": best_ou_line,
                    "p_1_1_pct": _p_1_1,
                })
                result_ou.update({
                    "prediction": "Over",
                    "rule_trace": _ou_rule_trace,
                    "confidence": conf_ou,
                    "model_pct": best_ou_model_pct,
                    "edge": edge_ou,
                    "edge_raw": edge_ou_raw,
                    "edge_dampeners": list(_ou_edge_dampeners),
                    "edge_floored": _ou_edge_floored,
                    **_ou_execution,
                    "reasoning": result_ou["reasoning"] + (
                        f" [cross→Over: BTTS Yes+Under2.5, P(1-1)={_p_1_1:.1f}%<8%; "
                        f"model={best_ou_model_pct:.1f}% vs implied={implied_ou:.1f}% "
                        f"→ edge={edge_ou:+.1f}%]"
                    ),
                })
                logger.info(
                    f"[Cross-market] O/U Under→Over (edge_ou={edge_ou:+.1f}% < edge_btts={edge_btts:+.1f}%,"
                    f" P(1-1)={_p_1_1:.1f}%)"
                )
        else:
            # P(1-1) ≥ 8%: valid tapi narrow — cap confidence kedua market
            logger.info(
                f"[Cross-market] BTTS Yes + Under 2.5 detected, P(1-1)={_p_1_1:.1f}%"
            )
            _cross_market_narrow_capped = True
            conf_btts = min(conf_btts, 0.57)
            conf_ou = min(conf_ou, 0.57)
            result_btts["confidence"] = conf_btts
            result_ou["confidence"] = conf_ou
            logger.info(
                f"[Cross-market] BTTS Yes+Under2.5: P(1-1)={_p_1_1:.1f}%≥8% → confs capped 0.57"
            )

    # ── SDM Phase 1: Compute L* (fair spread) from Poisson matrix ──────────────
    # L* = handicap line where P(Home covers L) = 50% (interpolated from ah_table).
    # L* < 0 → Home stronger; L* > 0 → Away stronger.
    # Phase 1: log only — tidak mengubah behaviour AH selection.
    # Tujuan: validasi apakah L* lebih sering benar daripada LLM direction.
    _sdm_L_star: float | None = None
    _sdm_direction: str | None = None
    try:
        _ah_lines_sorted = sorted(ah_table.items(), key=lambda x: float(x[0]))
        for _i in range(len(_ah_lines_sorted) - 1):
            _l1, _p1 = float(_ah_lines_sorted[_i][0]), float(_ah_lines_sorted[_i][1])
            _l2, _p2 = float(_ah_lines_sorted[_i + 1][0]), float(_ah_lines_sorted[_i + 1][1])
            if _p1 <= 50.0 <= _p2 and _l2 > _l1 and _p2 > _p1:
                # P(Home covers L) meningkat seiring L naik (-2.75→+2.75)
                # Crossover: cari L di mana P naik dari < 50% ke > 50%
                _sdm_L_star = _l1 + (50.0 - _p1) / (_p2 - _p1) * (_l2 - _l1)
                _sdm_direction = "Home" if _sdm_L_star < 0 else ("Away" if _sdm_L_star > 0 else "Draw")
                break
    except Exception:
        pass

    # NT_AH_GATES_OFF (env, default off): matikan gate AH NT yang terbukti membuang
    # pemenang (audit leak-free n=45: gated AH menang 76%, realized +19.5pp). Mematikan
    # AH-FwB-disagree (toss-up skip) + AH-NT-2 (<62%). NT-scoped, runtime-settable.
    from backend.core.config import _NT_COMPETITIONS as _NT_COMP_AHOFF
    _nt_ah_off = ((match_league in _NT_COMP_AHOFF)
                  and os.environ.get("NT_AH_GATES_OFF", "").lower() in ("1", "true", "yes"))

    # AH direction follows the model margin. A small advantage is uncertainty,
    # not evidence that the opposing team offers value. Exact-line quoting and
    # economic/structural gates below decide whether this analysis is executable.
    if ah_direction_policy not in (AH_DIRECTION_POLICY, "legacy_underdog_diagnostic"):
        raise ValueError("UNKNOWN_AH_DIRECTION_POLICY")
    if ah_direction_policy == "legacy_underdog_diagnostic" and not legacy_diagnostic_authorized:
        raise ValueError("AH_LEGACY_DIAGNOSTIC_NOT_AUTHORIZED")
    _raw_ah_margin = poisson_data.get("expected_margin")
    try:
        _exp_margin = float(_raw_ah_margin)
    except (TypeError, ValueError):
        _exp_margin = float("nan")
    _ah_direction_available = math.isfinite(_exp_margin) and _exp_margin != 0.0
    if not math.isfinite(_exp_margin):
        _exp_margin = 0.0  # numeric carrier only; final hard gate below
    _abs_margin = abs(_exp_margin)
    if ah_direction_policy == "legacy_underdog_diagnostic" and _abs_margin < 0.50:
        ah_side = "Away" if _exp_margin >= 0 else "Home"
        is_ah_fav = False
    else:
        ah_side = "Home" if _exp_margin >= 0 else "Away"
        is_ah_fav = True
    logger.info(
        "[AH-Direction] policy=%s margin=%+.3f side=%s available=%s; exact quote and gates required",
        ah_direction_policy, _exp_margin, ah_side, _ah_direction_available,
    )

    # ── Framework B-AH: LLM as AH direction modulator ──────────────────────
    # LLM 1x2 direction = 60.9% vs Poisson 56.4% (backtest 1228 match).
    # AH direction is correlated with 1x2 → LLM info useful for AH too.
    # AGREE → conf boost. DISAGREE + strong conviction + consistent → flip direction.
    _margin_ah_side = ah_side
    _margin_is_fav = is_ah_fav
    _llm_ah_valid = turn1_ah_side in ("Home", "Away")
    _llm_ah_agree = _llm_ah_valid and turn1_ah_side == ah_side
    _llm_ah_disagree = _llm_ah_valid and turn1_ah_side != ah_side
    _ah_flipped = False
    _ah_agree_tag = "AGREE" if _llm_ah_agree else ("DISAGREE" if _llm_ah_disagree else "LLM_OFF")

    if _llm_ah_disagree:
        # Arah LLM-AH ≠ arah margin. Keputusan FINAL dibuat DOWNSTREAM oleh routing
        # data-driven per-bucket edge (~line 1962, backtest 100-match):
        #   edge <3% → trust margin; 3-5% → toss-up skip; 5-8% → FLIP ke LLM
        #   (margin 24%/LLM 76%); ≥8% → toss-up skip. Di sini cukup catat divergensi.
        # (Blok SHADOW-FLIP lama "(disabled) pending ≥30 shadow samples" DIHAPUS —
        # orphaned: tak ada kolektor sampel & sudah digantikan routing edge-bucket
        # yang ENABLED. Lihat memory project_nt_xconf_divergence_gate.)
        logger.info(
            f"[AH-FwB] DISAGREE: LLM_ah={turn1_ah_side} vs margin={_margin_ah_side} "
            f"(ah_conv={turn1_ah_conv or 'unknown'}, verdict_conv={_llm_conviction}) "
            "→ routing per edge-bucket (downstream)"
        )
    elif _llm_ah_agree:
        logger.info(
            f"[AH-FwB] LLM+Margin AGREE: {ah_side} "
            f"(ah_conv={turn1_ah_conv or 'unknown'}, verdict_conv={_llm_conviction})"
        )
    else:
        logger.info(f"[AH-FwB] LLM AH side not available → margin only")

    # ── SDM: Log L* vs margin-based direction ──────────────────────────────
    if _sdm_L_star is not None:
        # Bandingkan HAL YANG SAMA. `_sdm_direction` = siapa yang LEBIH KUAT
        # menurut L* (L*<0 → Home). Pembandingnya harus arah-kekuatan versi
        # margin, BUKAN `ah_side`: `ah_side` adalah sisi yang DITARUHI, dan
        # cabang draw-safety (`|margin| < 0.5`) SENGAJA memilih underdog.
        # (2026-09-07: cabang itu kini hanya hidup di arm diagnostik
        # `legacy_underdog_diagnostic`; di arm produksi `ah_side` selalu SAMA
        # dengan `_margin_dir`. Pemisahan ini TETAP dipertahankan — memakai
        # `ah_side` di sini akan kembali salah begitu ada jalur mana pun yang
        # membuat sisi taruhan menyimpang dari arah kekuatan, dan itu justru
        # jalur yang paling perlu terbaca di metrik shadow.)
        # Versi lama menyamakan keduanya → setiap kali draw-safety fire, SDM
        # melapor CONFLICT walau L* dan margin sebenarnya SEPAKAT. Terukur
        # 2026-08-02 (match 23565): `L*=-0.436` dan `margin=+0.451` dua-duanya
        # menunjuk Home, tapi tercetak `CONFLICT` — dan barisnya kontradiktif di
        # permukaan (`Margin_dir=Away (margin=+0.451)`).
        # Ini metrik SHADOW yang tujuannya "validasi apakah L* lebih sering benar
        # daripada arah LLM" (lihat komentar Phase 1 di atas) → salah hitung di
        # sini membuat evaluasinya tak bisa dipakai sama sekali.
        _margin_dir = ("Home" if _exp_margin > 0
                       else ("Away" if _exp_margin < 0 else "Draw"))
        _sdm_agree = (_sdm_direction == _margin_dir)
        _sdm_tag = "AGREE" if _sdm_agree else "CONFLICT"
        logger.info(
            f"[SDM] {home_team} vs {away_team} | "
            f"L*={_sdm_L_star:+.3f} → SDM_dir={_sdm_direction} | "
            f"Margin_dir={_margin_dir} (margin={_exp_margin:+.3f}) | {_sdm_tag}"
            # Sisi taruhan tetap dicetak, tapi TERPISAH dan berlabel jelas —
            # tanpa ini, membaca ulang log lama akan mengira keduanya sinonim.
            f" | AH_bet_side={ah_side}"
        )
    else:
        logger.info("[SDM] L* computation failed (no 50% crossover in ah_table)")

    # Build candidate lines: (line_key, model_pct) for ah_side
    ah_candidates: list[tuple[str, float]] = []
    if is_ah_fav:
        for lk in ("-0.25", "-0.50", "-0.75", "-1.00", "-1.25", "-1.50", "-1.75", "-2.00", "-2.25", "-2.50", "-2.75"):
            if ah_side == "Home":
                pct = ah_table.get(lk)
                if pct is not None:
                    ah_candidates.append((lk, float(pct)))
            else:
                # Away favorite: P(Away covers -X) ≈ 100% - P(Home covers +X)
                try:
                    mirror = f"+{abs(float(lk)):.2f}"
                    mirror_pct = ah_table.get(mirror)
                    if mirror_pct is not None:
                        ah_candidates.append((lk, round(100.0 - float(mirror_pct), 1)))
                except (ValueError, TypeError):
                    pass
    else:
        for lk in ("+0.25", "+0.50", "+0.75", "+1.00", "+1.25", "+1.50", "+1.75", "+2.00", "+2.25", "+2.50", "+2.75"):
            if ah_side == "Home":
                pct = ah_table.get(lk)
                if pct is not None:
                    ah_candidates.append((lk, float(pct)))
            else:
                # Away underdog: P(Away covers +X) ≈ 100% - P(Home covers -X)
                try:
                    mirror = f"-{abs(float(lk)):.2f}"
                    mirror_pct = ah_table.get(mirror)
                    if mirror_pct is not None:
                        ah_candidates.append((lk, round(100.0 - float(mirror_pct), 1)))
                except (ValueError, TypeError):
                    pass
    # Hard cap: max line -0.75 (backtest liga domestik: -1.00+ win rate 0-33%).
    # EXCEPTION: NT extreme mismatch (λ_ratio ≥ 2.5) → relax ke 2.75.
    # Di NT WC/qualifier, tim dominan bisa menang 4-6 goal; -1.5 sampai -2.75 valid
    # (Germany -2.25 vs Curacao, Brazil -1.75 vs Haiti, dll). Backtest liga tidak
    # merepresentasikan cross-confed extreme gap.
    _lam_min_ah = max(0.01, min(lam_home, lam_away))
    _lam_max_ah = max(lam_home, lam_away)
    _lam_ratio_ah = _lam_max_ah / _lam_min_ah
    from backend.core.config import _NT_COMPETITIONS as _NT_AH_COMP
    _is_nt_extreme_mismatch = (
        match_league in _NT_AH_COMP
        and is_ah_fav
        and _lam_ratio_ah >= 2.5
    )
    if _is_nt_extreme_mismatch:
        _ah_depth_cap = 2.75
        logger.info(
            f"[AH-DepthCap] NT extreme mismatch λ_ratio={_lam_ratio_ah:.2f} ≥ 2.5 "
            f"→ depth cap relaxed 0.75→2.75 (allow deeper lines for blowout scenarios)"
        )
    else:
        _ah_depth_cap = 0.50 if _ah_flipped else 0.75
    ah_candidates = [(lk, pct) for lk, pct in ah_candidates if abs(float(lk)) <= _ah_depth_cap]
    logger.info(f"[PySelect] AH candidates after -{_ah_depth_cap} cap: {[(lk, round(pct,1)) for lk, pct in ah_candidates]}")
    spreads_odds = (market_odds or {}).get("spreads", {})
    _spreads_lines_ah = (market_odds or {}).get("spreads_lines") or []
    # A ladder existing is not enough to make a selection executable: every AH
    # line is its own contract.  This flag is set only after the final selected
    # line is resolved through the exact-quote contract below.
    _ah_has_real_odds = False

    def _ah_quote_at(line_str: str, side: str) -> dict:
        return resolve_ah_quote(side, line_str, spreads_odds, _spreads_lines_ah)

    def _ah_implied_at(line_str: str, side: str) -> float | None:
        """Implied% only when the selected AH contract has an exact quote."""
        quote = _ah_quote_at(line_str, side)
        if not quote["executable"]:
            return None
        return round(float(quote["implied_prob"]) * 100, 1)

    def _snap_ah_to_quoted(line_str: str, side: str) -> dict:
        """Bind target AH only to a quoted contract inside the active policy cap.

        The return always includes a diagnostic status.  This lets production
        distinguish a missing market quote from a quote that exists but is
        prohibited by the depth/sign policy.

        `model_pct` DIHITUNG ULANG untuk garis hasil snap lewat
        `select_target_matched_exact_ah` — mewarisi pct garis target akan
        melaporkan probabilitas kontrak yang BERBEDA dari yang dipasang, kelas
        kesalahan yang sama dengan bug form-blend BTTS (gate memutus pakai satu
        angka, laporan pakai angka lain).

        Sisi dan tanda handicap tidak pernah berubah: the target-matched
        selector filters to `side`, applies `_ah_depth_cap`, and rejects 0.00
        or the opposite handicap sign as a fallback.
        """
        # Jaris ±0.50 TIDAK pernah dikuotasi 1xBet: ladder G2 = whole/half (±1, ±1.5,
        # …) TANPA ±0.5, dan G2854 = quarter (±0.25/±0.75/…) juga tanpa ±0.5
        # (terverifikasi live). Target ±0.50 therefore hanya bisa jatuh ke ±0.25.
        # Ditandai kerana penanda ini → baru bisa diukur (bukan tersirat).
        #
        # Catatan terkait (dari banner lama, kini komentar): `P` pada garis 0
        # DIHILANGKAN 1xBet — garis nol TETAP sah; `._ladder()` membacanya via
        # `.get("P", 0)`, jadi menyaring None akan MENGHAPUS garis 0 yang sah.
        _half = abs(abs(float(line_str)) - 0.5) < 1e-9

        def _snap_resp(candidate, status, rejection=None):
            return {
                "candidate": candidate,
                "status": status,
                "policy_rejections": dict(rejection or {}),
                "target_half_ball_unquotable": _half,
            }
        if _AH_SNAP_LEGACY:
            return _snap_resp(None, "LEGACY_DISABLED")
        _md = poisson_data.get("margin_distribution") or {}
        if not _md or not (_spreads_lines_ah or spreads_odds):
            return _snap_resp(None, "NO_QUOTES" if not (_spreads_lines_ah or spreads_odds) else "MARGIN_DISTRIBUTION_MISSING")
        try:
            _sel = select_target_matched_exact_ah(
                _md, market_odds, side=side,
                target_line=float(line_str), for_production=True,
                max_abs_line=_ah_depth_cap,
                require_target_sign=True,
                require_shallower_fallback=True,
            )
        except (TypeError, ValueError):
            return _snap_resp(None, "INVALID_TARGET")
        _cand = _sel.get("best_candidate")
        if not _cand:
            return _snap_resp(None, str(_sel.get("selection_status") or "NO_EXACT_SIDE_QUOTE"), _sel.get("policy_rejections"))
        # SATUAN: modul memakai fraksi 0-1, produksi memakai poin persen.
        # `_cand["edge"]` di modul adalah EV/odds — BUKAN padanan `edge_ah`;
        # edge produksi tetap dihitung `pct − implied` di pemanggil.
        # Normalisasi −0.0 → 0.0 SEBELUM format: `f"{-0.0:+.2f}"` menghasilkan
        # "-0.00", garis yang tak pernah ada di `ah_table` (kuncinya "+0.00") dan
        # tampil sebagai "Away -0.00" di UI. Sisi Away pada garis level selalu
        # menghasilkan −0.0 karena mirror `-home_line`.
        _ln = float(_cand["line"]) or 0.0
        return _snap_resp(
            (f"{_ln:+.2f}", round(float(_cand["model_probability"]) * 100, 1)),
            str(_sel.get("selection_status") or "FALLBACK_QUOTED"),
        )

    # Placeholder sebelum selected line diketahui.  It must never escape as an
    # AH market price: the final result below is bound to an exact quote only.
    implied_ah: float | None = None
    # Pick: pilih line dengan model_pct terdekat ke target 62%.
    # Rationale: implied_ah dari spreads_odds hanya satu nilai (bukan per-line),
    # jadi edge-based selection menjadi bias ke shallowest. Target 62% memberikan
    # conviction nyata tanpa trivial (terlalu shallow) atau terlalu dalam.
    # _MIN_PCT: minimum conviction — di bawah ini tidak layak dipilih.
    _AH_TARGET_PCT = 62.0
    _AH_MIN_PCT    = 55.0
    _AH_LINE_MIN_PROB: dict[str, float] = {
        "-0.25": 53.0,
        "-0.50": 56.0,
        "-0.75": 60.0,
        "+0.25": 53.0,
        "+0.50": 53.0,
        "+0.75": 53.0,
    }
    best_ah_line = "-0.25" if is_ah_fav else "+0.25"
    best_ah_pct  = 52.0
    _valid_ah = [
        (lk, pct) for lk, pct in ah_candidates
        if pct >= _AH_LINE_MIN_PROB.get(lk, _AH_MIN_PCT)
    ]
    if _valid_ah:
        # ── Margin/L*-guided line depth (primary selector) ────────────────────
        # L* = fair spread from Poisson; |exp_margin| = fallback depth target.
        # Pick line closest to target depth. RBF type bonus as tiebreaker.
        _target_depth = abs(_sdm_L_star) if _sdm_L_star is not None else abs(_exp_margin)
        _depth_src = f"L*={_sdm_L_star:+.3f}" if _sdm_L_star is not None else f"margin={_exp_margin:+.3f}"
        # Fix 2 REVERTED: both broad (pd≥22%) dan restrictive (LLM=Draw only) versions
        # menyebabkan regression di mid-tier leagues (Bundesliga 65%→53%, 2.Bundesliga 64%→48%).
        # Line selection asli via L*/margin sudah optimal — trust itu.
        best_ah_line, best_ah_pct = min(
            _valid_ah,
            key=lambda x: (abs(abs(float(x[0])) - _target_depth), -_ah_eff_pct(x[0], x[1]))
        )
        logger.info(
            f"[AH-Select] line={best_ah_line} pct={best_ah_pct:.1f}% "
            f"(target_depth={_target_depth:.3f} from {_depth_src}, "
            f"valid={len(_valid_ah)} candidates)"
        )
    elif ah_candidates:
        # Semua di bawah 55% — ambil yang tertinggi dengan RBF tiebreak
        best_ah_line, best_ah_pct = max(ah_candidates, key=lambda x: _ah_eff_pct(x[0], x[1]))
        _eff_val = _ah_eff_pct(best_ah_line, best_ah_pct)
        if abs(_eff_val - best_ah_pct) > 0.01:
            logger.info(
                f"[PySelect] AH RBF type bonus: {best_ah_line} "
                f"eff={_eff_val:.2f}% raw={best_ah_pct:.1f}%"
            )
    # ── NT Extreme Mismatch: edge-preference override ────────────────────────────
    # L*-target memilih line berdasarkan depth (~62% eff pct), bukan edge langsung.
    # Di NT extreme mismatch, L* sering target -2.0+ yang edge-nya negatif (pasar
    # agresif di deep lines), tapi shallow line (-0.75) mungkin punya positive edge
    # (pasar belum fully price "short" handicap untuk heavy NT favorite).
    # Fix: jika L*-target line punya edge di bawah edge_floor, scan semua kandidat
    # untuk line dengan edge terbaik. Brazil-Haiti: -0.75 edge+4.4% > -2.00 edge-4.5%.
    if _is_nt_extreme_mismatch and ah_candidates:
        _floor_for_override = _OU_EDGE_FLOOR_CFG  # 1.5%
        _best_edge_line = best_ah_line
        _best_edge_pct = best_ah_pct
        _best_edge_val = -999.0
        for _lk, _pc in ah_candidates:
            _imp_cand = _ah_implied_at(_lk, ah_side)
            if _imp_cand is None:
                continue
            _edge_cand = _pc - _imp_cand
            if _edge_cand > _best_edge_val:
                _best_edge_val = _edge_cand
                _best_edge_line = _lk
                _best_edge_pct = _pc
        # Hanya override jika kandidat terbaik punya genuine edge DAN lebih baik dari pick L*
        if _best_edge_val >= _floor_for_override and _best_edge_line != best_ah_line:
            _old_sel = best_ah_line
            best_ah_line = _best_edge_line
            best_ah_pct = _best_edge_pct
            logger.info(
                f"[NT-AH-BestEdge] Override L*-target {_old_sel} → {best_ah_line} "
                f"(edge={_best_edge_val:+.1f}% ≥ floor {_floor_for_override}% — "
                f"deep line edge negatif, shallow line lebih baik)"
            )

    # Apply caps
    # NT extreme mismatch: skip momentum surge cap — underdog NT team form dari
    # kompetisi lokal tidak relevan vs UEFA/CONMEBOL top team di WC.
    _away_surge = (away_off_mom or 0) > 15 and (away_def_mom or 0) > 15
    _home_surge = (home_off_mom or 0) > 15 and (home_def_mom or 0) > 15
    if _away_surge and ah_side == "Home" and not _is_nt_extreme_mismatch:
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("-0.75")
                if _cap_p is not None: best_ah_pct = float(_cap_p)
                logger.info(f"[PySelect] AH Home capped at -0.75 (Away momentum surge)")
        except (ValueError, TypeError):
            pass
    if _home_surge and ah_side == "Away" and not _is_nt_extreme_mismatch:
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("+0.75")
                if _cap_p is not None: best_ah_pct = round(100.0 - float(_cap_p), 1)
                logger.info(f"[PySelect] AH Away capped at -0.75 (Home momentum surge)")
        except (ValueError, TypeError):
            pass
    # ── Fix 1: M.I.A. (Missing In Attack) — Strategy 2 dari The Football Formula ──
    # Jika striker/forward utama home favourite absen, bookmaker tidak adjust odds.
    # Handicap terlalu besar untuk tim yang kehilangan sumber gol → cap ke -0.75 max.
    def _has_missing_striker(lineup: dict | None) -> bool:
        if not lineup:
            return False
        for p in (lineup.get("missing_players") or []):
            pos = (p.get("position") or "").upper().strip()
            if pos.startswith("F") or pos in ("ST", "CF", "SS", "ATT", "FW"):
                return True
        return False

    if ah_side == "Home" and is_ah_fav and _has_missing_striker(home_lineup):
        try:
            if float(best_ah_line) < -0.75:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("-0.75")
                if _cap_p is not None:
                    best_ah_pct = float(_cap_p)
                logger.info("[PySelect] M.I.A.: Home striker missing → AH capped at -0.75")
        except (ValueError, TypeError):
            pass
    if ah_side == "Away" and is_ah_fav and _has_missing_striker(away_lineup):
        try:
            if float(best_ah_line) < -0.75:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("+0.75")
                if _cap_p is not None:
                    best_ah_pct = round(100.0 - float(_cap_p), 1)
                logger.info("[PySelect] M.I.A.: Away striker missing → AH capped at -0.75")
        except (ValueError, TypeError):
            pass

    # ── Margin-aware confidence scaling (replaces draw gate) ────────────────
    # Small model margins retain the existing uncertainty caps; no side flip.
    # Bind price and edge to the exact final line.  A nearby/main-line quote is
    # only market context, never the price of this selected AH contract.
    # Snap ke kuotasi eksak TERDEKAT sebelum mengikat harga (2026-08-09). Garis
    # final baru pasti di titik ini — sesudah seleksi L*/target-depth dan sesudah
    # penyesuaian surge/missing-striker.
    _ah_target_line = best_ah_line
    _ah_snapped_from = None
    _snap = _snap_ah_to_quoted(best_ah_line, ah_side)
    _snap_candidate = _snap.get("candidate")
    _ah_snap_status = str(_snap.get("status") or "NO_EXACT_SIDE_QUOTE")
    _ah_snap_policy_rejections = dict(_snap.get("policy_rejections") or {})
    if _snap_candidate is not None and _snap_candidate[0] != best_ah_line:
        _ah_snapped_from = best_ah_line
        best_ah_line, best_ah_pct = _snap_candidate
        logger.info(
            "[AH-Snap] %s %s → %s (garis target tak dikuotasi; pct dihitung ulang → %.1f%%)",
            ah_side, _ah_snapped_from, best_ah_line, best_ah_pct,
        )
    _ah_quote = _ah_quote_at(best_ah_line, ah_side)
    _ah_has_real_odds = bool(_ah_quote["executable"])
    # Suppress (tak ada kontrak yang bisa dipasang → jangan rekomendasikan apa pun)
    # SUDAH ditangani jalur yang ada: `if not _ah_has_real_odds` di blok BB
    # hard-exclusion menambahkan `asian_handicap` ke `_BB_HARD_EXCLUDED`, mengunci
    # conf ke 0.52, dan mengisi `_gate_reason_ah`; tag `[AH-MISSING_EXACT_QUOTE]` /
    # `[AH-NO_AH_QUOTES]` juga sudah ditulis ke reasoning. Sengaja TIDAK ditambah
    # flag/tag baru di sini — itu akan jadi salinan kedua dari keadaan yang sama.
    # Yang berubah pasca-snap hanyalah MAKNANYA: "tak executable" kini berarti
    # sudah dicoba di-snap dan tetap tak ada kuotasi di sisi ini.
    _ah_execution_status = "EXECUTABLE" if _ah_has_real_odds else (
        "MISSING_ALLOWED_EXACT_QUOTE"
        if _ah_snap_status == "NO_ALLOWED_QUOTE"
        else ("MISSING_EXACT_QUOTE" if (spreads_odds or _spreads_lines_ah) else "NO_AH_QUOTES")
    )
    # Telemetri cakupan ladder (per match). Berapa lini terkuotasi, apakah ladder
    # punya quarter (.25/.75) dan ±0.5 — 1xBet TIDAK menawarkan ±0.5 (terverifikasi
    # live) dan quarter tersedia per-fixture (G2854), jadi cakupan ini menentukan
    # apakah target AH bisa dieksekusi sama sekali.
    _ah_ladder = sorted({round(float(q.get("line", 0) or 0), 2) for q in _spreads_lines_ah})
    _ah_ladder_coverage = {
        "lines": len(_ah_ladder),
        "quarter_lines": sum(
            1 for x in _ah_ladder
            if abs(abs(x) % 1 - 0.25) < 1e-9 or abs(abs(x) % 1 - 0.75) < 1e-9
        ),
        "half_ball_0p5_lines": sum(1 for x in _ah_ladder if abs(abs(x) - 0.5) < 1e-9),
        "whole_lines": sum(
            1 for x in _ah_ladder if abs(x) > 1e-9 and abs(abs(x) % 1) < 1e-9
        ),
        "lines_list": _ah_ladder[:14],
    }
    _ah_target_half_ball = bool((_snap or {}).get("target_half_ball_unquotable"))
    if _ah_ladder:
        logger.info(
            "[AH-Ladder] lines=%s quarter=%s ＋0.5=%s%s",
            len(_ah_ladder),
            _ah_ladder_coverage["quarter_lines"],
            _ah_ladder_coverage["half_ball_0p5_lines"],
            (f" | target {best_ah_line} TIDAK dikuotasi 1xBet (half-ball)" if _ah_target_half_ball else ""),
        )
    if _ah_has_real_odds:
        implied_ah = round(float(_ah_quote["implied_prob"]) * 100, 1)
        edge_ah = round(best_ah_pct - implied_ah, 1)
    else:
        implied_ah = None
        # `edge_ah` internal TETAP 0.0, bukan None: ada 12 titik pembanding
        # numerik hilir (`edge_ah < 0`, `5.0 <= edge_ah <= 8.0`, `edge_ah >= 3.5`,
        # …) yang akan melempar TypeError. Yang DILAPORKAN (`result_ah["edge"]`)
        # tetap None = tak diketahui; `_ah_suppressed` yang membawa maknanya.
        edge_ah = 0.0
        logger.info(
            "[AH-ExactQuote] selected %s %s has no exact quote; edge disabled%s",
            ah_side,
            best_ah_line,
            "" if _AH_SNAP_LEGACY else " (sesudah snap → sisi ini tak dikuotasi sama sekali)",
        )
    conf_ah = _calibrate_confidence(best_ah_pct, edge=edge_ah, market="asian_handicap")
    _ah_coinflip_abstained = False
    if _AH_COINFLIP_ABSTAIN_MARGIN > 0 and _abs_margin < _AH_COINFLIP_ABSTAIN_MARGIN:
        _ah_coinflip_abstained = True
        conf_ah = 0.52
        _gate_reason_ah = (
            f"AH-Coinflip-Abstain: |margin|={_abs_margin:.3f} < {_AH_COINFLIP_ABSTAIN_MARGIN}"
        )
        logger.info(
            f"[AH-Coinflip-Abstain] |margin|={_abs_margin:.3f} < {_AH_COINFLIP_ABSTAIN_MARGIN} "
            f"→ conf 0.52, abstain dari AH (arm)"
        )
    elif edge_ah < 0:
        conf_ah = min(conf_ah, 0.52)
        _gate_reason_ah = f"AH edge negatif vs pasar ({edge_ah:+.1f}%)"

    if _abs_margin < 0.10:
        # Near coin-flip — max uncertainty
        if conf_ah > 0.57:
            _old_conf = conf_ah
            conf_ah = 0.57
            logger.info(
                f"[AH-Margin] |margin|={_abs_margin:.3f}<0.10 → "
                f"cap conf {_old_conf:.2f}→0.57 (near coin-flip)"
            )
    elif _abs_margin >= 0.50 and conf_ah < 0.70:
        # Strong margin — boost confidence
        _old_conf = conf_ah
        conf_ah = min(conf_ah + 0.02, 0.70)
        logger.info(
            f"[AH-Margin] |margin|={_abs_margin:.3f}≥0.50 → "
            f"boost conf {_old_conf:.2f}→{conf_ah:.2f}"
        )

    # Framework B-AH: only an AGREE confidence boost may influence production.
    # The former DISAGREE flip/skip routing was fitted on tiny, pre-v2 edge
    # buckets (n=5/10/21/12) and is now quarantined as forward evidence.  In
    # particular, it must not mutate side, line, confidence, or Best Bet before
    # it is revalidated with the effective-cover metric.
    _ah_disagree_skip = False
    _fwb_policy_shadow: dict | None = None
    _fwb_base_selection = {
        "side": ah_side,
        "line": best_ah_line,
        "target_line": _ah_target_line,
        "was_snapped": bool(_ah_snapped_from),
        "model_pct": round(best_ah_pct, 1),
        "model_probability": round(best_ah_pct / 100.0, 8),
        "implied_pct": round(implied_ah, 1) if implied_ah is not None else None,
        "edge": round(edge_ah, 1) if _ah_has_real_odds else None,
        "edge_unit": "percentage_points",
        "confidence": conf_ah,
        "entry_odds": _ah_quote["raw_odds"] if _ah_has_real_odds else None,
        "quote_source": _ah_quote["source"],
        "execution_status": _ah_execution_status,
    }

    def _fwb_counterfactual(
        *,
        side: str,
        target_line: str,
        model_pct: float,
        confidence: float,
        action: str,
        reason: str,
        bucket: str,
    ) -> dict:
        """Build the former FwB contract without mutating production state."""
        selected_line = target_line
        selected_pct = float(model_pct)
        snapped = False
        snapped_from = None
        snap = _snap_ah_to_quoted(selected_line, side)
        snap_candidate = snap.get("candidate")
        snap_status = str(snap.get("status") or "NO_EXACT_SIDE_QUOTE")
        snap_rejections = dict(snap.get("policy_rejections") or {})
        if snap_candidate is not None and snap_candidate[0] != selected_line:
            snapped_from = selected_line
            selected_line, selected_pct = snap_candidate
            snapped = True
        quote = _ah_quote_at(selected_line, side)
        executable = bool(quote["executable"])
        implied = round(float(quote["implied_prob"]) * 100, 1) if executable else None
        return {
            "side": side,
            "line": selected_line,
            "target_line": target_line,
            "was_snapped": snapped,
            "snapped_from": snapped_from,
            "model_pct": round(selected_pct, 1),
            "model_probability": round(selected_pct / 100.0, 8),
            "implied_pct": implied,
            "edge": round(selected_pct - implied, 1) if implied is not None else None,
            "edge_unit": "percentage_points",
            "confidence": confidence,
            "entry_odds": quote["raw_odds"] if executable else None,
            "quote_source": quote["source"],
            "execution_status": "EXECUTABLE" if executable else (
                "MISSING_ALLOWED_EXACT_QUOTE"
                if snap_status == "NO_ALLOWED_QUOTE"
                else ("MISSING_EXACT_QUOTE" if (spreads_odds or _spreads_lines_ah) else "NO_AH_QUOTES")
            ),
            "depth_cap": _ah_depth_cap,
            "snap_status": snap_status,
            "snap_policy_rejections": snap_rejections,
            "snap_fallback_used": snapped,
            "gated": action == "SKIP",
            "fwb_action": action,
            "fwb_reason": reason,
            "fwb_bucket": bucket,
            "fwb_base_selection": _fwb_base_selection,
        }

    # Case 2: a generic Home/Away Turn-1 statement cannot price or modify an
    # AH line. Exact candidate-bound assessment is shadow-only elsewhere.
    if _llm_ah_agree:
        _old_conf_ah = conf_ah
        _agree_boost = {"strong": 0.04, "moderate": 0.02, "lean": 0.01}.get(turn1_ah_conv, 0.02)
        logger.info("[AH-FwB] generic agree is SHADOW only; exact candidate required")
    elif _llm_ah_disagree and turn1_ah_conv == "lean":
        # Lean DISAGREE = LLM low conviction → jangan flip, jangan skip, trust margin as-is
        logger.info(
            f"[AH-FwB] DISAGREE but conviction=lean → treat as LLM_OFF, trust margin direction"
        )
    elif _llm_ah_disagree and not _ah_flipped:
        # Reconstruct the retired routing exactly enough to study it.  It is a
        # shadow *decision*, not a production intervention.
        if 5.0 <= edge_ah <= 8.0 and _llm_ah_valid:
            _llm_side = turn1_ah_side
            # CAVEAT (2026-09-07): `_margin_is_fav` selalu True di arm produksi
            # sejak `model_margin_direction_v1`, jadi counterfactual ini SELALU
            # merekam kontrak LLM di garis +0.25 — bentuk taruhan yang kebijakan
            # sekarang tak akan pernah pilih. Shadow-nya tak menyentuh produksi,
            # tapi datanya jadi salah-spesifikasi: ia menjawab "seandainya flip ke
            # underdog LLM", bukan "seandainya flip ke sisi LLM sebagai favorit".
            # Membetulkannya = keputusan tersendiri (mengubah apa yang direkam),
            # jadi dicatat di sini alih-alih diubah diam-diam.
            _llm_is_fav = not _margin_is_fav
            _flip_line_key = "-0.25" if _llm_is_fav else "+0.25"
            if _llm_side == "Home":
                _flip_pct = ah_table.get(_flip_line_key)
            else:
                _mirror_key = _flip_line_key.replace("-", "X").replace("+", "-").replace("X", "+")
                _mirror = ah_table.get(_mirror_key)
                _flip_pct = round(100.0 - float(_mirror), 1) if _mirror is not None else None
            if _flip_pct is not None:
                _fwb_policy_shadow = _fwb_counterfactual(
                    side=_llm_side,
                    target_line=_flip_line_key,
                    model_pct=float(_flip_pct),
                    confidence=0.60,
                    action="FLIP",
                    reason="LLM_MARGIN_DISAGREE_EDGE_5_TO_8",
                    bucket="EDGE_5_TO_8",
                )
                logger.info(
                    "[AH-FwB] shadow FLIP: margin=%s → LLM=%s | line=%s (production unchanged)",
                    _margin_ah_side, _llm_side, _fwb_policy_shadow["line"],
                )
            else:
                _fwb_policy_shadow = _fwb_counterfactual(
                    side=ah_side,
                    target_line=best_ah_line,
                    model_pct=best_ah_pct,
                    confidence=0.52,
                    action="SKIP",
                    reason="LLM_SIDE_LINE_UNAVAILABLE",
                    bucket="EDGE_5_TO_8",
                )
                logger.info(
                    "[AH-FwB] shadow SKIP: LLM-side shallow line unavailable (production unchanged)"
                )
        elif 3.0 <= edge_ah < 5.0 and not _nt_ah_off:
            _fwb_policy_shadow = _fwb_counterfactual(
                side=ah_side,
                target_line=best_ah_line,
                model_pct=best_ah_pct,
                confidence=0.52,
                action="SKIP",
                reason="LLM_MARGIN_DISAGREE_EDGE_3_TO_5",
                bucket="EDGE_3_TO_5",
            )
            logger.info(
                "[AH-FwB] shadow SKIP: disagree edge 3-5%% (production unchanged)"
            )
        elif edge_ah > 8.0 and not _nt_ah_off:
            _fwb_policy_shadow = _fwb_counterfactual(
                side=ah_side,
                target_line=best_ah_line,
                model_pct=best_ah_pct,
                confidence=0.52,
                action="SKIP",
                reason="LLM_MARGIN_DISAGREE_EDGE_AT_LEAST_8",
                bucket="EDGE_AT_LEAST_8",
            )
            logger.info(
                "[AH-FwB] shadow SKIP: disagree edge >=8%% (production unchanged)"
            )
        elif _nt_ah_off and (3.0 <= edge_ah < 5.0 or edge_ah > 8.0):
            logger.info(f"[AH-FwB] DISAGREE skip DIMATIKAN (NT_AH_GATES_OFF) — AH dipertahankan")
        else:
            # edge < 3%: margin 80% correct di sample ini → trust margin, no penalty
            logger.info(
                f"[AH-FwB] DISAGREE edge <3%: margin 80% correct per data → no penalty"
            )

    # Backtest fix: AH quarter-ball (±0.25/±0.75) di conf=0.76 = 33% (1/3).
    # Terjadi saat model sangat yakin tapi bookmaker pasang quarter-ball → konflik signal.
    # Cap AH quarter-ball di 0.70 (conf=0.65 = 80%, conf=0.70 = 75% — tetap solid).
    _ah_frac = round(abs(float(best_ah_line)) % 1, 2) if best_ah_line else None
    if _ah_frac in (0.25, 0.75) and conf_ah > 0.70:
        conf_ah = 0.70
        logger.info(
            f"[PySelect] AH quarter-ball conf cap 0.70: line={best_ah_line} frac={_ah_frac} "
            f"(backtest: quarter-ball conf=0.76 = 33% accuracy)"
        )
    # Fav -0.25 skepticism: shallow fav line with thin probability is risky.
    # Needs outright win for full win; <55% model_pct = too thin margin.
    # Skip kalau FLIP: model_pct dari Poisson tidak reliable saat LLM override direction.
    if is_ah_fav and best_ah_line == "-0.25" and best_ah_pct < 55.0 and not _ah_flipped:
        conf_ah = min(conf_ah, 0.57)
        logger.info(
            f"[AH-Gate] {ah_side} AH -0.25 gate: pct={best_ah_pct:.1f}% < 55% → conf capped 0.57"
        )
    # Tang & Lin (2023): bookmaker AH line kecil (|H| < 1.0) → match seimbang,
    # draw time ≈ 50% waktu, kedua tim setara → uncertainty tinggi, cap confidence.
    # Gunakan bookmaker line (bukan model line) sebagai ukuran keseimbangan match.
    _bk_ah_line = spreads_odds.get("line") if spreads_odds else None
    if _bk_ah_line is not None:
        try:
            _abs_bk_line = abs(float(_bk_ah_line))
            if _abs_bk_line < 1.0:
                conf_ah = min(conf_ah, 0.65)
                logger.info(
                    f"[PySelect] AH balanced-match cap: bookmaker line={_bk_ah_line} "
                    f"|H|={_abs_bk_line:.2f}<1.0 (Tang & Lin 2023) → conf capped 0.65"
                )
        except (ValueError, TypeError):
            pass
    # ── AH confidence tier gate ──────────────────────────────────────────────
    # Backtest 27 match: MED tier (0.57-0.62) = 38%, LOW (<0.57) = 69%, HIGH (≥0.63) = 100%.
    # 30-match Championship re-cal: AH conf=0.52 dengan edge ≥ 5% menang 82% — tier
    # collapse terlalu agresif, mematikan sinyal genuine. Carve-out: pertahankan conf
    # jika edge ≥ 5.0% AND model_pct ≥ 58% (genuine-edge signal, bukan floor noise).
    if conf_ah < 0.63 and not _ah_disagree_skip and not _ah_flipped:
        _old_conf_ah = conf_ah
        # Tier 1 relax: carve-out threshold edge 5.0→3.5, elite 8.0→6.0. Alasan: dengan
        # GPT-4o-mini, DISAGREE rate 45% menyebabkan 30% BB-None di backtest 100-match.
        # Banyak DISAGREE dengan edge 4-5% justru valid signal. Loosening memulihkan pool.
        # Phase 1 patch: skip carve-out kalau DISAGREE routing sudah eksplisit skip BB
        # atau sudah FLIP (flip set conf=0.60 eksplisit, jangan diclobber).
        if edge_ah >= 3.5 and best_ah_pct >= 58.0:
            # Genuine edge — preserve conf at a mid tier (0.60 if edge ≥ 6%, else 0.58)
            conf_ah = 0.60 if edge_ah >= 6.0 else 0.58
            logger.info(
                f"[AH-Gate] genuine-edge carve-out: edge={edge_ah:+.1f}% pct={best_ah_pct:.1f}% "
                f"→ conf {_old_conf_ah:.3f}→{conf_ah:.2f} (not collapsed)"
            )
        else:
            conf_ah = 0.52
            _gate_reason_ah = _gate_reason_ah or (
                f"AH-Gate: tier MED/LOW collapsed (edge {edge_ah:+.1f}%/pct {best_ah_pct:.1f}% di bawah carve-out)"
            )
            logger.info(
                f"[AH-Gate] MED/LOW tier collapsed: {_old_conf_ah:.3f}→0.52 "
                f"(edge={edge_ah:+.1f}% pct={best_ah_pct:.1f}% below carve-out threshold)"
            )
    # ── 2. Bundesliga high-edge AH fav guard (evidence-based, OOS analysis) ──────
    # Pattern dari logs/backtest_tier1_oos.json (n=25 2. Bundesliga OOS):
    #   - AH BB AGREE di 2. Bundesliga drop 69% (IS) → 47% (OOS)
    #   - AH BB edge ≥12%: 0/3 = 0% (vs IS 1/2=50%, sample kecil tapi pattern kuat)
    #   - 7/11 BB loss = AH Home fav deep line (-0.50/-0.75) edge tinggi → draws/upsets
    # Hipotesis: 2. Bundesliga competitive parity → Poisson overconfident di large fav.
    # Wheatcroft 2020: liga dengan quality-differential rendah suffers Poisson bias.
    # Guard konservatif (precision > recall):
    #   - edge ≥12% + fav line (negative) → hard-exclude AH dari BB pool
    #   - edge 10-12% + line depth ≥0.50 + AGREE → cap conf 0.58 (biar O/U menang BB pool)
    # Tidak apply ke FLIP (post-flip berbeda context) atau DISAGREE (DISAGREE 70% OOS solid).
    _ah_2b_hard_skip = False  # dipakai di _BB_HARD_EXCLUDED init nanti
    _ah_pl_hard_skip = False  # PL: hard-exclude AH dari BB pool (AH 46% market vs EU HDP 78%)
    if (match_league == "2. Bundesliga"
        and is_ah_fav
        and _llm_ah_agree
        and not _ah_flipped):
        try:
            _line_depth = abs(float(best_ah_line))
        except (ValueError, TypeError):
            _line_depth = 0.0
        if edge_ah >= 12.0:
            _old = conf_ah
            conf_ah = 0.52
            _ah_2b_hard_skip = True
            _gate_reason_ah = f"AH-Gate-2B: 2.Bundesliga high-edge fav ({edge_ah:+.1f}%≥12%, OOS 0/3)"
            logger.info(
                f"[AH-Gate-2B] 2.Bundesliga high-edge hard-exclude: edge={edge_ah:+.1f}%≥12% + fav "
                f"→ conf {_old:.3f}→0.52, BB exclude (OOS pattern: edge ≥12% = 0/3)"
            )
        elif edge_ah >= 10.0 and _line_depth >= 0.50:
            if conf_ah > 0.58:
                _old = conf_ah
                conf_ah = 0.58
                logger.info(
                    f"[AH-Gate-2B] 2.Bundesliga deep-fav cap: edge={edge_ah:+.1f}% line={best_ah_line} "
                    f"→ conf {_old:.3f}→0.58 (parity bias)"
                )

    # ── Premier League AH market hard-deprioritize ────────────────────────────
    # Empirik (backtest_pl_focused, n=112):
    #   AH market acc:    51/112 = 46% (CI [37%-55%]) — di BAWAH coin flip!
    #   AH BB:            20/40  = 50% (drag down BB)
    #   EU HDP market:    87/112 = 78% (CI [69%-84%]) — strongest of all leagues
    #   O/U market:       77/112 = 69%
    # Pattern: PL AH market sharpest (Big-6 -1.5/-2 lines priced perfectly,
    # Big-6 1-goal upsets disable cover). EU HDP +1 / O/U dominate edge.
    # Strategy: hard-exclude AH dari PL BB pool kecuali ULTRA-high conviction
    # (conf >= 0.68 AND edge >= 10%) — sangat jarang trigger.
    if match_league == "Premier League":
        if not (conf_ah >= 0.68 and edge_ah >= 10.0):
            _ah_pl_hard_skip = True
            logger.info(
                f"[AH-Gate-PL] PL AH hard-exclude: conf={conf_ah:.2f} edge={edge_ah:+.1f}% "
                f"(market AH 46%, EU HDP 78% — force BB ke EU/O-U)"
            )

    _ah_flip_note = ""
    _ah_quote_tag = "" if _ah_has_real_odds else f" [AH-{_ah_execution_status}]"
    _ah_price_reason = (
        f"model={best_ah_pct:.1f}% vs implied={implied_ah:.1f}% → edge={edge_ah:+.1f}%"
        if _ah_has_real_odds
        else f"model={best_ah_pct:.1f}% vs exact quote unavailable → edge=unknown"
    )
    # EV settlement pada exact quote — metrik ekonomi UTAMA (unit return per stake,
    # settlement-aware). Berbeda dari `edge` kartu (poin persen vs referensi tanpa
    # margin): yang satu menghargai kontrak di harga 1xBet, yang lain tidak.
    _ah_settlement_ev = None
    if _ah_has_real_odds:
        try:
            from backend.core.prediction.ah_margin_surface import (
                settlement_probabilities, _expected_profit,
            )
            _ah_probs = settlement_probabilities(
                poisson_data.get("margin_distribution") or {}, ah_side, float(best_ah_line)
            )
            _ah_settlement_ev = round(_expected_profit(_ah_probs, float(_ah_quote["raw_odds"])), 4)
        except Exception:
            _ah_settlement_ev = None

    result_ah = {
        "direction_policy_version": ah_direction_policy,
        "direction_available": _ah_direction_available,
        "coinflip_abstained": _ah_coinflip_abstained,
        "side": ah_side, "line": best_ah_line, "confidence": conf_ah,
        "target_line": _ah_target_line,
        "was_snapped": bool(_ah_snapped_from),
        "selector_arm": _AH_LEGACY_SELECTOR_ARM if _AH_SNAP_LEGACY else _AH_SELECTOR_ARM,
        "edge_metric": "effective_cover_pp",
        "edge_unit": "percentage_points",
        "model_pct": round(best_ah_pct, 1),
        "implied_pct": round(implied_ah, 1) if implied_ah is not None else None,
        "edge": round(edge_ah, 1) if _ah_has_real_odds else None,
        # Metrik ekonomi eksplisit (audit 2026-09-29 item #2).
        "settlement_ev": _ah_settlement_ev,
        "settlement_ev_unit": "unit_return_per_stake",
        "settlement_ev_metric": "exact_quote_granular_settlement_v1",
        "entry_odds": _ah_quote["raw_odds"] if _ah_has_real_odds else None,
        "quote_source": _ah_quote["source"],
        "execution_status": _ah_execution_status,
        "depth_cap": _ah_depth_cap,
        "ladder_coverage": _ah_ladder_coverage,
        "target_half_ball_unquotable": _ah_target_half_ball,
        "snap_status": _ah_snap_status,
        "snap_policy_rejections": _ah_snap_policy_rejections,
        "snap_fallback_used": bool(
            _ah_snapped_from
            and abs(float(best_ah_line)) < abs(float(_ah_snapped_from))
        ),
        "fwb_policy_shadow": _fwb_policy_shadow,
        "reasoning": (
            f"margin={_exp_margin:+.3f}; side={ah_side} line={best_ah_line} "
            f"{_ah_price_reason} [{_ah_agree_tag}]{_ah_flip_note}{_ah_quote_tag}"
        ),
    }

    # ── SC Composite Features → AH conf adjustments (CAI for underdog, TCI for fav) ──
    # FIX audit #5 (2026-07-03): dulu boost menulis HANYA ke result_ah["confidence"],
    # TIDAK ke variabel conf_ah — padahal semua hilir (data-poor/early-season/NT cap,
    # HA-penalty, snapshot market_confs → BB scoring) baca conf_ah → boost tak pernah
    # memengaruhi seleksi BB & di-clobber diam-diam oleh cap pertama yang assign
    # result_ah["confidence"] = conf_ah (dua sumber kebenaran). Kini boost ke conf_ah
    # lalu mirror ke result — pola sama dgn boost SPT BTTS (yang dari awal benar).
    from backend.core.math.sc_features import cai_ah_underdog_boost, tci_ah_fav_boost
    _ah_side_features = home_sc_features if ah_side == "Home" else away_sc_features
    if _ah_side_features:
        if not is_ah_fav:
            # Underdog AH — boost conf if team has high counter-attack index
            _cai_boost = cai_ah_underdog_boost(_ah_side_features.get("cai"))
            if _cai_boost > 0:
                _old = conf_ah
                conf_ah = min(conf_ah + _cai_boost, 0.70)
                result_ah["confidence"] = conf_ah
                logger.info(f"[SC-CAI] {ah_side} underdog CAI={_ah_side_features['cai']} → conf {_old:.3f}→{conf_ah:.3f}")
        else:
            # Favourite AH — boost conf if team has high territorial control
            _tci_boost = tci_ah_fav_boost(_ah_side_features.get("tci"))
            if _tci_boost > 0:
                _old = conf_ah
                conf_ah = min(conf_ah + _tci_boost, 0.70)
                result_ah["confidence"] = conf_ah
                logger.info(f"[SC-TCI] {ah_side} fav TCI={_ah_side_features['tci']} → conf {_old:.3f}→{conf_ah:.3f}")

    # ── EU Handicap ──
    # EU side always follows poisson_fav (statistical favorite), independent of AH.
    # Historis: AH Draw-flip dulu membalik ke underdog untuk proteksi seri, dan EU
    # sengaja TIDAK ikut karena punya logika kedalaman garis sendiri. Sejak
    # `model_margin_direction_v1` (2026-09-07) AH pun mengikuti arah kekuatan, jadi
    # keduanya praktis selalu menunjuk sisi yang sama — tapi tetap dipisah, karena
    # yang membuat keduanya sama sekarang adalah KEBIJAKAN, bukan sambungan kode.
    # Cleanup dead-code (moderate audit, 2026-07-04): `is_eu_fav` dulu didefinisikan
    # sebagai `eu_side == poisson_fav` — TAUTOLOGI (eu_side literally di-assign dari
    # poisson_fav sebaris di atas) → selalu True → semua cabang "underdog EU" di
    # bawah (eu_candidates=[-1] only, fallback +1) tak pernah tereksekusi. Dihapus
    # sesuai desain yang memang didokumentasikan di komentar atas (EU SELALU sisi
    # favorit statistik) — bukan behavior change, cuma menghapus cabang mati.
    eu_side = poisson_fav
    # Baseline implied generik — SELALU 50 dan berstatus NON-REAL (audit kelas-2).
    # Dua cabang lama dihapus (kedua-duanya, bukan salah satu):
    #  - `spreads_odds` = spreads_lines[0] = garis TERDALAM ladder → replika persis
    #    bug AH pra-fix-2026-06-13: home fav → implied ~21% → EU 0 edge +49 phantom
    #    (terverifikasi eksekusi di riset kelas-2, state spreads-only).
    #  - `h2h` = implied menang-OUTRIGHT → salah arah utk garis −1/−2 (butuh
    #    P(menang ≥2/≥3), bukan P(menang)); legacy garis 0 memakai resolver
    #    kontrak exact 1X2.
    # (Nilai konstantanya kini `eu_anchor.IMPLIED_EU_BASE`.)
    _dc_odds = (market_odds or {}).get("double_chance") or {}

    # ── Market-anchored implied per garis EU (fix: edge fiktif vs konstanta) ──
    # Padanan pasar riil per garis (semua sudah diparse dari Sofascore):
    #   EU +1 ↔ Double Chance (Home→1X, Away→X2)  [menang∪seri]
    #   EU  0 ↔ 1X2 menang outright (h2h implied, sudah Shin-devig; draw = LOSS)
    #   EU −1 ↔ AH −1.5 (menang ≥2)   EU −2 ↔ AH −2.5 (menang ≥3)
    # Tanpa anchor riil, edge(+1) dihitung vs konstanta 63/58 sementara
    # P(menang∪seri) favorit ≈ 75-80% → edge fiktif +15pp → "+1 untuk favorit"
    # selalu menang seleksi. Dengan anchor, perbandingan antar garis jadi fair.
    # Actionability wajib lewat resolver kontrak bersama.  Estimasi hasil
    # interpolasi/komplemen boleh dipakai sebagai konteks analisis, tetapi bukan
    # harga taruhan dan tidak boleh menghasilkan edge/value-bet.
    def _eu_quote_fn(side: str, n: int) -> dict:
        return resolve_eu_quote(side, n, market_odds)

    def _eu_pct_fn(side: str, n: int) -> float | None:
        """P(side covers EU line at level n.
        n=-1: EU +1 (win OR draw, DNB)  → eu_table["+1.0"] / 100-eu_table["+0.0"]
        n= 0: EU  0 (win outright)      → eu_table["+0.0"] / pa
        n= 1: EU -1 (win by 2+)         → eu_table["-1.0"] / 1-eu_table["+1.5"]
        n= 2: EU -2 (win by 3+)         → eu_table["-2.0"] / 1-eu_table["+2.5"]
        """
        if side == "Home":
            if n == -1:
                val = eu_table.get("+1.0")   # P(h+1 > a) = P(h ≥ a) = ph+pd
                return float(val) if val is not None else None
            key = "+0.0" if n == 0 else f"{-n:+.1f}"
            val = eu_table.get(key)
            return float(val) if val is not None else None
        else:  # Away
            if n == -1:
                # P(away wins OR draws) = pa+pd = 1 - P(h > a) = 100 - eu_table["+0.0"]
                val = eu_table.get("+0.0")
                return round(100.0 - float(val), 1) if val is not None else None
            if n == 0:
                return round(pa, 1)
            # Away n≥1: use the equivalent half-line on the Home side.
            # For integer score differences, 1-P(Home +(n+.5) wins) is exactly
            # P(Away wins by n+1+).  The former +{n+1} lookup made Away -2
            # request +3.0 even though both Poisson tables stop at +2.5.
            mirror_key = f"+{n + 0.5:.1f}"
            val = eu_table.get(mirror_key)
            return round(100.0 - float(val), 1) if val is not None else None

    # Selection strategy berdasarkan RBF + sumber EU HDP:
    # EU selalu sisi favorit statistik (eu_side = poisson_fav, lihat atas) → minus
    # lines: EU 0 (outright), EU -1 (win by 2+), EU -2 (win by 3+).
    # Close match or Away favorite: unlock EU +1 (-1 candidate) for draw protection.
    # Research: EU Away 0 = 41.6%, EU +1 = 71-74%. Close matches benefit from +1.
    # Garis 0 di-retire (lihat _EU_LINE0_LEGACY). Floor 0.0 untuk n=0 dulu
    # menjadikannya CATCH-ALL yang selalu lolos → itu sebab garis 0 mendominasi
    # 54% baris EU historis.
    _EU_MIN_PCT = {-1: 55.0, 1: 45.0, 2: 35.0}
    if _EU_LINE0_LEGACY:
        _EU_MIN_PCT[0] = 0.0
    best_eu_n       = 1   # default: -1 line (EU selalu favorit statistik)
    best_eu_pct_val = 50.0
    best_eu_edge_val = -999.0

    _pside_eu = ph if eu_side == "Home" else pa
    _eu_close_match = (pd_ > 22.0 or _pside_eu < 55.0)
    _eu_away_fav = (eu_side == "Away")  # Away 0 = 41.6%

    # Garis 0 hanya kandidat di arm legacy (EU_LINE0_LEGACY=1). Di arm baru EU
    # murni handicap: +1 (menang∪seri), −1 (menang ≥2), −2 (menang ≥3).
    if _eu_close_match or _eu_away_fav:
        eu_candidates = [-1, 0, 1, 2] if _EU_LINE0_LEGACY else [-1, 1, 2]
    else:
        # Favorit kuat & match tak ketat: +1 dulu di-lock (dianggap terlalu aman).
        # Di arm baru, mengunci +1 SEKALIGUS menghapus 0 akan menyisakan hanya
        # −1/−2 yang ber-floor tinggi (45/35%) → kalau dua-duanya gagal, fallback
        # di bawah yang menangani (→ +1). Itu disengaja: lebih baik jatuh ke garis
        # aman daripada memaksa garis dalam ber-probabilitas rendah.
        eu_candidates = [0, 1, 2] if _EU_LINE0_LEGACY else [1, 2]

    _eu_cands: list[tuple[int, float, dict]] = []  # (n, model_pct, quote contract)
    for n in eu_candidates:
        pct_n = _eu_pct_fn(eu_side, n)
        if pct_n is None:
            continue
        min_pct = _EU_MIN_PCT.get(n, 0.0)
        if pct_n < min_pct:
            logger.info(
                f"[PySelect] EU n={n} rejected: pct={pct_n:.1f}% < floor={min_pct:.0f}%"
            )
            continue
        # EU 0 extra gate: draw-prone match → draw = full loss, avoid EU 0.
        # UNREACHABLE di arm baru (n=0 bukan kandidat) — dipertahankan utk arm
        # EU_LINE0_LEGACY=1. Jangan dihapus tanpa ikut menghapus killswitch.
        if n == 0:
            _pside = ph if eu_side == "Home" else pa
            if pd_ > 20.0 or _pside < 55.0:
                logger.info(
                    f"[PySelect] EU 0 blocked: {'pd='+str(round(pd_,1))+'%>20%' if pd_ > 20.0 else ''}"
                    f"{'/' if pd_ > 20.0 and _pside < 55.0 else ''}"
                    f"{'P(side)='+str(round(_pside,1))+'%<55%' if _pside < 55.0 else ''}"
                    f" → skip to EU -1"
                )
                continue
        _quote_n = _eu_quote_fn(eu_side, n)
        _analysis_imp = _quote_n.get("analysis_implied_prob")
        _analysis_text = f"{float(_analysis_imp) * 100:.1f}%" if _analysis_imp is not None else "n/a"
        _edge_text = (
            f"{pct_n - float(_quote_n['implied_prob']) * 100:+.1f}%"
            if _quote_n.get("executable") else "n/a"
        )
        logger.debug(
            f"[PySelect] EU n={n}: pct={pct_n:.1f}% implied={_analysis_text}"
            f"[{_quote_n['source']}] edge={_edge_text} status={_quote_n['status']}"
        )
        _eu_cands.append((n, pct_n, _quote_n))

    # Ada quote kontrak persis → pilih edge tertinggi hanya di antara quote itu.
    # Tanpa quote executable, line tetap boleh tampil sebagai analysis-only dengan
    # target probabilitas; estimasi interpolasi tidak boleh menyamar sebagai edge.
    if _eu_cands:
        _eu_exec_cands = [c for c in _eu_cands if c[2].get("executable")]
        if _eu_exec_cands:
            _eu_pick = max(
                _eu_exec_cands,
                key=lambda c: c[1] - float(c[2]["implied_prob"]) * 100,
            )
        else:
            _eu_pick = min(_eu_cands, key=lambda c: abs(c[1] - 62.0))
            logger.info(
                f"[PySelect] EU no-exact-quote → pct-target: n={_eu_pick[0]} "
                f"pct={_eu_pick[1]:.1f}% (|pct−62| min di antara {len(_eu_cands)} kandidat)"
            )
        best_eu_n = _eu_pick[0]
        best_eu_pct_val = _eu_pick[1]
        best_eu_edge_val = (
            _eu_pick[1] - float(_eu_pick[2]["implied_prob"]) * 100
            if _eu_pick[2].get("executable") else 0.0
        )

    # Fallback: nothing passed gates
    # Favorit: coba -1 dulu, tapi hanya jika P(win by 2+) >= 35%.
    # Jika < 35% (match terlalu ketat) → fallback ke garis AMAN.
    if best_eu_edge_val == -999.0:
        # EU selalu sisi favorit statistik → fallback favorit saja (cabang underdog
        # dulu dead-code, dihapus — lihat catatan `is_eu_fav` cleanup di atas).
        pct_minus1 = _eu_pct_fn(eu_side, 1)
        _pct_m1 = pct_minus1 if pct_minus1 is not None else 0.0
        if _pct_m1 >= 35.0:
            # P(win by 2+) cukup → gunakan EU -1
            best_eu_n = 1
            best_eu_pct_val = _pct_m1
            _fallback_quote = _eu_quote_fn(eu_side, 1)
            best_eu_edge_val = (
                best_eu_pct_val - float(_fallback_quote["implied_prob"]) * 100
                if _fallback_quote.get("executable") else 0.0
            )
            logger.info(f"[PySelect] EU fav fallback to -1: pct={best_eu_pct_val:.1f}%")
        elif _EU_LINE0_LEGACY:
            # Arm legacy: garis 0 (outright win) sebagai catch-all seperti dulu.
            pct_0 = _eu_pct_fn(eu_side, 0)
            _pside = ph if eu_side == "Home" else pa
            best_eu_n = 0
            best_eu_pct_val = pct_0 if pct_0 is not None else round(_pside, 1)
            _fallback_quote = _eu_quote_fn(eu_side, 0)
            best_eu_edge_val = (
                best_eu_pct_val - float(_fallback_quote["implied_prob"]) * 100
                if _fallback_quote.get("executable") else 0.0
            )
            logger.info(
                f"[PySelect] EU fav fallback to 0 (outright, LEGACY): "
                f"P(win by 2+)={_pct_m1:.1f}% < 35% → EU 0 pct={best_eu_pct_val:.1f}%"
            )
        else:
            # Arm baru: garis 0 di-retire → catch-all pindah ke +1 (menang∪seri).
            # Dipilih +1 karena (a) SELALU terdefinisi — `_eu_pct_fn(side, -1)` cuma
            # butuh eu_table["+1.0"]/["+0.0"] yang selalu ada, jadi tak bisa
            # menghasilkan baris kosong dan kontrak 6 market tetap utuh; (b) garis
            # paling aman saat model tak yakin (dan hit-rate empirisnya tertinggi:
            # Home +1 72,4% n=623, Away +1 65,1% n=977 — angka LEAKED, dipakai hanya
            # utk memilih di antara garis, bukan sebagai klaim EV). Risiko yang
            # disadari: +1 bisa over-select → conf tinggi tapi odds rendah; yang
            # menahannya gate MinOdds (_MIN_PICK_ODDS 1.30), dan gate itu memang
            # HIDUP utk +1 karena `_pick_raw_odds` pakai kunci double_chance yang
            # benar (beda dari EU-0 yang gate-nya mati — lihat FIX B2).
            pct_p1 = _eu_pct_fn(eu_side, -1)
            _pside = ph if eu_side == "Home" else pa
            best_eu_n = -1
            best_eu_pct_val = pct_p1 if pct_p1 is not None else round(_pside + pd_, 1)
            _fallback_quote = _eu_quote_fn(eu_side, -1)
            best_eu_edge_val = (
                best_eu_pct_val - float(_fallback_quote["implied_prob"]) * 100
                if _fallback_quote.get("executable") else 0.0
            )
            logger.info(
                f"[PySelect] EU fav fallback to +1 (menang∪seri): "
                f"P(win by 2+)={_pct_m1:.1f}% < 35% → EU +1 pct={best_eu_pct_val:.1f}%"
            )

    if best_eu_n == -1:
        best_eu_line_fmt = "+1"
    elif best_eu_n == 0:
        best_eu_line_fmt = "0"
    else:
        best_eu_line_fmt = f"-{best_eu_n}"

    eu_quote = _eu_quote_fn(eu_side, best_eu_n)
    _eu_imp_src = str(eu_quote["source"])
    _analysis_implied_eu = eu_quote.get("analysis_implied_prob")
    implied_eu = float(_analysis_implied_eu) * 100 if _analysis_implied_eu is not None else None
    _eu_has_exact_quote = bool(eu_quote.get("executable"))
    _eu_noodds_tag = ""
    if not _eu_has_exact_quote:
        _eu_noodds_tag = f" [EU-{eu_quote['status']}: exact equivalent quote unavailable]"
        best_eu_edge_val = 0.0
    edge_eu = round(best_eu_edge_val, 1)
    conf_eu    = _calibrate_confidence(best_eu_pct_val, edge=edge_eu, market="eu_handicap")
    if not _eu_has_exact_quote:
        conf_eu = min(conf_eu, 0.52)
        _gate_reason_eu = f"EU-{eu_quote['status']}: exact equivalent quote unavailable"
    elif edge_eu < 0:
        conf_eu = min(conf_eu, 0.52)
        _gate_reason_eu = f"EU edge negatif vs pasar ({edge_eu:+.1f}%)"
    # EU Away 0 historically underperforms (41.6% accuracy; korpus penuh kini 48,0%
    # n=754). UNREACHABLE di arm baru (garis 0 di-retire) — dipertahankan utk arm
    # EU_LINE0_LEGACY=1.
    if eu_side == "Away" and best_eu_n == 0:
        conf_eu = min(conf_eu, 0.55)
        logger.info("[PySelect] EU Away 0 cap: conf ≤ 0.55 (historical 41.6% accuracy)")

    # ── EU±1 push-trap detection (informational + soft conf nudge) ────────────
    # EU evaluator treats post-handicap draw as LOSS. Concrete trap: pick "Home +1"
    # → if AWAY wins by exactly 1, post-handicap is a draw → LOSS. AH+1 would
    # PUSH (refund) on same outcome.
    # Empirical (2166 historical EU±1 picks): 380/649 = 58.6% of all EU±1 losses
    # are exact-margin-1 events. AH+1 alternative is structurally superior on
    # those losses (push refund instead of full loss).
    # IMPORTANT: trap_prob does NOT correlate with accuracy (high trap_prob bucket
    # 26-30% has BEST acc 80.2%). Threshold-based confidence penalty would kill
    # winning picks, so we DO NOT penalize edge or confidence here.
    # We only annotate the prediction so the user can manually substitute AH+1
    # in their bookmaker if push protection is preferred.
    _eu_push_trap_note = ""
    if best_eu_n == -1:  # EU line is "+1"
        _trap_prob = _eu_push_trap_probability(
            poisson_data.get("margin_distribution"), eu_side, lam_home, lam_away
        )
        # Soft confidence nudge (5%) at high trap_prob ≥ 0.25 — gives BB competition
        # a small advantage to non-trap alternatives without killing EU+1 wins.
        # Threshold 0.25 chosen above the worst-acc bucket (18-22%) to avoid
        # penalizing the actually-bad picks. This is intentionally conservative.
        if _trap_prob >= 0.25:
            _old_conf_eu = conf_eu
            conf_eu = round(conf_eu * 0.95, 4)
            logger.info(
                f"[EU-PushTrap] {eu_side} +1: P(margin=1 against)={_trap_prob*100:.1f}% "
                f"≥ 25% → soft conf nudge {_old_conf_eu:.3f}→{conf_eu:.3f} (5%)"
            )
        _eu_push_trap_note = (
            f" [PUSH-RISK={_trap_prob*100:.0f}% — AH+1 alternative recovers this on push]"
        )
        logger.info(
            f"[EU-PushTrap] {eu_side} +1: trap_prob={_trap_prob*100:.1f}% "
            f"(P(margin=1 against pick)) — historical: 58.6% of EU±1 losses are "
            f"exact-margin-1 events → AH+1 would push (refund) instead of lose"
        )

    _eu_implied_text = f"{implied_eu:.1f}%" if implied_eu is not None else "n/a"
    result_eu = {
        "side": eu_side,
        "line": best_eu_line_fmt,
        "model_pct": round(best_eu_pct_val, 1),
        "implied_pct": round(implied_eu, 1) if _eu_has_exact_quote and implied_eu is not None else None,
        "analysis_implied_pct": round(implied_eu, 1) if implied_eu is not None else None,
        "edge": edge_eu if _eu_has_exact_quote else None,
        "entry_odds": eu_quote.get("raw_odds") if _eu_has_exact_quote else None,
        "quote_source": _eu_imp_src,
        "execution_status": eu_quote["status"],
        "confidence": conf_eu,
        "reasoning": (
            f"EU line {best_eu_line_fmt} model={best_eu_pct_val:.1f}% "
            f"vs implied={_eu_implied_text}[{_eu_imp_src}] → edge="
            f"{edge_eu:+.1f}%{' [analysis-only]' if not _eu_has_exact_quote else ''}"
            f"{_eu_noodds_tag}{_eu_push_trap_note}"
        ),
    }

    # ── EU min-odds flip: jika eu_side +1 terlalu murah → coba sisi lawan ──────
    # Jika odds pilihan saat ini < _MIN_PICK_ODDS (default 1.30), sistem mencoba
    # eu_flip_side +1 (tim lawan).  Contoh: eu_side=Home, odds DC 1X=1.114 → flip
    # ke Away +1 (DC X2, mis. 2.73).  Flip valid jika:
    #   - odds flip > _MIN_PICK_ODDS
    #   - model P(flip cover) > implied (positive edge)
    # P(eu_flip +1 covers) = 1 − P(eu_side menang dengan margin ≥ 2)
    # karena EU +1 hilang HANYA jika pihak lawan kalah ≥ 2 gol.
    _eu_flip_applied = False
    if best_eu_n == -1:  # only +1 line makes sense to flip (≥0 & ≤-1 lines too sticky)
        _eu_nat_odds = eu_quote.get("raw_odds") if eu_quote.get("executable") else None
        if _eu_nat_odds is not None and _eu_nat_odds < _MIN_PICK_ODDS:
            # Coba flip ke sisi lawan +1
            _flip_side = "Away" if eu_side == "Home" else "Home"
            _flip_quote = _eu_quote_fn(_flip_side, -1)
            _flip_raw_odds = _flip_quote.get("raw_odds") if _flip_quote.get("executable") else None
            _flip_implied = (
                float(_flip_quote["implied_prob"]) * 100
                if _flip_quote.get("implied_prob") is not None else None
            )
            _flip_pct = _eu_pct_fn(_flip_side, -1)
            if (_flip_raw_odds is not None and _flip_raw_odds > _MIN_PICK_ODDS
                    and _flip_pct is not None and _flip_implied is not None):
                _flip_edge = round(_flip_pct - _flip_implied, 1)
                if _flip_edge > 0:
                    _old_eu = f"{eu_side} +1 odds={_eu_nat_odds:.3f}<{_MIN_PICK_ODDS}"
                    eu_side = _flip_side
                    best_eu_n = -1
                    best_eu_line_fmt = "+1"
                    best_eu_pct_val = _flip_pct
                    best_eu_edge_val = _flip_edge
                    edge_eu = _flip_edge
                    implied_eu = _flip_implied
                    eu_quote = _flip_quote
                    _eu_imp_src = str(eu_quote["source"])
                    _eu_has_exact_quote = True
                    conf_eu = _calibrate_confidence(_flip_pct, edge=_flip_edge, market="eu_handicap")
                    _gate_reason_eu = None  # reset negative-edge gate jika ada
                    _eu_flip_applied = True
                    result_eu = {
                        "side": eu_side,
                        "line": "+1",
                        "model_pct": round(_flip_pct, 1),
                        "implied_pct": round(_flip_implied, 1),
                        "analysis_implied_pct": round(_flip_implied, 1),
                        "edge": _flip_edge,
                        "entry_odds": _flip_raw_odds,
                        "quote_source": _eu_imp_src,
                        "execution_status": eu_quote["status"],
                        "confidence": conf_eu,
                        "reasoning": (
                            f"EU +1 flip → {eu_side} (lawan terlalu murah: {_old_eu}); "
                            f"model={_flip_pct:.1f}% vs implied={_flip_implied:.1f}%[{_eu_imp_src}] "
                            f"→ edge={_flip_edge:+.1f}% [EU-FlipMinOdds]"
                        ),
                    }
                    logger.info(
                        f"[EU-FlipMinOdds] {_old_eu} → flip ke {eu_side} +1 "
                        f"odds={_flip_raw_odds:.3f} model={_flip_pct:.1f}% "
                        f"implied={_flip_implied:.1f}% edge={_flip_edge:+.1f}%"
                    )
                else:
                    logger.info(
                        f"[EU-FlipMinOdds] {eu_side} +1 odds={_eu_nat_odds:.3f}<{_MIN_PICK_ODDS} "
                        f"tapi flip {_flip_side}+1 edge={_flip_edge:+.1f}% ≤0 → gated saja"
                    )

    # ── Fix 3: Data-poor league confidence cap ──
    # Liga tanpa xG/data memadai (US amateur, South Am lower div, dll) → cap conf ke 0.62
    # agar tidak masuk MEDIUM/HIGH bucket yang misleading.
    _DATA_RICH_LEAGUES = {
        "Premier League", "Championship", "League One", "League Two",
        "La Liga", "La Liga 2", "Serie A", "Serie B",
        "Bundesliga", "2. Bundesliga", "Ligue 1", "Ligue 2",
        "Eredivisie", "Primeira Liga", "Pro League", "Scottish Premiership",
        "Super Lig", "Brasileirao Serie A", "Liga MX", "MLS",
        "Champions League", "Europa League", "Conference League",
        "J1 League", "K League 1", "A-League",
        "Eliteserien", "Allsvenskan", "Danish Superliga",
        "Super League", "Ekstraklasa",
    }
    _is_data_poor = bool(match_league) and (match_league not in _DATA_RICH_LEAGUES)
    if _is_data_poor:
        conf_1x2  = min(conf_1x2,  0.62)
        conf_ou   = min(conf_ou,   0.62)
        conf_ah   = min(conf_ah,   0.62)
        conf_eu   = min(conf_eu,   0.62)
        conf_btts = min(conf_btts, 0.62)
        result_1x2["confidence"] = conf_1x2
        result_ou["confidence"]  = conf_ou
        result_ah["confidence"]  = conf_ah
        result_eu["confidence"]  = conf_eu
        result_btts["confidence"] = conf_btts
        logger.info(f"[PySelect] Data-poor league '{match_league}' → all conf capped 0.62")

    # ── Early-Season Cap ──
    # Marttinen (2001): parameter model tidak stabil sebelum pekan ke-10 musim.
    # Jika salah satu tim belum memainkan ≥10 pertandingan di musim ini,
    # cap semua confidence ke 0.60 untuk mencerminkan ketidakpastian model.
    _min_matches = min(
        x for x in [n_home_matches, n_away_matches] if x is not None
    ) if (n_home_matches is not None or n_away_matches is not None) else None
    if _min_matches is not None and _min_matches < 10:
        conf_1x2  = min(conf_1x2,  0.60)
        conf_ou   = min(conf_ou,   0.60)
        conf_ah   = min(conf_ah,   0.60)
        conf_eu   = min(conf_eu,   0.60)
        conf_btts = min(conf_btts, 0.60)
        result_1x2["confidence"] = conf_1x2
        result_ou["confidence"]  = conf_ou
        result_ah["confidence"]  = conf_ah
        result_eu["confidence"]  = conf_eu
        result_btts["confidence"] = conf_btts
        logger.info(
            f"[PySelect] Early-season cap: min_matches={_min_matches} < 10 "
            f"(home={n_home_matches}, away={n_away_matches}) → all conf capped 0.60"
        )

    # ── NT Competition Cap (Dynamic) ──
    # Tiered cap berdasarkan data quality: min(n_home, n_away) + shots availability.
    # Ref: Hvattum & Arntzen (2010) — rating instability international = f(sample_size).
    # Pada n≥30, SE(mean) ~18% dari n=10 → cap bisa lebih longgar.
    from backend.core.config import _NT_COMPETITIONS
    _nt_cap: float | None = None
    if match_league in _NT_COMPETITIONS:
        _nt_min_mp = _min_matches or 0
        _has_shots = bool(home_avg_shots and away_avg_shots)

        if _nt_min_mp >= 30 and _has_shots:
            _nt_cap = 0.67   # Rich data: 30+ matches + real shots
        elif _nt_min_mp >= 20:
            _nt_cap = 0.62   # Decent: 20+ matches
        elif _nt_min_mp >= 10:
            _nt_cap = 0.58   # Moderate: 10+ matches
        else:
            _nt_cap = 0.57   # Sparse: < 10 matches

        conf_1x2  = min(conf_1x2,  _nt_cap)
        conf_ou   = min(conf_ou,   _nt_cap)
        conf_ah   = min(conf_ah,   _nt_cap)
        conf_eu   = min(conf_eu,   _nt_cap)
        conf_btts = min(conf_btts, _nt_cap)
        logger.info(
            f"[NT-Cap] '{match_league}' → cap={_nt_cap} "
            f"(min_mp={_nt_min_mp}, shots={'Y' if _has_shots else 'N'})"
        )
        # Propagate ke result dicts — dibangun sebelum caps section, perlu di-update manual
        result_1x2["confidence"] = conf_1x2
        result_ou["confidence"]  = conf_ou
        result_ah["confidence"]  = conf_ah
        result_eu["confidence"]  = conf_eu
        result_btts["confidence"] = conf_btts

    # ── Double Chance (DERIVED dari matriks 1x2; market terpisah) ─────────────
    # 3 selection: 1X (home∪draw), X2 (draw∪away), 12 (home∪away). Model prob
    # langsung dari p1x2. COHERENT MODE: pick = versi-AMAN dari arah pick_1x2
    # (Home→1X, Away→X2, Draw→sisi non-draw terkuat) → tak pernah berlawanan arah
    # dgn 1x2 (hindari output membingungkan). Edge dihitung utk display/value vs
    # implied de-vig sum-2 (odds 1xBet G8 / Sofascore; mesin sama anchor EU+1).
    # Best-bet: MASUK kompetisi tapi di-gate EDGE≥5% (prior tervalidasi
    # bb_prior_dc.py; floor ketat krn low-odds, lihat blok BB eligibility).
    _dc_model = {"1X": round(ph + pd_, 1), "X2": round(pd_ + pa, 1), "12": round(ph + pa, 1)}

    def _dc_imp_all(sel: str) -> float | None:
        o = {"1X": _dc_odds.get("1X"), "X2": _dc_odds.get("X2"), "12": _dc_odds.get("12")}
        want = o.get(sel)
        if not valid_executable_odds(want):
            return None
        if all(valid_executable_odds(value) for value in o.values()):   # de-vig sum-2 (3 selection overlap → Σ=2)
            booksum = sum(1.0 / float(x) for x in o.values())
            if booksum > 0:
                return round((1.0 / float(want)) * 2.0 / booksum * 100, 1)
        return round(1.0 / float(want) * 100, 1)

    _dc_pick = {"Home": "1X", "Away": "X2",
                "Draw": "1X" if ph >= pa else "X2"}.get(pick_1x2, "1X")
    _dc_mpct = _dc_model[_dc_pick]
    _dc_imp = _dc_imp_all(_dc_pick)
    # Keep the legacy numeric edge local to selection/confidence code below,
    # but never expose a missing exact quote as a measured 0% economic edge.
    # DC is executable only with its own exact 1X/X2/12 quote.
    _dc_edge = round(_dc_mpct - _dc_imp, 1) if _dc_imp is not None else 0.0
    _dc_display_edge = _dc_edge if _dc_imp is not None else None
    _dc_entry_odds = _dc_odds.get(_dc_pick) if _dc_imp is not None else None
    _dc_status = "EXECUTABLE" if _dc_imp is not None else "MISSING_EXACT_DOUBLE_CHANCE"
    _dc_src = "mkt" if _dc_imp is not None else "model"
    conf_dc = _calibrate_confidence(_dc_mpct, edge=(_dc_edge or 0.0), market="double_chance")
    # warisi cap induk (DC turunan 1x2 — jangan lebih PD dari 1x2)
    if _min_matches is not None and _min_matches < 10:
        conf_dc = min(conf_dc, 0.60)
    if _nt_cap is not None:
        conf_dc = min(conf_dc, _nt_cap)
    # FIX audit #9 (moderate, 2026-07-03): DC dulu satu-satunya market yang lolos
    # data-poor cap (blok "Fix 3" di bawah dihitung sebelum conf_dc eksis, jadi tak
    # menyentuhnya) — di liga tanpa data memadai, DC bisa lapor conf tinggi sendirian
    # sementara 5 market lain sudah di-cap 0.62. Counterpart di sini (pola sama NT-cap
    # persis di atas); _is_data_poor didefinisikan di blok "Fix 3" tapi Python tidak
    # peduli urutan definisi selama dipakai setelah assignment — aman krn blok itu
    # jalan lebih dulu di alur eksekusi (line ~3000, sebelum blok DC ini).
    if _is_data_poor:
        conf_dc = min(conf_dc, 0.62)
    _dc_imp_str = f"{_dc_imp:.1f}%" if _dc_imp is not None else "n/a"
    _dc_edge_str = f"{_dc_edge:+.1f}%" if _dc_display_edge is not None else "n/a"
    result_double_chance = {
        "prediction": _dc_pick,
        "model_pct": _dc_mpct,
        "implied_pct": _dc_imp,
        "edge": _dc_display_edge,
        "entry_odds": _dc_entry_odds,
        "quote_source": "exact_double_chance" if _dc_imp is not None else "missing",
        "execution_status": _dc_status,
        "confidence": conf_dc,
        "reasoning": (
            f"Double Chance dari 1x2 (H={ph:.1f}% D={pd_:.1f}% A={pa:.1f}%); "
            f"pick={_dc_pick} model={_dc_mpct:.1f}% vs implied={_dc_imp_str}[{_dc_src}] "
            f"→ edge={_dc_edge_str} (best-bet hanya bila edge≥5%: low-odds, hit-rate "
            f"tinggi≠+EV; prior 1X 0.80/X2 0.68 dari bb_prior_dc.py)"
        ),
    }

    # ── Best Bet ──
    # [HA-Penalty] Direction-dependent confidence penalty for low-HA leagues.
    # When league HA ratio < 1.10, direction-dependent markets (AH, EU) are less reliable.
    # O/U and BTTS are direction-agnostic → NOT penalized.
    # PENTING: dijalankan SEBELUM market_confs di-snapshot supaya penalty ikut memengaruhi
    #          BB selection (BB score, min-conv gate, EU rescue) — bukan cuma display.
    if league_ha_ratio is not None and league_ha_ratio < 1.10:
        _ha_pen = 0.93 if league_ha_ratio < 1.05 else 0.96
        conf_ah  = round(conf_ah  * _ha_pen, 2)
        conf_eu  = round(conf_eu  * _ha_pen, 2)
        result_ah["confidence"] = conf_ah
        result_eu["confidence"] = conf_eu
        logger.info(
            f"[HA-Penalty] ha_ratio={league_ha_ratio:.3f}<1.10 → "
            f"direction conf ×{_ha_pen} (AH={conf_ah:.2f} EU={conf_eu:.2f})"
        )

    # ── EdgeCap: cap confidence ke 0.55 jika edge vs implied > 20% ──────────
    # Edge besar = model & market sangat beda. Di lower leagues, market biasanya benar.
    # Backtest Batch 2: 5 picks dengan edge >15% → SEMUA loss. Turunkan threshold.
    # FIX audit #7 (moderate, 2026-07-03): dulu blok ini jalan SETELAH best_bet
    # dipilih & market_confs di-snapshot → market yg kena cap bisa menang BB
    # scoring dgn confidence PRA-cap, dan best_bet["confidence"] (copy independen
    # dari market_confs) jadi stale/inkonsisten dgn markets.<mkt>.confidence yang
    # sudah ter-cap di response yang sama. Pindah ke sini (pola sama HA-Penalty:
    # operasi pada variabel conf_* SEBELUM market_confs snapshot) → BB scoring &
    # best_bet konsisten dgn confidence yang dilaporkan sejak awal.
    _EDGE_OVERCONF_THRESHOLD = BB_EXTREME_REFERENCE_EDGE_PP
    _eu_edge_capped = False   # audit kelas-2: dipakai guard rescue EU (loophole 0.55)

    # ── Plafon PER-MARKET yang wajib bertahan melewati Platt ──────────────────
    # Blok re-enforce pasca-Platt di bawah dulu HANYA memulihkan cap GLOBAL
    # (NT / data-poor / early-season). EdgeCap & Cup-E adalah cap PER-MARKET dan
    # tak ikut terdaftar → Platt meregangkannya kembali dan capnya lenyap dari
    # angka yang DILAPORKAN. Terukur 2026-08-02 (match 23565): EdgeCap men-set
    # O/U 0.60→0.55, lalu `Platt_OU(0.55)=0.6279` dan `Platt_OU(0.60)=0.6521`
    # sama-sama di-clamp cap early-season 0.60 → hasil akhir IDENTIK, jadi
    # EdgeCap benar-benar nol pengaruh pada nilai yang ditampilkan.
    # Dicatat DI TITIK PENERAPAN (bukan dihitung ulang di bawah) supaya syarat
    # capnya tidak pernah ada dalam dua salinan yang bisa drift — pelajaran
    # `_XGA_LEAGUES` dan `_lam_source`.
    _post_platt_market_caps: dict[str, float] = {}
    _edge_cap_bb_excluded: set[str] = set()
    if _cross_market_narrow_capped:
        # Cross-market narrow cap (0.57) adalah cap epistemik per-market seperti
        # EdgeCap/Cup-E — wajib bertahan melewati Platt.  Dulu tidak terdaftar di
        # sini, jadi Platt meregangkannya kembali (mis. OU 0.57 → ~0.64).
        _post_platt_market_caps.update({"over_under": 0.57, "btts": 0.57})

    def _record_market_cap(_m: str, _c: float) -> None:
        _prev = _post_platt_market_caps.get(_m)
        _post_platt_market_caps[_m] = _c if _prev is None else min(_prev, _c)

    for _mkt, _edge in [
        ("over_under",     edge_ou),
        ("btts",           edge_btts),
        ("asian_handicap", edge_ah),
        ("eu_handicap",    edge_eu),
    ]:
        _cur_conf = {"over_under": conf_ou, "btts": conf_btts,
                     "asian_handicap": conf_ah, "eu_handicap": conf_eu}[_mkt]
        if abs(_edge) <= _EDGE_OVERCONF_THRESHOLD:
            continue
        _edge_cap_bb_excluded.add(_mkt)
        {"over_under": result_ou, "btts": result_btts,
         "asian_handicap": result_ah, "eu_handicap": result_eu}[_mkt]["best_bet_edge_cap_excluded"] = True
        # Plafon dicatat selama KONDISINYA berlaku (edge ekstrem), terlepas dari
        # apakah conf saat ini sudah di bawahnya — Platt bisa mengangkatnya nanti.
        # Ini menyamakan perilakunya dengan cap global (NT/data-poor/early-season)
        # yang memang di-re-apply pasca-Platt tanpa peduli apakah tadinya mengikat.
        _record_market_cap(_mkt, 0.55)
        if _cur_conf > 0.55:
            logger.warning(
                f"[EdgeCap] {_mkt} edge={_edge:+.1f}% > {_EDGE_OVERCONF_THRESHOLD}% "
                f"→ confidence capped {_cur_conf} → 0.55"
            )
            if _mkt == "over_under":
                conf_ou = 0.55; result_ou["confidence"] = conf_ou
            elif _mkt == "btts":
                # Catatan audit kelas-2: utk BTTS cap ini SENGAJA tetap fire pada
                # baseline-edge — reinterpretasi: divergence-cap vs prior sqrt-team
                # yang terkalibrasi (|edge| tinggi = model menyimpang dari prior yang
                # lebih baik → hit turun; beta −0.055, p<1e-16 di uji sinyal).
                conf_btts = 0.55; result_btts["confidence"] = conf_btts
            elif _mkt == "asian_handicap":
                conf_ah = 0.55; result_ah["confidence"] = conf_ah
            elif _mkt == "eu_handicap":
                conf_eu = 0.55; result_eu["confidence"] = conf_eu
                _eu_edge_capped = True

    # [E] Cup: confidence cap per market berdasarkan historical accuracy
    # 1x2=38%, AH=67%, O/U=62%, BTTS=62%, EU=50% → cap sesuai ceiling masing-masing
    # FIX audit #7 (moderate): sama persis — dipindah ke sini agar cup cap ikut
    # mempengaruhi BB selection & best_bet, bukan cuma display pasca-keputusan.
    if cup_context or _uefa_policy:
        _cup_conf_caps = (
            {
                str(key): float(value)
                for key, value in dict(
                    _uefa_policy.get("confidence_caps") or {}
                ).items()
            }
            if _uefa_policy else {
            "1x2":            0.55,   # 38% accuracy → tidak layak di atas 0.55
            "eu_handicap":    0.60,   # 50% accuracy → max 0.60
            "over_under":     0.65,   # 62% accuracy → max 0.65
            "btts":           0.65,   # 62% accuracy → max 0.65
            # asian_handicap: 67% → tidak di-cap (biarkan natural)
            }
        )
        for _mkt, _cap in _cup_conf_caps.items():
            # Plafon cup berlaku sepanjang match ini cup — dicatat unconditional
            # (bukan hanya saat mengikat sekarang) agar tak dibatalkan Platt.
            _record_market_cap(_mkt, _cap)
            _cur_conf = {"1x2": conf_1x2, "eu_handicap": conf_eu,
                         "over_under": conf_ou, "btts": conf_btts}[_mkt]
            if _cur_conf > _cap:
                logger.info(f"[Cup-E] {_mkt} conf {_cur_conf:.2f}→{_cap:.2f} (cup accuracy cap)")
                if _mkt == "1x2":
                    conf_1x2 = _cap; result_1x2["confidence"] = conf_1x2
                elif _mkt == "eu_handicap":
                    conf_eu = _cap; result_eu["confidence"] = conf_eu
                elif _mkt == "over_under":
                    conf_ou = _cap; result_ou["confidence"] = conf_ou
                elif _mkt == "btts":
                    conf_btts = _cap; result_btts["confidence"] = conf_btts

    market_edges = {
        "1x2":            edge_1x2,
        "over_under":     edge_ou,
        "asian_handicap": edge_ah,
        "eu_handicap":    edge_eu,
        "btts":           edge_btts,
        "double_chance":  _dc_edge,
    }
    market_confs = {
        "1x2":            conf_1x2,
        "over_under":     conf_ou,
        "asian_handicap": conf_ah,
        "eu_handicap":    conf_eu,
        "btts":           conf_btts,
        "double_chance":  conf_dc,
    }
    market_selections = {
        "1x2":            pick_1x2,
        "over_under":     f"{ou_dir} {best_ou_line}",
        "asian_handicap": f"{ah_side} {best_ah_line}",
        "eu_handicap":    f"{eu_side} {best_eu_line_fmt}",
        "btts":           pick_btts,
        "double_chance":  _dc_pick,
    }
    # ── BB Score System ─────────────────────────────────────────────────────
    # Best Bet dipilih dengan score = confidence × accuracy_prior.
    # Accuracy priors dari backtest 3,775 matches (deep-dive 2026-03-28):
    #   O/U: Under 3.5=73.6%, Over 2.5=67.1%, Under 2.5=61.3%, Over 3.5=36.7%
    #   AH:  deep (|line|≥0.75) = 70.5%, shallow (<0.75) = 55.6%
    #   BTTS: Yes+conf≥0.65 = 64.3%, otherwise ~51% (excluded)
    # Score system replaces gate-based exclusions — priors naturally penalize
    # weak conditions (AH shallow, Under 2.5, Over 3.5) without hard blocks.
    #
    # Hard exclusions kept: 1x2, eu_handicap (never BB), AH line≥1.00 (29%),
    # AH cover form <40%, AH H2H derby <33%.
    # ─────────────────────────────────────────────────────────────────────────

    # Basis kebijakan diambil dari SATU sumber (`POLICY_EXCLUDED_MARKETS`) supaya
    # jalur legacy ini dan selektor robust-EV tak bisa berbeda pendapat soal
    # market mana yang tak boleh jadi Best Bet. Exclusion DINAMIS per-match
    # (guard prior AH, Away +0.50, |line|≥1.00, dst.) tetap ditambahkan di bawah.
    _BB_HARD_EXCLUDED = set(POLICY_EXCLUDED_MARKETS) | _edge_cap_bb_excluded
    if _edge_cap_bb_excluded:
        logger.info("[BB-Score] extreme reference edge excluded from Best Bet: %s",
                    sorted(_edge_cap_bb_excluded))
    _ah_bb_exclusion_reasons: list[str] = []

    # A model preference without its exact executable quote remains useful for
    # analysis, but it is not an economic candidate.  Do this before every
    # confidence/prior score or rescue path: numeric display sentinels (often
    # 0.0) are not EV and must never participate in Best Bet ranking.
    if not _ou_has_real_odds:
        _BB_HARD_EXCLUDED.add("over_under")
        logger.info("[BB-Score] O/U hard-excluded: missing exact selected-line quote")
    if not _btts_executable:
        _BB_HARD_EXCLUDED.add("btts")
        logger.info("[BB-Score] BTTS hard-excluded: missing exact selected-side quote")
    if _dc_imp is None or not valid_executable_odds(_dc_entry_odds):
        _BB_HARD_EXCLUDED.add("double_chance")
        logger.info("[BB-Score] DoubleChance hard-excluded: missing exact selection quote")
    if bool((market_odds or {}).get("quote_stale")):
        _BB_HARD_EXCLUDED.update({"over_under", "asian_handicap", "btts", "double_chance"})
        logger.info("[BB-Score] all executable markets hard-excluded: quote snapshot stale")

    def _exclude_ah_from_best_bet(reason: str) -> None:
        _BB_HARD_EXCLUDED.add("asian_handicap")
        if reason not in _ah_bb_exclusion_reasons:
            _ah_bb_exclusion_reasons.append(reason)

    if ah_direction_policy == AH_DIRECTION_POLICY and not _ah_direction_available:
        _exclude_ah_from_best_bet("AH_NO_DIRECTIONAL_ADVANTAGE")
        _gate_reason_ah = "AH_NO_DIRECTIONAL_ADVANTAGE"
        conf_ah = 0.52
        result_ah["confidence"] = conf_ah
        result_ah["gated"] = True
        result_ah["gate_reason"] = _gate_reason_ah
        market_confs["asian_handicap"] = conf_ah

    if not _ah_has_real_odds:
        # Analysis-only AH has no executable price.  It cannot participate in
        # confidence×prior scoring or any edge-based rescue path.
        _exclude_ah_from_best_bet(
            "MISSING_ALLOWED_EXACT_QUOTE"
            if _ah_execution_status == "MISSING_ALLOWED_EXACT_QUOTE"
            else "MISSING_EXACT_QUOTE"
        )
        _gate_reason_ah = _gate_reason_ah or f"AH-{_ah_execution_status}: exact selected-line quote unavailable"
        conf_ah = 0.52
        result_ah["confidence"] = conf_ah
        market_confs["asian_handicap"] = conf_ah
        logger.info("[BB-Score] AH hard-excluded: %s", _gate_reason_ah)
    # FwB disagreement flip/skip is intentionally shadow-only.  It cannot
    # exclude AH from the production Best Bet pool until forward evidence
    # validates the recalibrated effective-cover edge buckets.
    if _ah_2b_hard_skip:
        _exclude_ah_from_best_bet("TWO_BUNDESLIGA_HIGH_EDGE")
        logger.info("[BB-Score] AH hard-excluded: 2.Bundesliga high-edge guard triggered")
    if _ah_pl_hard_skip:
        _exclude_ah_from_best_bet("PREMIER_LEAGUE_DEPRIORITIZED")
        logger.info("[BB-Score] AH hard-excluded: PL AH market 46% — force BB ke EU HDP / O/U")

    # ── NT extreme mismatch: AH-only BB (opsi 1+2) ───────────────────────────
    # Untuk λ_ratio ≥ 2.5, double_chance di-exclude dari BB karena:
    # 1. Prior DC (0.68/0.80) dikalibrasi dari liga domestik — tidak transfer ke NT
    #    cross-confed extreme mismatch.
    # 2. DC sering menang BB scoring secara artefak (prior tinggi × conf) walau
    #    edge-nya jauh di bawah AH (Haiti-Scotland: DC X2 +5.3% menang atas AH -0.50 +14.2%).
    # 3. Opsi 1 (skip): jika AH juga tidak punya edge → AH-NT gates handle → no BB.
    # 4. Opsi 2 (terima -0.25): NT-AH-BestEdge memastikan AH picks best-edge line.
    # O/U sudah handled by blowout gate + edge floor; EU sudah di-set awal.
    if _is_nt_extreme_mismatch:
        _lam_ratio_log = max(lam_home, lam_away) / max(0.01, min(lam_home, lam_away))
        _BB_HARD_EXCLUDED.add("double_chance")
        logger.info(
            f"[BB-Score] NT-extreme-mismatch (λ_ratio={_lam_ratio_log:.2f}): "
            f"double_chance excluded → AH/BTTS only"
        )

    # ── O/U prior (re-calibrated from 3755 BB predictions, Wilson CI LB) ────
    _ou_pick_str = f"{ou_dir} {best_ou_line}"
    _OU_PRIOR = {
        "Under 3.5": 0.72, "Over 2.5": 0.61, "Under 2.5": 0.56,
        "Under 1.5": 0.55, "Over 1.5": 0.55,
        "Under": 0.60, "Over": 0.60,
    }
    _ou_prior = _OU_PRIOR.get(_ou_pick_str, 0.60)
    # League-specific O/U prior modifier — penalise leagues where O/U BB is weak
    # Bundesliga: O/U BB=33.3% (n=6, LLM backtest) vs AH BB=69.2% (n=13).
    # 0.75 terlalu longgar → 6 O/U picks lolos. Naik ke 0.60 agar O/U hanya menang
    # BB kalau conf jauh lebih tinggi dari AH (AH conf=0.52 × prior=0.60 = 0.312;
    # O/U harus conf ≥ 0.52 / 0.60 × prior_ou untuk menang — praktis conf ≥ 0.70+).
    # League-specific O/U prior modifier — penalise leagues where O/U BB is weak.
    # Bundesliga (0.60): 33% BB accuracy (n=6 in 13-match test)
    # Serie A (0.70):    25% BB (1/4 backtest 50) — tight Italian defensive football
    # 2. Bundesliga (0.65): 0/1 loss (Hertha-Bochum 1-1 at 0.63 conf)
    # Scottish Premiership (0.65): 0/1 loss (Kilmarnock-Hearts 1-0)
    _LEAGUE_OU_MODIFIER = {
        "Bundesliga": 0.60,
        "Serie A": 0.70,
        "La Liga": 0.70,
        "2. Bundesliga": 0.65,
        "Scottish Premiership": 0.65,
        "League One": 0.55,
        "League Two": 0.50,
        "Ligue 2": 0.60,
    }
    _ou_prior *= _LEAGUE_OU_MODIFIER.get(match_league or "", 1.0)

    # NT O/U prior boost: WC 2026 empirical O/U accuracy 65.6% (non-gated), vs default prior 0.61.
    # 14 picks di conf 0.62-0.65 = 79% accuracy — clear evidence of higher reliability in NT context.
    # Boost ×1.05 capped at 0.68 (conservative — n=32, satu turnamen saja).
    from backend.core.config import _NT_COMPETITIONS as _NT_COMP_OU_PRIOR
    if match_league in _NT_COMP_OU_PRIOR:
        _old_ou_prior = _ou_prior
        _ou_prior = min(_ou_prior * 1.05, 0.68)
        if abs(_ou_prior - _old_ou_prior) > 0.001:
            logger.info(
                f"[NT-OU-Prior] {match_league}: prior {_old_ou_prior:.3f}→{_ou_prior:.3f} ×1.05 "
                f"(WC 2026: 65.6% non-gated, 79% at conf 0.62-0.65)"
            )

    # No-xGA league gates: tanpa xG data, lambda O/U dihitung dari raw goals (bukan xG)
    # → less reliable. Dua layer protection, liga dengan xGA tidak terpengaruh:
    #
    # 1. Prior penalty ×0.70 — O/U jadi kurang kompetitif vs AH saat keduanya eligible
    # 2. Conf minimum 0.65 — O/U harus cukup yakin (vs 0.52+ di liga xGA) sebelum jadi BB;
    #    mencegah O/U menang BB by default saat AH di-exclude (mis. Away +0.50 in J-League)
    if not _has_xga:
        _ou_prior *= 0.70
        logger.info(
            f"[BB-Score] O/U no-xGA prior penalty ×0.70: "
            f"league='{match_league}' prior→{_ou_prior:.3f}"
        )
        if conf_ou < 0.65:
            _BB_HARD_EXCLUDED.add("over_under")
            logger.info(
                f"[BB-Score] O/U hard-excluded (no-xGA conf gate): "
                f"league='{match_league}' conf={conf_ou:.2f} < 0.65"
            )

    # Over 3.5 hard exclude (36.1% accuracy, n=36 — worse than coin flip)
    if _ou_pick_str == "Over 3.5":
        _BB_HARD_EXCLUDED.add("over_under")
        logger.info(f"[BB-Score] O/U hard-excluded: Over 3.5 (36.1% accuracy)")

    # Flag ini juga menandai suppress-line, league block/ceiling, dan market
    # anchor. Alasan spesifik sudah tercatat di _gate_reason_ou; jangan selalu
    # mengklaim edge berada di bawah floor.
    if _ou_edge_floored:
        _BB_HARD_EXCLUDED.add("over_under")
        logger.info(
            f"[BB-Score] O/U hard-excluded: {_gate_reason_ou or 'selection gate active'}"
        )

    # Blowout gate hard-exclude: Under pada mismatch ekstrem → heavy-tailed risk
    if _ou_blowout_gated:
        _BB_HARD_EXCLUDED.add("over_under")
        logger.info(
            f"[BB-Score] O/U hard-excluded: Blowout-Gate aktif "
            f"(Under {best_ou_line} λ_ratio={max(lam_home, lam_away)/max(0.01, min(lam_home, lam_away)):.2f})"
        )

    # ── AH prior (per-line, re-calibrated from 1274 AH BB predictions) ─────
    try:
        _ah_line_abs = abs(float(best_ah_line))
    except (ValueError, TypeError):
        _ah_line_abs = 0.0

    _ah_sel_str = f"{ah_side} {best_ah_line}"
    # Data-driven prior (full AccuracyLog audit, n=4541 evaluable):
    # Each prior = point estimate of historical hit rate (rounded to 2dp), only for
    # selections with n≥150. Keeps relative ranking honest — old priors had overpriced
    # `Home -0.50` (0.74 vs actual 65.1%) and underpriced `Home +0.25` (default 0.60
    # vs actual 67.4%, n=276). Conf × prior ranking now reflects empirical edge.
    #
    # Strong signals (≥65% historical):
    #   Home -0.75 (77.6%, n=294), Home +0.25 (67.4%, n=276),
    #   Away +0.75 (65.8%, n=319), Home -0.50 (65.1%, n=416), Away -0.75 (63.0%, n=100)
    # Mid signals (55-60%):
    #   Home -0.25 (56.5%, n=1135), Away ±0.25 (46-58%), Away +0.50 (58.0%)
    # Weak (<55% — barely above random, naturally de-prioritized in BB):
    #   Away -0.50 (53.7%), Home +0.50 (53.4%), Home +0.75 (50% n=34)
    # Excluded via _AH_SHALLOW_GATE_CFG: Away +0.50. (`Away -0.25` DICABUT 2026-08-07 —
    # lihat blok bukti di titik exclusion di bawah.)
    #
    # ⚠ SELURUH ANGKA DI ATAS DIUKUR DENGAN KONVENSI KASAR (half-loss dihitung kalah
    # PENUH, half-win menang PENUH) — lihat `backend/core/ah_settlement.py`. Bias-nya
    # BERTANDA BERLAWANAN tergantung leg mana yang push, jadi angka-angka itu tak
    # bisa dibandingkan antar-garis begitu saja. Refit stake-weighted penuh
    # (2026-08-07, `bb_prior_audit.py`, Wilson LB) untuk perbandingan:
    #
    #   garis        n     kasar   stake-w   prior skrg → refit    Δ konvensi
    #   Home -0.25  260    63,5%    71,4%      0.56   → 0.65        +8,0pp
    #   Away +0.50  227    54,2%    54,2%      0.58   → 0.48         0,0pp (tanpa half)
    #   Away +0.75  148    66,2%    71,8%      0.66   → 0.64        +5,6pp
    #   Home -0.75  145    82,1%    79,4%      0.78   → 0.72        −2,6pp
    #   Away -0.25  135    54,8%    63,8%      0.47   → 0.55        +9,0pp
    #   Home -0.50  114    71,1%    71,1%      0.65   → 0.62         0,0pp (tanpa half)
    #
    # DUA NILAI DIGANTI (2026-08-07). Angkanya diturunkan dari POPULASI PENUH —
    # SEMUA prediksi AH ber-AccuracyLog (n=3.746), basis yang sama dengan komentar
    # di atas ("full AccuracyLog audit").
    #
    # ⚠ JANGAN pakai output `bb_prior_audit.py` untuk mengisi tabel ini. Skrip itu
    # mengukur populasi BB-only (prediksi yang JADI best_bet), yaitu subset yang
    # sudah MEMENANGKAN argmax `_bb_scores` — sementara prior ini dipakai untuk
    # MEMILIH pemenang itu. Memakainya = mengkondisikan pada hasil dari keputusan
    # yang mau diinformasikan. Selisihnya besar dan selalu optimistis: `Away -0.25`
    # 63,8% (BB-only) vs 53,1% (penuh). Kesalahan ini benar-benar terjadi hari itu
    # dan sempat ter-commit.
    #
    # ⚠ TABEL INI BERKONVENSI **POINT ESTIMATE**, bukan Wilson lower bound. Komentar
    # di atas sudah menyatakannya ("point estimate") dan itu terverifikasi ulang
    # 2026-08-07: prod vs point estimate korpus kini → median selisih **+0,005**,
    # mean +0,009, **0 dari 12** melenceng >0,05. Mencampur LB untuk sebagian entri
    # akan diam-diam menghukum seleksi itu relatif terhadap sepuluh entri lain.
    #
    #   seleksi        n    prod   point_kasar   point_stake   aksi
    #   Home -0.25   918    0.56      0.551         0.634      → 0.63 DIGANTI
    #   Away -0.25   736    0.47      0.452         0.531      → 0.53 DIGANTI
    #   Away +0.50   409    0.58      0.567         0.562      tetap (konvensi ~0)
    #   Home -0.50   327    0.65      0.670         0.673      tetap (konvensi ~0)
    #   Away +0.75   275    0.66      0.644         0.696      tetap
    #   Home -0.75   246    0.78      0.785         0.759      tetap
    #
    # Yang diganti HANYA dua garis ber-efek-konvensi besar & n memadai. Sisanya
    # dibiarkan: nilai lama sudah ≈ point estimate korpus, jadi menggantinya cuma
    # menukar angka dengan angka yang sama.
    #
    # RIWAYAT KESALAHAN (dua kali, keduanya sempat ter-commit — dicatat supaya tak
    # diulang):
    #   (1) nilai diambil dari `bb_prior_audit.py` = populasi BB-only (subset yang
    #       sudah MENANG argmax) → bias seleksi, selalu optimistis. 0.65/0.55.
    #   (2) nilai diambil sebagai Wilson LB, lalu dibandingkan dengan prod yang
    #       point estimate → melahirkan "drift negatif 12/12, median −0,053" yang
    #       TIDAK ADA. Selisih itu cuma setengah-lebar CI. 0.60/0.49.
    # Pelajarannya sama untuk keduanya: sebelum membandingkan dua angka, pastikan
    # POPULASI dan ESTIMATOR-nya sama.
    _AH_PRIOR = {
        "Home -0.75": 0.78, "Home -0.50": 0.65, "Home -0.25": 0.63,
        "Home +0.25": 0.67, "Home +0.50": 0.53, "Home +0.75": 0.50,
        "Away -0.75": 0.63, "Away -0.50": 0.54, "Away -0.25": 0.53,
        "Away +0.25": 0.58, "Away +0.50": 0.58, "Away +0.75": 0.66,
    }
    _ah_prior = _AH_PRIOR.get(_ah_sel_str, 0.55)

    # Garis TANPA prior terukur tak boleh memenangkan argmax `conf × prior`
    # (2026-08-09). Fallback 0.55 itu angka KARANGAN — tak pernah diukur — dan
    # sebelum snap ia nyaris tak pernah terpakai karena seleksi selalu mendarat
    # di 12 garis yang ada priornya. Sesudah snap, tujuan tersering justru garis
    # level `0.00` (26 dari 33 di A/B) yang NOL entri prior, karena garis itu tak
    # pernah bisa dipilih sebelumnya sehingga tak punya satu pun baris korpus.
    # Terukur di A/B: tanpa guard ini, match 23720 menjadikan AH best_bet pada
    # `Home +0.00` dengan edge **−9,8pp** — pasar menghargainya jauh lebih baik
    # daripada model, dan yang memenangkannya cuma prior karangan itu.
    # Konsekuensi yang DISENGAJA: AH praktis keluar dari best-bet sampai prior
    # garis `0.00` benar-benar diukur dari korpus pasca-cutover. Itu posisi yang
    # jujur — bukan menahan taruhan bagus, melainkan berhenti memasang taruhan
    # yang tak punya bukti sama sekali.
    if _ah_sel_str not in _AH_PRIOR:
        _exclude_ah_from_best_bet("LINE_PRIOR_UNMEASURED")
        logger.info(
            "[BB-Score] AH hard-excluded: garis '%s' tak punya prior terukur "
            "(fallback 0.55 tidak dipakai untuk seleksi BB)", _ah_sel_str,
        )

    # Lantai edge negatif AH (2026-08-15). `BB-MinConv` di hilir syaratnya
    # `conf ≤ 0.52 AND edge < 5%` — CONF-gated, jadi boost apa pun yang mengangkat
    # conf di atas 0.52 membuat market itu KEBAL seberapa pun negatif edge-nya.
    # Terbaca langsung di match 46129 (Utrecht–AZ, 2026-08-15): AH di-collapse
    # `[AH-Gate]` ke 0.520, lalu `[SC-CAI] Away underdog CAI=3.265` menaikkannya
    # ke 0.560, dan `Away +0.75` ber-edge **−8.9%** masuk argmax (0.560×0.66 =
    # 0.3696). Kali itu kalah dari DC (0.4800) — jadi yang menyelamatkannya cuma
    # urutan skor, bukan satu pun gate. Kontrasnya di match 45710 pada hari yang
    # sama: conf tetap 0.52 (tanpa boost) → `BB-MinConv` benar men-null.
    #
    # Kenapa AH SAJA, dan ini bukan jalan pintas: O/U sudah punya `OU-EdgeFloor`
    # (+1.5%) dan DC `_DC_EDGE_FLOOR` (+5%) — dua-duanya lebih ketat dari 0,
    # jadi menambah lantai 0 di sana redundant. BTTS SENGAJA tak disentuh: audit
    # kelas-2 memutuskan edge-nya tetap ber-anchor baseline (KEEP-FLAGGED) karena
    # baseline sqrt-team terbukti informatif, sehingga menghukum edge negatifnya
    # akan membatalkan keputusan yang sudah diukur. Yang tersisa tanpa lantai
    # persis satu: AH. Ini menutup asimetri itu, bukan menambah kebijakan baru.
    #
    # Ambangnya NOL, satu-satunya angka yang tak perlu dikalibrasi: edge negatif
    # berarti pasar menghargai kontrak itu lebih baik daripada model kita, dan tak
    # ada alasan koheren memasangnya. Menebak lantai positif untuk AH akan
    # mengulang kesalahan prior 0.55 yang baru dicabut 9 Agustus.
    #
    # HANYA edge ber-anchor PASAR: rezim no-odds sengaja ber-edge 0.0 (audit
    # kelas-2) sehingga guard ini inert di sana — `_ah_has_real_odds` menjaganya
    # agar "tak diketahui" tak pernah terbaca sebagai "buruk".
    if _ah_has_real_odds and edge_ah < 0.0:
        _exclude_ah_from_best_bet("NEGATIVE_REAL_EDGE")
        logger.info(
            "[BB-Score] AH hard-excluded: edge=%+.1f%% < 0 pada kuotasi riil "
            "(pasar menghargai kontrak ini lebih baik daripada model)", edge_ah,
        )

    # Plafon harga AH (`AH_MAX_ENTRY_ODDS`) — gate 2026-10-02. Model paling
    # overconfident di ekor odds tinggi: pada 124 kontrak odds ≥ 2,00 model
    # mengklaim effective cover 51,4% vs aktual 30,6%, dan kontrak itu (30,1%
    # sampel) menanggung 59,4% net loss. Menyetel `gated`+conf di sini (pola
    # `AH_NEAR_LEVEL_LINE_NO_EDGE`) supaya efeknya bisa diverifikasi dari ledger
    # forward, bukan cuma dari exclusion BB-only yang tak terlihat `is_gated`.
    _ah_entry_odds = float(_ah_quote["raw_odds"]) if _ah_has_real_odds and _ah_quote else None
    if _AH_MAX_ENTRY_ODDS > 0 and _ah_entry_odds is not None and _ah_entry_odds >= _AH_MAX_ENTRY_ODDS:
        _exclude_ah_from_best_bet("AH_HIGH_ODDS_CEILING")
        _gate_reason_ah = _gate_reason_ah or "AH_HIGH_ODDS_CEILING"
        conf_ah = 0.52
        result_ah["confidence"] = conf_ah
        result_ah["gated"] = True
        result_ah["gate_reason"] = _gate_reason_ah
        market_confs["asian_handicap"] = conf_ah
        logger.info(
            "[BB-Score] AH hard-excluded: entry odds %.2f ≥ %.2f (high-odds tail; "
            "odds≥2 = 59.4%% net loss pada n=124)", _ah_entry_odds, _AH_MAX_ENTRY_ODDS,
        )

    # λ placeholder (DEFAULT_1.3) — gate 2026-10-02. Di rezim ini `model_pct` AH
    # konstan (bukan estimasi match), jadi tak ada model nyata untuk dipasang.
    # Pola sama dengan gate near-level: set `gated`+conf 0.52 agar terukur.
    if _AH_DEFAULT_LAMBDA_EXCLUDED and bool(poisson_data.get("lambda_placeholder_default")):
        _exclude_ah_from_best_bet("AH_DEFAULT_LAMBDA_EXCLUDED")
        _gate_reason_ah = _gate_reason_ah or "AH_DEFAULT_LAMBDA_EXCLUDED"
        conf_ah = 0.52
        result_ah["confidence"] = conf_ah
        result_ah["gated"] = True
        result_ah["gate_reason"] = _gate_reason_ah
        market_confs["asian_handicap"] = conf_ah
        logger.info(
            "[BB-Score] AH hard-excluded: λ DEFAULT_1.3 (rantai xG kosong, tanpa "
            "penyelamat DC-ratings) → model_pct konstan, bukan estimasi match",
        )

    # AH hard exclusions
    if _ah_line_abs >= 1.00:
        _exclude_ah_from_best_bet("LINE_DEPTH_AT_LEAST_ONE")
        logger.info(f"[BB-Score] AH hard-excluded: |line|={_ah_line_abs:.2f} ≥ 1.00 (29% win rate)")

    # |line| < 0.50 — gate 2026-09-22. Diukur pada permukaan yang BENAR-BENAR boleh
    # di-BB (yaitu |line|<1.00, bukan Away +0.50, ungated) supaya garis yang sudah
    # di-exclude kebijakan tidak mencemari angka — n=265, ROI −14,1%. Pecahannya:
    #   |line| 0.00–0.49 : n=212  ROI −19,6%  CI95 [−31,2%, −8,0%]  ← signifikan
    #   |line| 0.50–0.99 : n= 53  ROI  +7,6%  CI95 [−44,6%, +59,8%]
    # Negatif signifikan di KEDUA sisi (Away −22,6% [−39,7%,−5,5%]; Home −16,8%
    # [−32,7%,−1,0%]). Kejujuran yang wajib ikut: ini BUKAN pembuat value — sisa
    # permukaan cuma +7,6% pada n=53, tak terbukti. Yang dibeli adalah pembuangan
    # komponen yang TERBUKTI rugi. Dan kohort ini satu bookmaker (1xBet), jadi
    # gerbang cross_bookmaker tetap mustahil dipenuhi: "dibatasi", bukan "divalidasi".
    #
    # Beda dari exclusion garis lain (LINE_DEPTH_AT_LEAST_ONE, AWAY_PLUS_HALF) yang
    # hanya menambah `_BB_HARD_EXCLUDED`: gate ini JUGA men-set `gated`+conf 0.52,
    # pola `AH_NO_DIRECTIONAL_ADVANTAGE`. Alasannya bukan kosmetik — tanpa `gated`,
    # baris ini tetap masuk kohort forward-eval dan efek perubahannya tak bisa
    # diverifikasi dari tabel yang sama. Gate yang tak terukur adalah gate yang tak
    # bisa disalahkan.
    # Dipagari `ah_direction_policy == AH_DIRECTION_POLICY`, sama seperti gate
    # `AH_NO_DIRECTIONAL_ADVANTAGE` di atas: arm `legacy_underdog_diagnostic` ada
    # justru SUPAYA perilaku lama bisa direplay, jadi menambahkan gate BARU ke
    # dalamnya akan mencemari counterfactual yang jadi alasan keberadaannya. Bukti
    # n=212 di atas juga diukur dari pick PRODUKSI, bukan dari arm diagnostik.
    if (ah_direction_policy == AH_DIRECTION_POLICY
            and _AH_NEAR_LEVEL_GATE_CFG and _ah_line_abs < 0.50):
        _exclude_ah_from_best_bet("AH_NEAR_LEVEL_LINE_NO_EDGE")
        # Konvensi repo: alasan gate PERTAMA yang bertahan (`or`, sama seperti baris
        # 4710 dan sinkronisasi `gated` di akhir) — alasan yang sudah ada bisa lebih
        # spesifik, jadi jangan ditimpa. Jejak lengkapnya tetap ada di
        # `_ah_bb_exclusion_reasons`, yang berupa daftar.
        _gate_reason_ah = _gate_reason_ah or "AH_NEAR_LEVEL_LINE_NO_EDGE"
        conf_ah = 0.52
        result_ah["confidence"] = conf_ah
        result_ah["gated"] = True
        market_confs["asian_handicap"] = conf_ah
        logger.info(
            f"[AH-NearLevel] |line|={_ah_line_abs:.2f} < 0.50 → gate "
            f"(forward n=212 ROI −19.6%, CI95 [−31.2%, −8.0%])"
        )
    # Away +0.50 — exclusion BERTAHAN. 54,2% (n=227) dan ini garis .5: TAK ADA
    # half/push yang mungkin (`half=0` di audit), jadi angkanya identik di konvensi
    # kasar maupun stake-weighted. Exclusion-nya berdiri di atas ukuran yang benar.
    if _AH_SHALLOW_GATE_CFG and _ah_sel_str == "Away +0.50":
        _exclude_ah_from_best_bet("AWAY_PLUS_HALF")
        logger.info(f"[BB-Score] AH hard-excluded: Away +0.50 (54.2% stake-weighted, n=227)")

    # Away -0.25 — exclusion BERTAHAN. Sempat DICABUT lalu DIPULIHKAN di hari yang
    # sama (2026-08-07); jejaknya ditulis di sini supaya kesalahannya tak diulang.
    #
    # Koreksi konvensi half memang NYATA untuk garis ini: seri = half-loss (leg 0.0
    # push, leg −0.5 kalah) yang dicatat `AccuracyLog` sebagai kalah PENUH, dan garis
    # ini punya rasio half tertinggi di korpus (26,4% dari 736 baris). Efeknya +7,9pp.
    #
    # TAPI pencabutan itu diputuskan dari POPULASI YANG SALAH. Angka 63,8% berasal
    # dari `bb_prior_audit.py`, yang hanya mengukur prediksi yang JADI best_bet —
    # yaitu subset di mana AH sudah MEMENANGKAN argmax `_bb_scores`. Memakainya untuk
    # menyetel gate yang berjalan atas KANDIDAT (sebelum argmax) berarti mengkondisikan
    # pada hasil dari keputusan yang justru mau diinformasikan gate itu. Di populasi
    # yang benar — SEMUA prediksi AH ber-AccuracyLog, n=736, basis yang sama dengan
    # komentar `_AH_PRIOR` ("full AccuracyLog audit") — angkanya:
    #
    #     kasar (evaluator)  45,2%   → EXCLUDE
    #     stake-weighted     53,1%   → EXCLUDE juga (masih < 55%)
    #     (BB-only, MENYESATKAN)     63,8%
    #
    # Jadi koreksi konvensi menaikkannya, tapi tidak sampai melewati ambang. Exclusion
    # berdiri — kali ini di atas ukuran DAN populasi yang benar.
    #
    # Angka lama di komentar file ini sendiri saling bertentangan (52,9% n=170 di sini
    # vs 46,6% n=859 sepuluh baris di atas) — tanda ia memang tak pernah diukur ulang.
    #
    # Toggle tetap DIPISAH dari `AH_SHALLOW_GATE` (yang dulu mengontrol dua seleksi
    # sekaligus): pemisahan itu tetap benar karena buktinya beda KELAS — `Away +0.50`
    # convention-neutral (nol half), `Away -0.25` tidak. Set `AH_AWAY_M025_EXCLUDE=0`
    # untuk mematikannya tanpa ikut menyentuh `Away +0.50`.
    if _AH_AWAY_M025_EXCLUDE_CFG and _ah_sel_str == "Away -0.25":
        _exclude_ah_from_best_bet("AWAY_MINUS_QUARTER")
        logger.info(
            "[BB-Score] AH hard-excluded: Away -0.25 "
            "(53.1% stake-weighted, n=736 populasi penuh)"
        )

    # ── NT/WC-specific AH BB gates ─────────────────────────────────────────
    # Evidence: WC 2026 (20 AH picks, 9 losses). Tiga pola kegagalan spesifik NT:
    #
    # Gate NT-1 — Away underdog shallow line (+0.25/+0.50):
    #   WC2026 Away underdog +0.50: 1W/4L = 20%. DC-NT underestimate home margin;
    #   Away +0.50 hanya cover saat draw/away win — too shallow saat home wins by 1+.
    #   Home underdog +0.50 TIDAK kena gate (3W/0L — mereka sering menang matchnya).
    #
    # Gate NT-2 — model_pct < 62% di NT:
    #   WC2026 zone 55-60%: 5W/7L=42%; zone 60-65%: 3W/1L=75%.
    #   NT matches punya noise lebih tinggi (thin data, DC-NT blend) → conviction
    #   rendah tidak mengandung edge nyata. Threshold naik dari 55% ke 62%.
    #
    # Gate NT-3 — Short favorite line (-0.25/-0.50) dengan draw prob ≥ 20%:
    #   -0.25 = half-loss saat draw; -0.50 = full loss saat draw.
    #   WC2026: Iran -0.25 (pd=25%, drew 2-2), Portugal -0.50 (pd=22%, drew 1-1).
    #   pd ≥ 20% = draw sangat mungkin → garis pendek tidak terlindungi.
    #   -0.75 dikecualikan dari gate ini (high-fav, draw biasanya lebih jarang).
    from backend.core.config import _NT_COMPETITIONS as _NT_COMP_AH_BB
    _is_nt_ah_match = match_league in _NT_COMP_AH_BB
    if _is_nt_ah_match and "asian_handicap" not in _BB_HARD_EXCLUDED:
        _pd_ah = round(100.0 - ph - pa, 1)

        # Gate NT-1: Away underdog shallow line (positive line ≤ +0.50 for Away side)
        # Pakai tanda garis bukan is_ah_fav — is_ah_fav bisa berubah post-LLM-flip
        # dan menjadi tidak konsisten. Positive line = Away mendapat proteksi = underdog.
        _ah_line_val = float(best_ah_line) if best_ah_line else 0.0
        if (ah_side == "Away"
                and _ah_line_val > 0          # positive = Away underdog protection
                and _ah_line_val <= 0.50):
            _exclude_ah_from_best_bet("NT_AWAY_UNDERDOG_SHALLOW")
            logger.info(
                f"[AH-NT] BB exclude Gate NT-1: Away underdog {_ah_sel_str} "
                f"(WC2026 Away+0.25/+0.50: home fav wins by 1+ more than DC-NT predicts)"
            )

        # Gate NT-2: model_pct < 62% (applies to all NT AH picks)
        # DIMATIKAN bila NT_AH_GATES_OFF — audit leak-free: gate ini buang 24 AH yg menang 75%.
        elif best_ah_pct < 62.0 and not _nt_ah_off:
            _exclude_ah_from_best_bet("NT_MODEL_PCT_BELOW_62")
            logger.info(
                f"[AH-NT] BB exclude Gate NT-2: model_pct={best_ah_pct:.1f}%<62% "
                f"(WC2026 55-62% zone: 5W/7L=42%; NT noise too high for low conviction)"
            )

        # Gate NT-3: Short fav line + high draw probability
        elif (is_ah_fav
              and _ah_line_abs <= 0.50       # only -0.25 and -0.50 (not -0.75)
              and _pd_ah >= 20.0):
            _line_risk = "half-loss" if _ah_line_abs == 0.25 else "full loss"
            _exclude_ah_from_best_bet("NT_SHORT_FAV_HIGH_DRAW")
            logger.info(
                f"[AH-NT] BB exclude Gate NT-3: {_ah_sel_str} fav with pd={_pd_ah:.1f}%≥20% "
                f"(draw = {_line_risk}; WC2026: Iran -0.25 pd=25%, Portugal -0.50 pd=22% both drew)"
            )

    # AH Cover Form Gate — cover rate < 40% → hard exclude
    def _ah_cover_rate(form: list[dict] | None) -> float | None:
        if not form:
            return None
        evaluable = [r for r in form if r.get("ah_covered") is not None]
        if len(evaluable) < 3:
            return None
        wins = sum(1 for r in evaluable if r["ah_covered"] is True)
        return wins / len(evaluable)

    _sel_form = home_ah_form if ah_side == "Home" else away_ah_form
    _cover_rate = _ah_cover_rate(_sel_form)
    if _cover_rate is not None and _cover_rate < 0.40:
        # Carve-out (d): preserve AH jika multi-signal agreement kuat.
        # Motivasi: 30-match Championship re-cal — 7/12 BB-None match kena gate
        # cover-rate padahal triple AGREE + edge tinggi sering menang (mis. 19365
        # Birmingham -0.50 vs Wrexham, edge +9.6%, cover 33%, actual 2-0 covered).
        # Syarat: LLM AGREE AND edge ≥ 8.0% AND cover_rate ≥ 0.25 (tidak catastrophic).
        if _llm_ah_agree and edge_ah >= 8.0 and _cover_rate >= 0.25:
            logger.info(
                f"[BB-Score] AH cover-form bypass: AGREE + edge={edge_ah:+.1f}%≥8% + "
                f"cover={_cover_rate:.0%}≥25% → preserve AH"
            )
        elif _ah_flipped:
            # FLIP bypass: kalau sudah override direction via LLM (edge 5-8% bucket),
            # cover-form gate tidak applicable — cover rate dari margin-side form irrelevant.
            logger.info(
                f"[BB-Score] AH cover-form bypass: FLIP active (LLM direction override) → preserve AH"
            )
        else:
            _exclude_ah_from_best_bet("COVER_FORM_BELOW_40")
            logger.info(
                f"[BB-Score] AH hard-excluded: cover rate={_cover_rate:.0%} < 40% "
                f"(bypass syarat: AGREE={_llm_ah_agree}, edge={edge_ah:+.1f}%, flipped={_ah_flipped})"
            )

    # AH H2H Derby Check — < 33% cover → hard exclude
    if ah_side == "Home" and is_ah_fav and h2h:
        try:
            import math as _math
            _required_margin = _math.ceil(abs(float(best_ah_line)))
            _h2h_home = [
                m for m in h2h[:8]
                if m.get("home_team", "").lower() == home_team.lower()
                and m.get("home_score") is not None
                and m.get("away_score") is not None
            ]
            if len(_h2h_home) >= 3:
                _h2h_covered = sum(
                    1 for m in _h2h_home
                    if (int(m["home_score"]) - int(m["away_score"])) >= _required_margin
                )
                _h2h_rate = _h2h_covered / len(_h2h_home)
                if _h2h_rate < 0.33:
                    _exclude_ah_from_best_bet("H2H_COVER_BELOW_33")
                    logger.info(
                        f"[BB-Score] AH hard-excluded: H2H cover margin≥{_required_margin} "
                        f"only {_h2h_covered}/{len(_h2h_home)} ({_h2h_rate:.0%})"
                    )
        except (ValueError, TypeError):
            pass

    # ── BTTS prior ───────────────────────────────────────────────────────────
    # Yes path: conf ≥ 0.65 (unchanged, 68.1% actual, Wilson LB=0.57 n=72)
    # No  path: enable dengan genuine edge — 30-match Championship re-cal: BTTS No
    # di conf=0.52-0.57 dengan edge ≥ 3% menang 8/9 di BB-None pool. Defensive leagues
    # (Championship, Serie A, Bundesliga 2) = BTTS No lebih predictable dari Yes.
    # Syarat: edge ≥ 3% AND model_pct ≥ 58% (cegah pick weak-baseline, 50-58% zone).
    # Signal guard untuk No: butuh setidaknya satu konfirmasi empiris bahwa underdog
    # benar-benar tidak bisa cetak gol. Tanpa xGA DAN tanpa team BTTS rate history
    # (kasus NT/WC: xGA=0, btts_rate=None), model_pct dari Poisson saja tidak cukup —
    # DC-NT systematically underestimate λ_away → p_btts_yes rendah palsu.
    _btts_no_has_signal = (
        _has_xga                                               # xGA data tersedia (≥0.5)
        or (home_btts_rate is not None and away_btts_rate is not None)  # atau team BTTS rate dari form history
    )
    _btts_yes_eligible = (not _btts_is_gated and pick_btts == "Yes" and conf_btts >= 0.65)
    _btts_no_eligible  = (
        not _btts_is_gated
        and
        pick_btts == "No"
        and edge_btts >= 3.0
        and model_pct_btts >= 58.0
        and _btts_no_has_signal
    )
    if pick_btts == "No" and not _btts_no_has_signal:
        logger.info(
            f"[BTTS-NoSignal] No BB: xGA={_has_xga} (h={h_xga:.2f}/a={a_xga:.2f}), "
            f"btts_rate={'ok' if home_btts_rate is not None else 'None'} → "
            f"no empirical confirmation underdog can't score (NT/data-poor)"
        )
    _btts_bb_eligible = _btts_yes_eligible or _btts_no_eligible
    if _btts_yes_eligible:
        _btts_prior = 0.57   # Wilson LB (n=72)
    elif _btts_no_eligible:
        _btts_prior = 0.53   # conservative — n=9 observed 89%, LB lebih rendah
    else:
        _btts_prior = 0.0
    if not _btts_bb_eligible:
        _BB_HARD_EXCLUDED.add("btts")

    # ── Double Chance BB eligibility ──────────────────────────────────────────
    # Prior empiris dari replay 1x2 (bb_prior_dc.py, n~1.6k/selection, Wilson LB):
    #   1X (saat pick Home) = 82.1% → LB 0.80; X2 (saat pick Away) = 69.7% → LB 0.68.
    # TAPI hit-rate tinggi ≠ +EV (DC cover 2/3 outcome → odds rendah). EDGE FLOOR
    # KETAT 5% (vs O/U ~1.5%): low-odds butuh edge lebih besar utk +EV. DC coherent
    # biasanya edge rendah/negatif (versi-aman favorit dihargai mahal) → praktis
    # hanya masuk BB saat DC benar-benar underpriced (rare, tapi di situ genuine kuat).
    # AUDIT 2026-08-17: floor ini terbukti BERBALIK — ia meloloskan separuh yang
    # kalah (edge ≥5: hit 50,0%, ROI harga-nyata −22,4%) dan membuang separuh
    # yang menang (edge <5: hit 90,7%). `double_chance` karena itu masuk
    # `POLICY_EXCLUDED_MARKETS`; bukti lengkap + alasan kenapa floor-nya TIDAK
    # sekadar dibalik ada di sana. Blok ini dipertahankan sebagai perilaku arm
    # legacy (`DC_BEST_BET_LEGACY=1`), bukan kode mati.
    _DC_PRIOR = {"1X": 0.80, "X2": 0.68, "12": 0.62}
    _DC_EDGE_FLOOR = 5.0
    _dc_prior = _DC_PRIOR.get(_dc_pick, 0.60)
    if "double_chance" in POLICY_EXCLUDED_MARKETS:
        # Sudah ter-exclude sejak awal oleh kebijakan. Jangan cetak alasan EDGE
        # di sini: ia akan menyalahkan angka yang bukan penyebabnya, dan audit
        # korpus berikutnya akan salah membaca kenapa DC tak pernah jadi BB.
        logger.info(
            "[BB-Score] DoubleChance hard-excluded: POLICY_EXCLUDED_MARKET "
            "(audit 2026-08-17: edge-floor terbalik; DC_BEST_BET_LEGACY=1 utk arm lama)"
        )
    elif _dc_edge < _DC_EDGE_FLOOR:
        _BB_HARD_EXCLUDED.add("double_chance")
        logger.info(
            f"[BB-Score] DoubleChance hard-excluded: edge={_dc_edge:+.1f}% < floor "
            f"{_DC_EDGE_FLOOR:.1f}% (hit-rate tinggi tapi tak underpriced → bukan +EV)"
        )

    # ── Compute BB scores ────────────────────────────────────────────────────
    _bb_scores = {}
    for _mk in ("over_under", "asian_handicap", "btts", "double_chance"):
        if _mk in _BB_HARD_EXCLUDED:
            continue
        _conf = market_confs.get(_mk, 0)
        if _mk == "over_under":
            _prior = _ou_prior
        elif _mk == "asian_handicap":
            _prior = _ah_prior
        elif _mk == "double_chance":
            _prior = _dc_prior
        else:
            _prior = _btts_prior
        _bb_scores[_mk] = _conf * _prior

    # Cup confidence floor: score must reach conf ≥ 0.60 equivalent
    # FIX audit #8 (moderate, 2026-07-03): `or _bb_scores` dulu membatalkan floor
    # ini sendiri — kalau tak ada market yang lolos 0.60, fallback ke pool PRA-floor
    # (persis kondisi yang mau dicegah floor). Floor sekarang benar-benar exclude;
    # dict kosong ditangani oleh cabang `if _bb_scores: ... else: best_mkt = None`
    # di bawah (sudah ada, tak perlu fallback tambahan).
    if cup_context or _uefa_policy:
        _bb_scores = {mk: s for mk, s in _bb_scores.items() if market_confs.get(mk, 0) >= 0.60}

    logger.info(
        f"[BB-Score] scores: "
        + ", ".join(f"{mk}={s:.4f} (conf={market_confs.get(mk, 0):.3f}×prior={s / max(market_confs.get(mk, 0), 0.01):.3f})"
                    for mk, s in sorted(_bb_scores.items(), key=lambda x: -x[1]))
    )

    if _bb_scores:
        best_mkt = max(_bb_scores, key=_bb_scores.get)
    else:
        # Semua market eligible di-exclude → tidak ada best bet yang layak
        # Fallback lama bypass _BB_HARD_EXCLUDED → produksi BTTS No/O/U floored sbg BB (38% acc)
        best_mkt = None
        logger.info("[BB-Score] All scored markets excluded — no best bet output")

    # ── Minimum conviction gate untuk Best Bet ────────────────────────────────
    # Skip Best Bet jika market terpilih tidak punya signal genuine:
    # conf=0.52 (global floor) DAN edge <10% → pick ini hanyalah "tidak ada yang lebih baik",
    # bukan genuine edge. Dari backtest 13 match: AH conf=52% → 2/5 = 40% (di bawah random).
    # Gate: conf ≤ 0.52 AND edge < 5.0% → null-kan best_bet.
    # (Turun dari 10% → 5% karena 30-match Championship re-cal: edge 5-9% winners
    # rate 14/17 = 82% di BB-None cases — terlalu banyak sinyal genuine hilang.)
    if best_mkt is not None:
        _bb_conf  = market_confs.get(best_mkt, 0)
        _bb_edge  = market_edges.get(best_mkt, 0)
        # Audit kelas-2: syarat "edge ≥ 5 menyelamatkan dari null" menuntut edge vs
        # PASAR riil. BTTS adalah satu-satunya market yang edge-nya sengaja tetap
        # vs baseline (KEEP-FLAGGED) → utk cek ini edge efektifnya 0.
        if best_mkt == "btts" and not _btts_has_real_odds and not _EDGE_NOODDS_LEGACY:
            _bb_edge = 0.0
        if _bb_conf <= 0.52 and _bb_edge < 5.0:
            logger.info(
                f"[BB-MinConv] {best_mkt} conf={_bb_conf:.2f}≤0.52 + edge={_bb_edge:+.1f}%<5% "
                f"→ no genuine signal, best_bet nulled"
            )
            best_mkt = None

    # ── Edge-based fallback ──────────────────────────────────────────────────
    # Kalau best_mkt masih None, cari market eligible dengan positive-edge terkuat.
    # Per-market edge threshold (cross-league 50-match re-cal):
    #   AH:   5.0% — pure accuracy 74% konsisten 4/5 liga, signal robust
    #   O/U:  8.0% — pure accuracy 60%, BB 50% di 5% threshold = coin flip.
    #                O/U lebih sensitive ke lambda error dibanding AH (margin).
    #                Tighten khusus O/U agar hanya high-edge yang lolos.
    #   BTTS: 5.0% — limited sample, match AH
    # Semua syarat plus: market ∉ _BB_HARD_EXCLUDED AND model_pct ≥ 60%.
    _FALLBACK_EDGE = {"asian_handicap": 5.0, "over_under": 8.0, "btts": 5.0}
    if best_mkt is None:
        _fallback_candidates = []
        for _mk in ("asian_handicap", "over_under", "btts"):
            if _mk in _BB_HARD_EXCLUDED:
                continue
            # Audit kelas-2: fallback ini berlabel "edge-based" → edge-nya wajib vs
            # pasar riil. AH/O-U otomatis (edge no-odds sudah 0 < threshold); BTTS
            # edge-nya sengaja tetap vs baseline (KEEP-FLAGGED) → guard eksplisit.
            if _mk == "btts" and not _btts_has_real_odds and not _EDGE_NOODDS_LEGACY:
                continue
            _c = market_confs.get(_mk, 0)
            _e = market_edges.get(_mk, 0)
            if _mk == "asian_handicap":
                _p = best_ah_pct
            elif _mk == "over_under":
                _p = best_ou_model_pct
            else:
                _p = model_pct_btts
            if _e >= _FALLBACK_EDGE[_mk] and _p >= 60.0:
                _fallback_candidates.append((_mk, _e, _c, _p))
        if _fallback_candidates:
            _fallback_candidates.sort(key=lambda x: -x[1])
            best_mkt = _fallback_candidates[0][0]
            logger.info(
                f"[BB-Fallback] edge-based pick: {best_mkt} "
                f"edge={_fallback_candidates[0][1]:+.1f}% conf={_fallback_candidates[0][2]:.2f} "
                f"pct={_fallback_candidates[0][3]:.1f}% "
                f"(candidates={[(c[0], round(c[1],1)) for c in _fallback_candidates]})"
            )

    # ── EU HDP fallback rescue untuk BB-None ──
    # Revalidasi 2026-07-27 (audit kelas-2, korpus 3.643 prediksi EU + 114 BB EU):
    #   - "69-72% hit di garis +1" TEREPLIKASI (BB-None +1: 336/465 = 72.3%) TAPI
    #     itu properti struktural garis safety (menang∪seri favorit), BUKAN bukti
    #     +EV — di harga riil +1 (implied 61-85%) hit segitu ≈ break-even; korelasi
    #     edge↔menang r=−0.12. Klaim lama "EU overall 71% highest market" RUNTUH
    #     di korpus penuh (61.2%; garis −1 cuma 31.9%).
    #   - 105/114 BB EU historis lahir dari edge-vs-KONSTANTA (rezim no-odds).
    # Pasca kelas-2: edge_eu = 0 bila anchor non-real → rescue ini mati struktural
    # di no-odds (by design, EU tak punya prior conf×prior); hanya fire pada edge
    # RIIL. Guard `_eu_edge_capped`: EdgeCap men-set conf 0.55 == ambang ≥0.55
    # (inklusif) → tanpa guard, edge ekstrem justru lolos rescue.
    if best_mkt is None:
        _eu_pct = best_eu_pct_val
        _eu_edge = edge_eu
        _eu_conf = market_confs.get("eu_handicap", 0)
        # Flip picks: threshold diturunkan ke 45% (market-structure correction, bukan direction bet)
        _eu_pct_threshold = 45.0 if _eu_flip_applied else 60.0
        _eu_edge_threshold = 5.0 if _eu_flip_applied else 3.0  # ketat sedikit utk flip
        if (_eu_pct >= _eu_pct_threshold and _eu_edge >= _eu_edge_threshold
                and _eu_conf >= 0.55 and not _eu_edge_capped):
            best_mkt = "eu_handicap"
            logger.info(
                f"[BB-Fallback] EU HDP rescue: {market_selections['eu_handicap']} "
                f"pct={_eu_pct:.1f}% edge={_eu_edge:+.1f}% conf={_eu_conf:.2f} "
                f"({'flip-pick threshold 45%' if _eu_flip_applied else 'real-edge only sejak 2026-07-27'})"
            )

    # Audit kelas-2: BB yang lolos via conf×prior di rezim no-odds bukan "value bet"
    # — tak ada kuotasi pasar, edge-nya 0/vs-baseline. Frasa "Best edge: +0.0%"
    # menyesatkan → dilabeli jujur sebagai conviction pick. Peta realness per market
    # (BTTS sengaja KEEP-FLAGGED: edge-nya vs baseline, tetap bukan pasar).
    _bb_edge_is_real = {
        "over_under":     _ou_has_real_odds,
        "asian_handicap": _ah_has_real_odds,
        "btts":           _btts_has_real_odds,
        "eu_handicap":    _eu_has_exact_quote,
        "double_chance":  bool(_dc_odds),
        "1x2":            bool(h2h_odds),
    }

    def _bb_label(mkt: str) -> str:
        return "Best edge" if _bb_edge_is_real.get(mkt, True) else "Conviction pick (tanpa kuotasi pasar)"

    if best_mkt is None:
        best_bet = None
    else:
        best_bet = {
            "market":     best_mkt,
            "selection":  market_selections[best_mkt],
            "confidence": market_confs[best_mkt],
            "edge":       market_edges[best_mkt],
            "reasoning":  (
                f"{_bb_label(best_mkt)}: {market_selections[best_mkt]} → {market_edges[best_mkt]:+.1f}% "
                f"(conf={market_confs[best_mkt]:.2f})"
            ),
        }

    logger.info(
        f"[PySelect] 1X2={pick_1x2}({model_pct_1x2:.1f}%) "
        f"OU={ou_dir}{best_ou_line}({best_ou_model_pct:.1f}%) "
        f"AH={ah_side}{best_ah_line}({best_ah_pct:.1f}%) "
        f"EU={eu_side}{best_eu_line_fmt}({best_eu_pct_val:.1f}%) "
        f"BTTS={pick_btts}(pYes={_p_btts_yes:.1f}%{'' if pick_btts == 'Yes' else f'/pNo={model_pct_btts:.1f}%'}) | "
        + (f"best={best_mkt} edge={market_edges[best_mkt]:+.1f}%" if best_mkt else "best=None (all excluded)")
    )
    # ── Platt calibration: remap REPORTED confidence → calibrated P(correct) ──
    # Di-apply SETELAH best_bet dipilih (yang pakai raw conf × prior) → TIDAK
    # mengubah pick atau market best_bet; hanya bikin confidence yang dilaporkan
    # jujur (kalibrasi per-market dari AccuracyLog, fit via POST /api/calibration/fit).
    # No-op per market bila platt_coefficients.json belum punya market itu.
    # Hard caps + global floor di bawah me-rebound nilai terkalibrasi (lihat komentar).
    # ── Minimum pick odds filter (risk/reward gate) ──────────────────────────
    # AH, O/U, BTTS, EU: odds < _MIN_PICK_ODDS (default 1.30) → short-priced,
    # absolute EV terlalu kecil walau ada edge. 1x2 dan DC tidak difilter.
    def _pick_raw_odds(market: str, side: str | None = None) -> float | None:
        """Ambil raw odds bookmaker untuk pick terpilih."""
        mo = market_odds or {}
        if market == "over_under":
            try:
                _quote = resolve_totals_quote(
                    float(best_ou_line),
                    ou_dir,
                    mo.get("totals"),
                    mo.get("totals_lines"),
                )
                if _quote["executable"]:
                    return round(float(_quote["raw_odds"]), 3)
            except (TypeError, ValueError):
                pass
        elif market == "asian_handicap":
            _quote = resolve_ah_quote(
                ah_side,
                best_ah_line,
                mo.get("spreads"),
                mo.get("spreads_lines"),
            )
            if _quote["executable"]:
                return round(float(_quote["raw_odds"]), 3)
        elif market == "btts":
            b = mo.get("btts") or {}
            return b.get("home_odds" if pick_btts == "Yes" else "away_odds")
        elif market == "eu_handicap":
            # +1/DC, legacy 0/1x2, dan -1/-2/AH half-line all have an exact
            # equivalent single-market contract.  The shared resolver keeps
            # MinOdds aligned with selector and value-bet actionability.
            if eu_quote.get("executable") and eu_quote.get("raw_odds") is not None:
                return float(eu_quote["raw_odds"])
        return None

    _min_odds_gates = {
        "over_under":    ("over_under",    None),
        "asian_handicap": ("asian_handicap", None),
        "btts":          ("btts",           None),
        "eu_handicap":   ("eu_handicap",    None),
    }
    _mkt_results_map = {
        "over_under":    result_ou,
        "asian_handicap": result_ah,
        "btts":          result_btts,
        "eu_handicap":   result_eu,
    }
    _gate_reason_minodds: dict[str, str] = {}
    _minodds_gated: set[str] = set()
    for _mkt_key, (_mkt_name, _side) in _min_odds_gates.items():
        _mres = _mkt_results_map[_mkt_key]
        if _mres.get("gated"):  # sudah di-gate sebelumnya → skip
            continue
        _raw = _pick_raw_odds(_mkt_name, _side)
        if _raw is not None and _raw < _MIN_PICK_ODDS:
            _reason = (
                f"MinOdds: pick odds {_raw:.3f} < {_MIN_PICK_ODDS:.2f} "
                f"(implied >{1/_MIN_PICK_ODDS*100:.0f}%, risk/reward tidak layak)"
            )
            if _mkt_key == "over_under":
                _gate_reason_ou = _gate_reason_ou or _reason
            elif _mkt_key == "asian_handicap":
                _gate_reason_ah = _gate_reason_ah or _reason
            elif _mkt_key == "eu_handicap":
                _gate_reason_eu = _gate_reason_eu or _reason
            elif _mkt_key == "btts":
                _gate_reason_minodds["btts"] = _reason
            # FIX audit #1 (2026-07-03): dulu hanya set reason TANPA collapse conf →
            # flag `gated` (syarat conf ≤0.521) tak pernah fire utk OU/AH/EU → gate
            # no-op total & best_bet bisa tetap di pick odds <1.30 (justru kasus yang
            # mau dicegah filter risk/reward ini). Kini conf di-collapse ke 0.52
            # (struktural, konsisten cabang BTTS) + mirror ke market_confs agar
            # rescue path downstream (NT guard EU rescue / NT-λ-DIV reselect) tidak
            # baca conf stale pra-gate.
            if _mres.get("confidence", 0) > 0.52:
                _mres["confidence"] = 0.52
            market_confs[_mkt_key] = min(market_confs.get(_mkt_key, 0.52), 0.52)
            _minodds_gated.add(_mkt_key)
            logger.info(f"[MinOdds] {_mkt_key} {_raw:.3f} < {_MIN_PICK_ODDS:.2f} → gated")

    # Apply BTTS min-odds gate. Preserve an earlier BTTS structural reason instead
    # of overwriting it; the complete ordered list remains in ``gate_reasons``.
    if "btts" in _gate_reason_minodds:
        _r_btts = _gate_reason_minodds["btts"]
        result_btts["confidence"] = min(result_btts.get("confidence", 0.52), 0.52)
        result_btts["gated"] = True
        result_btts["gate_reason"] = result_btts.get("gate_reason") or _r_btts
        result_btts["gate_reasons"] = [
            *(result_btts.get("gate_reasons") or []),
            *([] if _r_btts in (result_btts.get("gate_reasons") or []) else [_r_btts]),
        ]

    # FIX audit #1: best_bet di pick short-priced → re-select dari _bb_scores tanpa
    # market ter-gate MinOdds (minconv gate identik seleksi awal); tanpa kandidat → null.
    if best_bet and best_bet.get("market") in _minodds_gated:
        _old_bb_mkt = best_bet.get("market")
        _bb_scores_mo = {mk: s for mk, s in _bb_scores.items() if mk not in _minodds_gated}
        _new_mo_mkt = max(_bb_scores_mo, key=_bb_scores_mo.get) if _bb_scores_mo else None
        if _new_mo_mkt is not None:
            _nmc = market_confs.get(_new_mo_mkt, 0)
            _nme = market_edges.get(_new_mo_mkt, 0)
            if _nmc <= 0.52 and _nme < 5.0:
                _new_mo_mkt = None
        if _new_mo_mkt is not None:
            best_mkt = _new_mo_mkt
            best_bet = {
                "market":     best_mkt,
                "selection":  market_selections[best_mkt],
                "confidence": market_confs[best_mkt],
                "edge":       market_edges[best_mkt],
                "reasoning":  (
                    f"{_bb_label(best_mkt)}: {market_selections[best_mkt]} → {market_edges[best_mkt]:+.1f}% "
                    f"(conf={market_confs[best_mkt]:.2f}) "
                    f"[MinOdds-reselect: {_old_bb_mkt} pick odds <{_MIN_PICK_ODDS:.2f}]"
                ),
            }
            logger.info(
                f"[MinOdds] best_bet {_old_bb_mkt} short-priced → re-selected {best_mkt} "
                f"{market_selections[best_mkt]} (edge={market_edges[best_mkt]:+.1f}%)"
            )
        else:
            logger.info(
                f"[MinOdds] best_bet {_old_bb_mkt} short-priced, "
                f"no eligible fallback → best_bet=None"
            )
            best_bet = None
            best_mkt = None

    # Flag `gated` terstruktur — bedakan "collapse 0.52 oleh gate" (sinyal
    # struktural: excluded dari BB, angka BUKAN estimasi terkalibrasi) dari
    # "memang lemah/floored". Hanya bila reason ada DAN conf masih ≤0.52
    # (boost pasca-gate, mis. CAI/TCI, membatalkan flag).
    for _gres, _greason in ((result_1x2, None), (result_ou, _gate_reason_ou),
                            (result_ah, _gate_reason_ah), (result_eu, _gate_reason_eu),
                            (result_btts, result_btts.get("gate_reason")),
                            (result_double_chance, None)):
        _is_g = bool(_gres.get("gated")) or (
            bool(_greason) and (_gres.get("confidence") or 1.0) <= 0.521
        )
        _gres["gated"] = _is_g
        if _is_g:
            _gres["gate_reason"] = _gres.get("gate_reason") or _greason
            _marker = f"[GATED: {_gres.get('gate_reason')}]"
            if _marker not in (_gres.get("reasoning") or ""):
                _gres["reasoning"] = (_gres.get("reasoning") or "") + f" {_marker}"

    # Simpan RAW confidence (pre-Platt) per market — dipersist ke kolom
    # Prediction.raw_confidence; refit Platt fit di nilai ini (anti double-cal).
    for _rres in [result_1x2, result_ou, result_ah, result_eu, result_btts, result_double_chance]:
        _rres["raw_confidence"] = _rres.get("confidence")
    if best_bet:
        best_bet["raw_confidence"] = best_bet.get("confidence")

    try:
        from backend.core.eval.calibration import load_platt_coeffs as _load_platt
        _platt = _load_platt()
    except Exception:
        _platt = {}
    # 1x2 DIKECUALIKAN dari remap Platt: koefisien fit (a≈0.91, b≈-0.47) memetakan
    # SELURUH rentang tier [0.52–0.76] ke ~[0.50–0.55] → setelah floor 0.52 confidence
    # 1x2 kolaps flat (non-informatif), terlepas dari prob/edge. accuracy_before==after
    # (0.481) membuktikan remap ini nol diskriminasi = destruktif, bukan kalibratif.
    # tier-conf (_calibrate_confidence) sudah monoton di prob+edge → dipertahankan apa
    # adanya. raw_confidence 1x2 (=tier) tetap dipersist → refit Platt ke depan punya
    # datanya; aktifkan lagi via _PLATT_EXCLUDE bila coeff baru benar-benar kalibratif.
    # `eu_handicap` DICABUT dari remap (2026-07-29) — koefisien a=5.4305 b=-2.6257
    # (fit 2026-06-09, n=4548) terukur MERUGIKAN di korpus ber-`raw_confidence`
    # (n=184): reliability Murphy 0.0035→0.0079, ECE 0.0582→0.0833, dan bias mean
    # 0.000→+0.037 (raw 0.630 vs aktual 0.630 → displayed 0.668). Slope 5.43 itu
    # sangat curam: ia meregangkan rentang raw [0.52-0.76] jadi [0.55-0.82] sehingga
    # EU jadi market paling OVER-confident. Raw lebih terkalibrasi daripada hasil
    # remap-nya → mencabut lebih baik daripada membiarkan.
    # Alasan kedua (struktural): EU melewati DUA cutover SESUDAH fit itu — seleksi
    # pct-target (2026-07-27, audit kelas-2) dan garis 0 di-retire (2026-07-28) —
    # jadi koefisiennya mengkalibrasi aturan keputusan yang sudah tak ada.
    # BATAS BUKTI yang harus disadari: hanya 5 baris EU pasca-cutover yang sudah
    # terevaluasi, jadi kerugian di atas terukur di korpus PRA-cutover (era yang
    # berbeda dari era fit-nya, karena `raw_confidence` baru ada sejak 2026-06-12).
    # Koefisiennya SENGAJA dibiarkan di `platt_coefficients.json` (pola sama 1x2):
    # menghapusnya dari file tak menolong — `fit_platt_scaling` berikutnya akan
    # me-refit dan menghidupkannya lagi diam-diam, sementara pengecualian di sini
    # bertahan lintas refit. Aktifkan lagi hanya bila koefisien BARU terbukti
    # kalibratif di korpus pasca-cutover.
    # `over_under` SENGAJA TETAP di-remap — diverifikasi OOS 2026-09-25 (split
    # kronologis 50/50, 70/30, 80/20 di korpus raw-confidence, n≈4.291): remap
    # tersimpan (a=2.10, b=-0.63) menurunkan ECE 0,056-0,102 (raw) → 0,008-0,016,
    # tak mengubah satu pun keputusan (acc@0.5 identik). Raw confidence O/U
    # miscalibrated (overconfident di rentang atas); mengecualikan O/U dari
    # remap akan MEMPERBURUK kalibrasi. Jangan bingung dengan catatan
    # "Platt OOS ingin a=0,10" di blok lambda-sweep: itu merujuk rescale
    # PROBABILITAS model (domain lain), bukan remap confidence ini.
    _PLATT_EXCLUDE = {"1x2", "eu_handicap"}
    if _platt:
        def _platt_cal(_c, _mk):
            _co = _platt.get(_mk)
            if _c is None or not _co or _mk in _PLATT_EXCLUDE:
                return _c
            _z = max(-20.0, min(20.0, _co.get("a", 1.0) * float(_c) + _co.get("b", 0.0)))
            return round(1.0 / (1.0 + math.exp(-_z)), 3)
        for _pm, _pres in (("1x2", result_1x2), ("over_under", result_ou),
                           ("asian_handicap", result_ah), ("eu_handicap", result_eu),
                           ("btts", result_btts), ("double_chance", result_double_chance)):
            _pres["confidence"] = _platt_cal(_pres.get("confidence"), _pm)
        if best_bet and best_mkt:
            best_bet["confidence"] = _platt_cal(best_bet.get("confidence"), best_mkt)
        logger.info(f"[Platt] calibration applied (excl {sorted(_PLATT_EXCLUDE)}) — picks/best_bet unchanged")

    # ── Re-enforce hard caps after calibration ──────────────────────────────────
    # Platt/hand-tuned calibration bisa override hard epistemic caps
    # (NT=0.57, early-season=0.60, data-poor=0.62) yang sudah di-set sebelumnya.
    # Re-apply di sini agar nilai final tetap menghormati batas tersebut.
    _hard_cap_val: float | None = None
    if _nt_cap is not None:
        _hard_cap_val = _nt_cap
    elif _is_data_poor:
        _hard_cap_val = 0.62
    elif _min_matches is not None and _min_matches < 10:
        _hard_cap_val = 0.60
    if _hard_cap_val is not None:
        for _hres in [result_1x2, result_ou, result_ah, result_eu, result_btts, result_double_chance]:
            if _hres.get("confidence", 0) > _hard_cap_val:
                _hres["confidence"] = _hard_cap_val
        if best_bet and best_bet.get("confidence", 0) > _hard_cap_val:
            best_bet["confidence"] = _hard_cap_val
        logger.debug(f"[HardCap] Post-Platt re-enforce cap={_hard_cap_val} for '{match_league}'")

    # Plafon PER-MARKET (EdgeCap, Cup-E) — dulu TIDAK ikut di-re-apply di sini,
    # sehingga Platt meregangkannya kembali dan capnya lenyap dari angka yang
    # dilaporkan (lihat catatan di titik pencatatannya). BB tak terpengaruh:
    # best_bet di-skor PRA-Platt dari conf_* yang sudah ter-cap (audit #7), jadi
    # perubahan ini menyentuh nilai yang DITAMPILKAN/DISIMPAN saja.
    _mkt_result_map = {
        "1x2": result_1x2, "over_under": result_ou, "asian_handicap": result_ah,
        "eu_handicap": result_eu, "btts": result_btts,
        "double_chance": result_double_chance,
    }
    for _cm, _cv in _post_platt_market_caps.items():
        _cres = _mkt_result_map.get(_cm)
        if _cres is not None and _cres.get("confidence", 0) > _cv:
            logger.info(
                f"[MarketCap] Post-Platt re-enforce {_cm}: "
                f"{_cres['confidence']:.3f} → {_cv:.2f}"
            )
            _cres["confidence"] = _cv
        # best_bet menyimpan SALINAN confidence (bukan referensi) → ikut di-clamp
        # supaya `best_bet.confidence` tak pernah melebihi `markets.<mkt>.confidence`
        # untuk market yang sama; ketidaksinkronan itu persis cacat audit #7.
        if (best_bet and best_bet.get("market") == _cm
                and best_bet.get("confidence", 0) > _cv):
            best_bet["confidence"] = _cv

    # ── Global confidence floor ──────────────────────────────────────────────
    # Phase D validation (980 match): conf<0.50 won 61% — systematic under-confidence.
    # No prediction should report confidence below 0.52 (≈ barely predictive).
    _GLOBAL_CONF_FLOOR = 0.52
    for _fres in [result_1x2, result_ou, result_ah, result_eu, result_btts, result_double_chance]:
        if _fres.get("confidence", 1.0) < _GLOBAL_CONF_FLOOR:
            _fres["confidence"] = _GLOBAL_CONF_FLOOR
    if best_bet and best_bet.get("confidence", 1.0) < _GLOBAL_CONF_FLOOR:
        best_bet["confidence"] = _GLOBAL_CONF_FLOOR

    _final_markets = {
        "1x2":            result_1x2,
        "btts":           result_btts,
        "over_under":     result_ou,
        "asian_handicap": result_ah,
        "eu_handicap":    result_eu,
        "double_chance":  result_double_chance,
    }
    _final_markets, best_bet = _apply_unreliable_league_policy(
        _final_markets, match_league, best_bet
    )

    # ── NT x-confed market-divergence guard (audit 15769) ─────────────────────
    # Dua pemicu, dua sebab, satu efek (cap conf + suppress value-bet + null BB):
    #  (A) nt_market_anchored — λ DC-NT sudah di-shrink ke pasar (llm_service,
    #      cacat #1): arah SEKARANG koheren (1x2/AH/EU/DC searah pasar), TAPI kita
    #      sudah memvonis model tak reliabel utk fixture ini → tetap no-bet (residual
    #      edge = noise, mis. BTTS cup-rho). Inilah jalur utama 15769.
    #  (B) nt_label_deferred — [0.6a] defer arah 1x2 ke LLM+pasar di jalur NO-LADDER
    #      (λ pasar tak bisa diturunkan): 1x2 koheren ke pasar tapi EU/O-U/BTTS masih
    #      DC-NT → no-bet (cacat #3 review: tutup celah 10-15pp di jalur fallback).
    #  (C) divergence fallback — λ TIDAK ter-anchor & 1x2 masih divergen ≥15pp dari
    #      pasar (mis. LLM-off backtest) → phantom edge, suppress.
    # Value-bet flag (is_value_bet) di-suppress terpisah di detect_value_bets via
    # tag [NT-MKT-ANCHOR/NT-MKT-DEFER/NT-XCONF-DIVERGENCE] di reasoning (authoritative).
    _nt_anchored = bool(poisson_data.get("nt_market_anchored"))
    _mkt_hda = None
    _h2h_imp = (market_odds or {}).get("h2h") or {}
    if _h2h_imp.get("implied_home") is not None and _h2h_imp.get("implied_away") is not None:
        _mkt_hda = {
            "Home": float(_h2h_imp["implied_home"]) * 100,
            "Draw": float(_h2h_imp.get("implied_draw", 0.0)) * 100,
            "Away": float(_h2h_imp["implied_away"]) * 100,
        }
    _model_hda = {"Home": ph, "Draw": pd_, "Away": pa}
    # Hanya hitung divergence kalau belum di-trigger anchor/defer (hindari kerja sia2)
    _nt_div_fired, _nt_div_pp = (
        (False, 0.0) if (_nt_anchored or _nt_label_deferred)
        else nt_xconf_market_divergence(home_team, away_team, match_league, _model_hda, _mkt_hda)
    )
    if _nt_anchored or _nt_label_deferred or _nt_div_fired:
        if _nt_anchored:
            _note = (f" [NT-MKT-ANCHOR: λ di-anchor ke pasar (DC-NT lawan pasar likuid) → "
                     f"arah koheren tapi model≈pasar/tak reliabel → no-bet, conf cap {_NT_DIV_CONF_CAP}]")
            _why = "λ anchored to market"
        elif _nt_label_deferred:
            _note = (f" [NT-MKT-DEFER: 1x2 di-defer ke konsensus LLM+pasar (no-ladder) → "
                     f"EU/O-U/BTTS masih DC-NT → no-bet, conf cap {_NT_DIV_CONF_CAP}]")
            _why = "label-defer (no-ladder)"
        else:
            _mf = max(_model_hda, key=_model_hda.get)
            _note = (f" [NT-XCONF-DIVERGENCE: model {_mf}={_model_hda[_mf]:.1f}% "
                     f"{_nt_div_pp:+.1f}pp di atas pasar → phantom edge; conf cap "
                     f"{_NT_DIV_CONF_CAP}, value-bet di-suppress (arah tak diubah)]")
            _why = f"divergence {_nt_div_pp:+.1f}pp"
        # #1 MARKET-FAMILY-SPECIFIC: divergence = sinyal ARAH → SIDE selalu suppress.
        # TOTAL per-market: suppress bila (a) λ-totals masih DC-NT un-anchored (case
        # B/C = phantom-edge risk), ATAU (b) submodel totals MARKET ITU rapuh (#2).
        # Case A (anchored) + submodel agree → sinyal totals bisa genuine (GAP shot-
        # process, Wheatcroft) → PERTAHANKAN. O/U & BTTS dinilai TERPISAH (decoupled).
        # EU flip exception: jika pick EU hasil flip min-odds (sisi lawan, counter-
        # direction), sinyal bukan dari model direction melainkan odds-correction →
        # perlakukan seperti totals (hanya suppress jika edge negatif, bukan by default).
        _suppressed = set(_SIDE_FAMILY)
        if _eu_flip_applied and edge_eu > 0 and _gate_reason_eu is None:
            _suppressed.discard("eu_handicap")
            logger.info(
                f"[NT-Guard] EU flip exempted dari suppression: "
                f"counter-direction pick {eu_side}+1 edge={edge_eu:+.1f}% (market-structure, bukan model-dir)"
            )
        if (not _nt_anchored) or _ou_dis_lvl > 0:
            _suppressed.add("over_under")
        if (not _nt_anchored) or _btts_dis_lvl > 0:
            _suppressed.add("btts")
        _suppress_totals = bool(_TOTAL_FAMILY & _suppressed)
        _retained = _TOTAL_FAMILY - _suppressed
        _retain_note = (" [NT-GUARD: totals DIPERTAHANKAN — λ anchored & submodel "
                        "(Poisson/GAP) agree → sinyal totals bukan phantom arah]")
        for _mk, _dres in _final_markets.items():
            if not isinstance(_dres, dict):
                continue
            if _mk in _suppressed:
                if (_dres.get("confidence") or 0.0) > _NT_DIV_CONF_CAP:
                    _dres["confidence"] = _NT_DIV_CONF_CAP
                # Cacat #4: mirror cap ke raw_confidence (pola _apply_unreliable_league_policy)
                # — no-bet struktural, BUKAN kalibrasi → korpus refit Platt jangan lihat raw
                # uncapped (mis. 0.62) utk match yg sengaja kita distrust.
                if (_dres.get("raw_confidence") or 0.0) > _NT_DIV_CONF_CAP:
                    _dres["raw_confidence"] = _NT_DIV_CONF_CAP
                _dres["nt_xconf_divergence"] = True   # → detect_value_bets suppress per-market
                _dres["reasoning"] = (_dres.get("reasoning") or "") + _note
            elif _mk in _retained:
                _dres["reasoning"] = (_dres.get("reasoning") or "") + _retain_note
        # #8 anchor-compression → catat di 1x2 (parseable dashboard: edge pre vs post anchor)
        _ac = poisson_data.get("anchor_compression")
        if _ac and isinstance(_final_markets.get("1x2"), dict):
            _r1 = _final_markets["1x2"]
            _r1["pre_anchor_model_prob"] = _ac["pre_anchor_model_prob"]
            _r1["post_anchor_model_prob"] = _ac["post_anchor_model_prob"]
            _r1["pre_anchor_edge"] = _ac["pre_anchor_edge"]
            _r1["post_anchor_edge"] = _ac["post_anchor_edge"]
            _r1["anchor_compression"] = _ac["anchor_compression"]
            _r1["reasoning"] = (_r1.get("reasoning") or "") + (
                f" [anchor-comp pick_pre={_ac['pick_pre_anchor']} "
                f"pre_edge={_ac['pre_anchor_edge']:+.1f} post_edge={_ac['post_anchor_edge']:+.1f} "
                f"comp={_ac['anchor_compression']:+.1f}]")
        # BB di-null HANYA bila target market-nya di-suppress (totals retained boleh jadi BB)
        if best_bet and best_bet.get("market") in _suppressed:
            logger.info(f"[NT-XConf] Invalidating best_bet ({_why}, market={best_bet.get('market')})")
            best_bet = None
            # Post-guard rescue: jika EU flip aktif & eu_handicap tidak di-suppress → rescue
            if (_eu_flip_applied and "eu_handicap" not in _suppressed
                    and edge_eu > 5.0 and best_eu_pct_val >= 45.0
                    and (market_confs.get("eu_handicap") or 0) >= 0.55
                    and _gate_reason_eu is None):
                _eu_sel = market_selections.get("eu_handicap", f"{eu_side} +1")
                best_bet = {
                    "market":    "eu_handicap",
                    "selection": _eu_sel,
                    "confidence": market_confs.get("eu_handicap"),
                    "edge":      edge_eu,
                    "reasoning": (
                        f"EU flip post-guard rescue: {_eu_sel} model={best_eu_pct_val:.1f}% "
                        f"vs implied={implied_eu:.1f}% edge={edge_eu:+.1f}% "
                        f"[NT-FlipRescue: market-structure bet, bukan phantom direction]"
                    ),
                }
                logger.info(
                    f"[NT-XConf] EU-flip post-guard rescue: {_eu_sel} "
                    f"edge={edge_eu:+.1f}% model={best_eu_pct_val:.1f}% (eu_handicap exempt)"
                )
        logger.info(
            f"[NT-XConf] Guard FIRED {home_team} vs {away_team} [{match_league}]: {_why} → "
            f"suppress={sorted(_suppressed)} retained={sorted(_retained) or '∅'} "
            f"(anchored={_nt_anchored} ou_dis={_ou_dis_lvl} btts_dis={_btts_dis_lvl}), "
            f"conf cap {_NT_DIV_CONF_CAP}"
        )

    # ── LLM boost reconciliation ──────────────────────────────────────────────
    # A boost is only "applied" when it survives every later cap and therefore
    # raises the confidence returned to the caller.  Intent alone is retained as
    # telemetry, but must not claim an effect that a confidence cap erased.
    _guard_fired_flag = bool(_nt_anchored or _nt_label_deferred or _nt_div_fired)
    _boost_blocked = None
    if _guard_fired_flag:
        _boost_blocked = "guard_fired"            # 1x2 = SIDE family → selalu suppressed
    elif _ou_dis_lvl >= 2 or _btts_dis_lvl >= 2:
        _boost_blocked = "totals_hard_disagreement"
    _r1x2 = _final_markets.get("1x2")
    if isinstance(_r1x2, dict):
        _conf_final = _r1x2.get("confidence")
        if _bounded_1x2:
            _bounded_final_delta = round(float(_conf_final) - _confidence_before_llm, 4)
            _bounded_blocked = None
            if abs(_bounded_final_delta - _bounded_delta_requested) > 1e-9:
                _bounded_blocked = "downstream_risk_cap_or_guard"
            _r1x2.update({
                "experimental_policy_weight_applied": _bounded_final_delta,
                "confidence_after_llm": _conf_final,
                "llm_bounded": {
                    "signal": _llm_signal,
                    "experimental_policy_weight_requested": round(_bounded_delta_requested, 4),
                    "experimental_policy_weight_applied": _bounded_final_delta,
                    "confidence_before_llm": round(_confidence_before_llm, 4),
                    "confidence_final": _conf_final,
                    "blocked_reason": _bounded_blocked,
                },
            })
        else:
            _boost_applied = bool(
                _fwb_applied_intent
                and _boost_blocked is None
                and _conf_final is not None
                and float(_conf_final) > float(_conf_pre_fwb) + 1e-9
            )
            if _fwb_applied_intent and not _boost_applied and _boost_blocked is None:
                _boost_blocked = "confidence_cap"
            _r1x2["llm_boost"] = {
                "llm_direction": (turn1_1x2 or None),
                "llm_agrees_with_model": bool(_llm_poi_agree),
                "llm_boost_shadow": round(_fwb_delta, 4),
                "llm_boost_intended": bool(_fwb_applied_intent),
                "llm_boost_applied": _boost_applied,
                "confidence_before_llm": round(_conf_pre_fwb, 4),
                "confidence_after_llm_pre_cap": round(_conf_after_fwb_pre_cap, 4),
                # Retained for clients of the old key; it now truthfully means final.
                "confidence_after_llm": _conf_final,
                "confidence_final": _conf_final,
                "llm_boost_blocked_reason": _boost_blocked,
            }
            if _fwb_applied_intent and _boost_blocked:
                _r1x2["reasoning"] = (_r1x2.get("reasoning") or "") + f" [llm-boost BLOCKED: {_boost_blocked}]"

    # ── NT λ divergence note + O/U BB suppression ────────────────────────────────
    # Saat market-joint λ signifikan beda dari DC-NT, edge O/U bisa phantom.
    # Gap ≥ 0.40 → append note (transparansi).
    # Gap ≥ 0.50 + arah berlawanan dengan O/U pick → suppress BB:
    #   - model "agresif" (λ_model > λ_market) + pick Over → market prediksi lebih sedikit gol → suppress
    #   - model "konservatif" (λ_model < λ_market) + pick Under → market prediksi lebih banyak gol → suppress
    _nt_div_note: str | None = None
    if (best_bet
            and poisson_data.get("dc_source") == "nt"):
        _mjl = poisson_data.get("market_lambda_joint") or {}
        _mj_home = _mjl.get("market_lambda_home")
        _mj_away = _mjl.get("market_lambda_away")
        if _mj_home is not None and _mj_away is not None and not _mjl.get("fallback_used"):
            _lam_sum_model  = round(lam_home + lam_away, 2)
            _lam_sum_market = round(float(_mj_home) + float(_mj_away), 2)
            _lam_div = round(abs(_lam_sum_model - _lam_sum_market), 2)
            if _lam_div >= 0.4:
                _dir = "konservatif" if _lam_sum_model < _lam_sum_market else "agresif"
                _nt_div_note = (
                    f"[NT-λ-DIV] Model λ_sum={_lam_sum_model} vs market-joint λ_sum={_lam_sum_market} "
                    f"(gap={_lam_div:+.2f}, model lebih {_dir}). "
                    f"Edge O/U mungkin ter-inflasi — market-implied lebih akurat untuk top NT."
                )
                best_bet["reasoning"] = (best_bet.get("reasoning") or "") + " " + _nt_div_note
                best_bet["nt_lambda_divergence"] = {
                    "model_lambda_sum":  _lam_sum_model,
                    "market_lambda_sum": _lam_sum_market,
                    "gap":               _lam_div,
                    "direction":         _dir,
                }
                logger.info(
                    f"[NT-λ-DIV] {home_team} vs {away_team}: "
                    f"model={_lam_sum_model} market={_lam_sum_market} gap={_lam_div:+.2f} ({_dir})"
                )

                # Re-select BB tanpa O/U saat divergence berlawanan dengan arah pick.
                # Daripada suppress total (sayang BB slot), coba fallback ke market non-O/U
                # yang sudah di-score sebelumnya. O/U tetap tampil sebagai market biasa,
                # hanya tidak jadi BB.
                _NT_DIV_SUPPRESS_GAP = 0.50
                if _lam_div >= _NT_DIV_SUPPRESS_GAP and best_bet.get("market") == "over_under":
                    _bb_sel = (best_bet.get("selection") or "").lower()
                    _ou_contradicts = (
                        (_dir == "agresif"     and "over"  in _bb_sel) or
                        (_dir == "konservatif" and "under" in _bb_sel)
                    )
                    if _ou_contradicts:
                        # Re-select: drop over_under dari _bb_scores, pilih sisanya
                        _bb_scores_no_ou = {mk: s for mk, s in _bb_scores.items() if mk != "over_under"}
                        _new_best_mkt: str | None = None
                        if _bb_scores_no_ou:
                            _new_best_mkt = max(_bb_scores_no_ou, key=_bb_scores_no_ou.get)
                            # MinConv gate sama seperti seleksi awal
                            _nbc = market_confs.get(_new_best_mkt, 0)
                            _nbe = market_edges.get(_new_best_mkt, 0)
                            if _nbc <= 0.52 and _nbe < 5.0:
                                _new_best_mkt = None
                        # Jika masih None, coba EU rescue (edge RIIL ≥ 3%, pct ≥ 60%;
                        # audit kelas-2: edge_eu kini 0 di no-odds → mati struktural
                        # di rezim konstanta; guard _eu_edge_capped = paritas rescue utama)
                        _nt_div_eu_rescued = False
                        if _new_best_mkt is None:
                            _eu_pct_r = best_eu_pct_val
                            _eu_edge_r = edge_eu
                            _eu_conf_r = market_confs.get("eu_handicap", 0)
                            if (_eu_pct_r >= 60.0 and _eu_edge_r >= 3.0
                                    and _eu_conf_r >= 0.55 and not _eu_edge_capped):
                                _new_best_mkt = "eu_handicap"
                                _nt_div_eu_rescued = True
                        if _new_best_mkt is not None:
                            best_mkt = _new_best_mkt
                            best_bet = {
                                "market":     best_mkt,
                                "selection":  market_selections[best_mkt],
                                "confidence": market_confs[best_mkt],
                                "edge":       market_edges[best_mkt],
                                # Tag pembeda [NT-λ-DIV-EU]: jalur rescue ini dulu tak
                                # terbedakan dari rescue utama di storage (reasoning
                                # identik) → atribusi per-jalur mustahil saat audit.
                                "reasoning":  (
                                    f"{_bb_label(best_mkt)}: {market_selections[best_mkt]} → {market_edges[best_mkt]:+.1f}% "
                                    f"(conf={market_confs[best_mkt]:.2f})"
                                    + (" [NT-λ-DIV-EU]" if _nt_div_eu_rescued else " [NT-λ-DIV-RESELECT]")
                                ),
                            }
                            logger.info(
                                f"[NT-λ-DIV-RESELECT] O/U BB dropped (model {_dir}, gap={_lam_div:+.2f}), "
                                f"re-selected: {best_mkt} {market_selections[best_mkt]} "
                                f"edge={market_edges[best_mkt]:+.1f}%"
                            )
                        else:
                            best_bet = None
                            best_mkt = None
                            logger.info(
                                f"[NT-λ-DIV-SUPPRESS] BB suppressed (model {_dir}, gap={_lam_div:+.2f}): "
                                f"O/U BB di-drop, tidak ada fallback market dengan edge cukup"
                            )

    # ── NT best_bet AH-only gate (env NT_BB_AH_ONLY, default OFF) ───────────────
    # Audit NT leak-free (NT_PIT, n=58, LLM-on gpt-4o-mini): asian_handicap SATU-
    # SATUNYA market +EV (realized +18pp, Wilson-LB 63.5% > breakeven implied 58%);
    # O/U −2, BTTS −3, 1x2 −4, EU/DC ≈0 (memory project_nt_market_audit). BB NT
    # non-AH menyeret akurasi (OU 53% vs AH 77%). Flag membatasi best_bet NT HANYA
    # ke asian_handicap. Ditaruh di SINI = setelah SEMUA jalur seleksi/fallback/
    # reselect (NT-λ-DIV bisa re-pick non-AH) → final. Default OFF → produksi identik;
    # nyalakan utk shadow/eval (n=58 kecil, JANGAN hard-switch sebelum korpus tumbuh).
    if best_mkt and best_mkt != "asian_handicap" and best_mkt is not None:
        from backend.core.config import _NT_COMPETITIONS as _NT_COMP_BBAH
        if (match_league in _NT_COMP_BBAH
                and os.getenv("NT_BB_AH_ONLY", "").lower() in ("1", "true", "yes")):
            logger.info(
                f"[NT-BB-AH-Only] best_bet {best_mkt} di-suppress "
                f"(NT + flag on; hanya AH eligible sbg BB) → best_bet=None"
            )
            best_mkt = None
            best_bet = None

    # ── Structural gate finalisation ─────────────────────────────────────────
    # A gate is a no-recommendation state, not a soft confidence modifier.
    # Platt is allowed to calibrate normal picks, but must never make a gated
    # market look stronger than its 0.52 sentinel.  This final pass also covers
    # future gates inserted after the initial best-bet scoring phase.
    _gated_markets = {
        _mk for _mk, _mres in _final_markets.items()
        if isinstance(_mres, dict) and _mres.get("gated")
    }
    for _mk in _gated_markets:
        _mres = _final_markets[_mk]
        _mres["confidence"] = 0.52
        _mres["raw_confidence"] = 0.52

    best_bet_suppressed = None
    if best_bet and best_bet.get("market") in _gated_markets:
        best_bet_suppressed = {
            "candidate": dict(best_bet),
            "blocking_reason_codes": ["MARKET_STRUCTURALLY_GATED"],
        }
        logger.info(
            "[BB-Gate] best_bet %s suppressed: selected market is structurally gated",
            best_bet.get("market"),
        )
        best_bet = None
        best_mkt = None

    # Canonical economics contract is attached only after every market's final
    # direction, exact-line resolver, and structural gates are known.  The
    # top-level snapshot timestamp is the quote-observation time for binary
    # markets; totals keeps its exact ladder timestamp when available.
    def _quote_observed_at_for(market: str, item: dict) -> str | None:
        if market == "over_under" and item.get("quote_source") == "exact_ladder":
            try:
                target = float(item.get("line"))
            except (TypeError, ValueError):
                target = None
            for row in (market_odds or {}).get("totals_lines") or []:
                try:
                    if target is not None and abs(float(row.get("line")) - target) < 0.01:
                        observed = row.get("fetched_at")
                        if isinstance(observed, str) and observed:
                            return observed
                except (TypeError, ValueError):
                    continue
        if market == "over_under":
            return None
        observed = (market_odds or {}).get("fetched_at")
        return observed if isinstance(observed, str) and observed else None

    _ou_rule_trace.append({"rule": "final", "direction": result_ou["prediction"], "line": result_ou["line"], "gated": bool(result_ou.get("gated")), "confidence": result_ou.get("confidence"), "cross_market_enabled": "cross_market" not in _ou_rules})
    result_ou["probability_policy_version"] = PROBABILITY_POLICY_VERSION if ou_probability_policy == "canonical" else LEGACY_POLICY_VERSION
    if ou_probability_policy == "canonical" and not _ou_canonical_error:
        result_ou["settlement_probabilities"] = ou_settlement(poisson_data["total_distribution"], result_ou["prediction"], float(result_ou["line"]))
        # Anchor dipasang DI SINI JUGA. Nilai kanonik di atas diturunkan langsung dari
        # `total_distribution`, jadi tanpa langkah ini `model_pct`/`model_probability`
        # kembali mentah sementara `edge` (dihitung dari best_ou_model_pct ter-anchor)
        # tetap ter-anchor → satu pick melaporkan dua angka yang tak sepakat, persis
        # kelas "alat ukur yang berbohong" yang diperingatkan di blok no-odds tag.
        _ou_win_prob = result_ou["settlement_probabilities"]["win"]
        if _OU_MARKET_ANCHOR_LAMBDA_CFG < 1.0 and _ou_has_real_odds:
            _ou_win_prob = (
                _OU_MARKET_ANCHOR_LAMBDA_CFG * _ou_win_prob
                + (1.0 - _OU_MARKET_ANCHOR_LAMBDA_CFG) * (implied_ou / 100.0)
            )
        result_ou["model_probability"] = _ou_win_prob
        result_ou["model_pct"] = round(_ou_win_prob * 100, 1)
    elif ou_probability_policy == "legacy_diagnostic":
        result_ou["model_probability"] = best_ou_model_pct / 100.0
    else:
        result_ou["model_probability"] = None
        result_ou.update(gated=True, execution_status="INVALID_CANONICAL_OU_DISTRIBUTION", bb_excluded=True)
    _quote_stale = bool((market_odds or {}).get("quote_stale"))
    for _market_name, _market_result in _final_markets.items():
        _status = annotate_market_economics(
            _market_result,
            quote_observed_at=_quote_observed_at_for(_market_name, _market_result),
            quote_stale=_quote_stale,
            policy_excluded=_market_name in _BB_HARD_EXCLUDED,
        )
        if _status != "AVAILABLE":
            logger.info(
                "[BestBet-Econ] %s analysis pick=%s economics=%s best_bet_eligible=false",
                _market_name,
                _market_result.get("prediction") or f"{_market_result.get('side', '')} {_market_result.get('line', '')}".strip(),
                _status,
            )

    # Defense in depth for any future scoring/rescue branch added after the
    # pre-ranking exclusion above.  It must be impossible to publish an
    # analysis-only market merely because its legacy display edge is numeric.
    if best_bet:
        _selected_result = _final_markets.get(best_bet.get("market")) or {}
        if not _selected_result.get("best_bet_eligible"):
            best_bet_suppressed = {
                "candidate": dict(best_bet),
                "blocking_reason_codes": [
                    str(_selected_result.get("economics_status") or "UNAVAILABLE_EXECUTABLE_ECONOMICS")
                ],
            }
            logger.info(
                "[BestBet-Econ] suppressing non-executable legacy candidate market=%s status=%s",
                best_bet.get("market"),
                _selected_result.get("economics_status"),
            )
            best_bet = None
            best_mkt = None

    # ── 1X2 probability vs confidence finalisation ────────────────────────────
    # P(pick) dan confidence memiliki kontrak berbeda.  `model_probability`
    # selalu menyimpan probabilitas ensemble untuk outcome FINAL; dipakai oleh
    # reasoning/value-bet.  `confidence` tetap skor risiko yang telah melalui
    # seluruh cap epistemik (cup, NT, early-season, data-poor, unreliable).
    # Jangan overwrite confidence dengan P(pick): itu sebelumnya membocorkan
    # semua cap tetapi reasoning masih mengklaim "conf capped".
    _r1x2_final = _final_markets.get("1x2")
    if isinstance(_r1x2_final, dict):
        _ppick_pct = {"Home": ph, "Draw": pd_, "Away": pa}.get(_r1x2_final.get("prediction"))
        if _ppick_pct is not None:
            _r1x2_final["model_probability"] = round(float(_ppick_pct) / 100.0, 8)
        _r1x2_final["confidence_basis"] = "risk_adjusted"
        # 1X2 is deliberately excluded from Platt.  Its final risk confidence
        # is therefore also the raw value eligible for any future re-fit.
        _r1x2_final["raw_confidence"] = _r1x2_final.get("confidence")

    # Keep the Best Bet decision observable without reusing this telemetry as a
    # future gate.  Forward evidence can now distinguish "quoted but held out
    # by policy" from "never had an executable contract".
    result_ah["best_bet_hard_eligible"] = "asian_handicap" not in _BB_HARD_EXCLUDED
    result_ah["best_bet_hard_exclusion_reasons"] = list(_ah_bb_exclusion_reasons)
    # Do not relax these Best Bet guards yet.  A candidate becomes a shadow
    # counterfactual only when the line policy is its *sole* blocker; missing
    # quotes and all data-quality/league/form gates remain hard stops.
    _ah_line_policy_reasons = {"LINE_PRIOR_UNMEASURED", "LINE_DEPTH_AT_LEAST_ONE"}
    _ah_exclusion_set = set(_ah_bb_exclusion_reasons)
    result_ah["best_bet_line_policy_shadow_eligible"] = bool(
        _ah_exclusion_set
        and _ah_exclusion_set.issubset(_ah_line_policy_reasons)
        and not result_ah.get("gated")
        and (abs(float(best_ah_line)) == 0.0 or abs(float(best_ah_line)) >= 1.0)
    )

    # ── Trace per-market FINAL (diagnosa "ngaco" tanpa ngulik DB) ──────────────
    # Satu blok: tiap market pick | conf-final | edge | gated | gate-reason.
    # edge sumber: market_edges (1x2/ou/ah/eu/btts) + _dc_edge (DC).
    _edge_map = {"1x2": edge_1x2, "over_under": edge_ou, "asian_handicap": edge_ah,
                 "eu_handicap": edge_eu, "btts": edge_btts, "double_chance": _dc_edge}
    logger.info("[PredTrace] === FINAL per-market (pick | conf | edge | gated) ===")
    for _mk in ("1x2", "over_under", "asian_handicap", "eu_handicap", "btts", "double_chance"):
        _r = _final_markets.get(_mk, {})
        _pk = _r.get("prediction") or f"{_r.get('side', '')} {_r.get('line', '')}".strip()
        _gr = f" gate={_r.get('gate_reason')}" if _r.get("gated") else ""
        logger.info(
            f"[PredTrace]   {_mk:14s} {str(_pk):12s} conf={_r.get('confidence')} "
            f"edge={_edge_map.get(_mk, 0):+.1f}% gated={bool(_r.get('gated'))}{_gr}"
        )
    # FIX audit #10 (moderate, 2026-07-03): dulu log ini + summary.key_insight
    # dibaca dari `best_mkt`/`market_edges` yang di-snapshot jauh sebelum best_bet
    # bisa di-null-kan oleh _apply_unreliable_league_policy (line ~3916 — fungsi
    # itu null-kan best_bet TANPA reset best_mkt), NT x-confed guard, NT-λ-DIV
    # reselect, atau NT_BB_AH_ONLY — semuanya bisa jalan SETELAH snapshot lama.
    # Hasilnya bisa "BEST_BET=asian_handicap" di log/key_insight sementara
    # best_bet beneran sudah None di response. Derive dari `best_bet` FINAL saja.
    logger.info(f"[PredTrace]   BEST_BET={best_bet.get('market') if best_bet else 'None'}"
                + (f" ({best_bet.get('selection', '')}, edge={best_bet.get('edge', 0):+.1f}%)" if best_bet else ""))

    summary = {
        "overall_narrative": (
            f"{home_team} vs {away_team}: model picks {pick_1x2} "
            f"({ph:.0f}%/{pd_:.0f}%/{pa:.0f}%). {ou_dir} {best_ou_line} expected (λ={lam_sum:.2f})."
        ),
        "key_insight": (
            f"{_bb_label(best_bet['market'])}: {best_bet['market']} {best_bet['selection']} ({best_bet['edge']:+.1f}%)"
            if best_bet else "No eligible best bet — all markets excluded"
        ),
    }

    _economics_statuses = [
        item.get("economics_status") for item in _final_markets.values()
        if isinstance(item, dict)
    ]
    _best_bet_observability = {
        "candidate_count_total": len(_final_markets),
        "analysis_only_candidate_count": sum(status != "AVAILABLE" for status in _economics_statuses),
        "economics_available_count": sum(status == "AVAILABLE" for status in _economics_statuses),
        "best_bet_eligible_count": sum(
            bool(item.get("best_bet_eligible")) for item in _final_markets.values()
            if isinstance(item, dict)
        ),
        "missing_exact_quote_count": sum(status == "UNAVAILABLE_MISSING_EXACT_QUOTE" for status in _economics_statuses),
        "stale_quote_count": sum(status == "UNAVAILABLE_STALE_QUOTE" for status in _economics_statuses),
        "invalid_quote_count": sum(status == "UNAVAILABLE_INVALID_QUOTE" for status in _economics_statuses),
        "ranking_candidate_count": len(_bb_scores),
        "best_bet_candidate_id": None,
        "readiness_best_bet_invalidated_after_selection": 0,
    }

    if _uefa_policy:
        poisson_data["uefa_phase_market_effects"] = {
            "policy_version": _uefa_policy.get("policy_version"),
            "policy_checksum": _uefa_policy.get("policy_checksum"),
            "profile_key": _uefa_policy.get("profile_key"),
            "status": _uefa_policy.get("status"),
            "one_x_two_prior": dict(_bl_1x2),
            "btts_probability_delta_pp": _uefa_btts_effect,
            "btts_threshold": _btts_yes_threshold,
            "over_2_5_probability_delta_pp": _uefa_o25_effect,
            "over_2_5_probability": _policy_o25_probability,
            "production_effect": _uefa_policy.get("production_effect"),
        }

    # ── Shadow arm ou_v2 (`estimate_ou`) — opt-in, TIDAK mengubah pick terbit ──
    if _OU_SELECTOR_SHADOW == "ou_v2":
        try:
            from backend.core.prediction.ou_decision import (
                OuCalibration, OuEvidence, OuLine, OuMarket, estimate_ou)
            _ou_lines_shadow = []
            for _it in ((market_odds or {}).get("totals_lines") or []):
                try:
                    _ln, _ov, _un, _dv = (float(_it.get("line")), float(_it.get("over")),
                                          float(_it.get("under")), float(_it.get("implied_over")))
                except (TypeError, ValueError):
                    continue
                if min(_ln, _ov, _un, _dv) > 0 and _ov > 1 and _un > 1 and 0 < _dv < 1:
                    _ou_lines_shadow.append(OuLine(_ln, _ov, _un, _dv))
            _h2h_shadow = tuple(
                (m.get("home_score") or 0) + (m.get("away_score") or 0)
                for m in (h2h or [])
                if m.get("home_score") is not None and m.get("away_score") is not None)
            _v2 = estimate_ou(
                OuEvidence(
                    total_distribution=poisson_data.get("total_distribution") or {},
                    lambda_home=poisson_data.get("lambda_home") or 0.0,
                    lambda_away=poisson_data.get("lambda_away") or 0.0,
                    gap_ou_pct=poisson_data.get("gap_ou_pct"),
                    h2h_totals=_h2h_shadow,
                    xga_home_pm=home_xga_pm, xga_away_pm=away_xga_pm,
                    league=match_league or ""),
                OuMarket(tuple(_ou_lines_shadow)),
                config=OuCalibration(model_weight=_OU_MARKET_ANCHOR_LAMBDA_CFG),
            )
            result_ou["shadow_estimate_v2"] = {
                "side": _v2.side, "line": _v2.line, "p_calibrated": _v2.p_calibrated,
                "edge": _v2.edge, "eligible": _v2.eligible,
                "abstain_reason": _v2.abstain_reason,
            }
            logger.info(
                "[OU-Shadow] estimate_v2 side=%s line=%s p=%s edge=%s eligible=%s",
                _v2.side, _v2.line, _v2.p_calibrated, _v2.edge, _v2.eligible)
        except Exception as _e:  # shadow tidak boleh menggagalkan prediksi
            logger.warning("[OU-Shadow] estimate_v2 gagal: %s", _e)

    return {
        **_final_markets,
        "best_bet":       best_bet,
        "best_bet_suppressed": best_bet_suppressed,
        # Kanal GATE (2026-08-09) — bukan telemetri. Berisi SELURUH exclusion
        # Best Bet yang berlaku untuk match ini: kebijakan tingkat-market
        # (`POLICY_EXCLUDED_MARKETS`) PLUS exclusion dinamis yang terkumpul
        # sepanjang seleksi (guard prior AH, `Away +0.50`, `|line| ≥ 1.00`,
        # NT-guard, dst.).
        #
        # Sengaja TERPISAH dari `best_bet_hard_eligible` di dict AH: field itu
        # dinyatakan eksplisit sebagai telemetri yang TIDAK boleh dipakai sebagai
        # gate ("without reusing this telemetry as a future gate"), jadi
        # membajaknya akan melanggar kontrak yang sudah ditulis di sana.
        #
        # Tanpa kanal ini, exclusion dinamis hanya ditegakkan jalur legacy
        # `_bb_scores`; selektor robust-EV tak pernah melihatnya sehingga garis
        # yang sengaja ditahan (mis. AH di garis TANPA prior terukur) bisa
        # menang argmax EV — persis kelas kebocoran yang sudah ditutup untuk
        # `1x2`/`eu_handicap`.
        "bb_excluded_markets": sorted(_BB_HARD_EXCLUDED),
        "best_bet_observability": _best_bet_observability,
        "summary":        summary,
    }
