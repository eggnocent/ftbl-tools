"""Analisis AI naratif atas hasil prediksi (gpt-4o-mini / provider aktif).

Membaca 6 market yang sudah diprediksi (Prediction rows + best_bet) lalu meminta
LLM menarasikan gambaran prediksi dalam Bahasa Indonesia. `best_bet` pipeline adalah
rekomendasi utama; hanya bila tidak ada, LLM boleh menyarankan satu fallback.

Grounded: LLM hanya diberi angka yang SUDAH dihitung pipeline (pick, confidence,
edge vs pasar, status gated/value) → tidak menghitung ulang / berhalusinasi. Untuk
saran, market yang `gated` dilarang; prioritas edge positif / value-bet; boleh bilang
"tidak ada yang layak" bila semua lemah.

Dua kebijakan yang WAJIB dijaga sinkron dengan pipeline (lihat FIX #1 & #2 di bawah):
  * `_policy_excluded()` = pick yang tak boleh disarankan, paritas dengan
    `_bb_scores` di `market_service.py` (1x2 + EU garis 0 = 1x2 relabel). Kalau
    pool best-bet di sana berubah, ubah di sini juga — dua komponen menilai
    market yang sama, dan exclusion harus soal BET-nya, bukan labelnya.
  * edge hanya boleh diklaim "vs pasar" bila `implied=` di reasoning benar-benar
    kuotasi bandar. Tag no-odds/anchor-konstanta (audit kelas-2) → edge None
    (TAK DIKETAHUI), bukan angka positif.

Cache di Match.ai_analysis (JSON) dengan signature = hash dari prediksi, odds, dan
readiness live saat ini → perubahan harga/status pasar meng-invalidate cache.
`force=True` paksa.
"""
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timezone

from backend.models.database import Match, Prediction
from backend.core.config import DEFAULT_MODEL
from backend.core.llm_provider import chat_stream
from backend.core.llm_runtime_policy import LLMDeferredError, execute_canonical
from backend.core.prediction_llm_budget import get_or_create_budget
from backend.core.llm_observability import prompt_metadata
from backend.core.deepseek_compliance import compliance_policy_effect
from backend.core.totals_quote import resolve_totals_quote
from backend.scraper.espn import NT_COMPETITIONS as _NT_COMPS

logger = logging.getLogger(__name__)

_EDGE_RE = re.compile(r"model=([\d.]+)%\s*vs\s*implied=([\d.]+)%")
_MKT_LABEL = {
    "1x2": "1X2 (Hasil Akhir)", "asian_handicap": "Asian Handicap",
    "over_under": "Over/Under", "btts": "BTTS (Kedua Tim Cetak)",
    "eu_handicap": "EU Handicap", "double_chance": "Double Chance",
}
_MKT_ORDER = ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "double_chance"]

# Saran AI WAJIB odds > ambang ini (keputusan user: jangan rekomendasi odds rendah).
_AI_MIN_ODDS = 1.40

# Bump this whenever the meaning of the AI recommendation payload changes.
# Existing cached analyses must not bypass the model-primary/AI-fallback contract.
_ANALYSIS_CONTRACT_VERSION = "model_primary_ai_fallback_v1"

# FIX #1 (2026-07-27): PARITAS KEBIJAKAN dengan best_bet pipeline.
# `_bb_scores` di market_service.py hanya menilai {over_under, asian_handicap,
# btts, double_chance} (+eu_handicap via jalur rescue) → 1x2 secara STRUKTURAL
# tak pernah bisa jadi best bet (korpus: 1 dari 3.886 best_bet). Panel ini dulu
# boleh menyarankan 1x2 TANPA gate apa pun (tak gated by design, h2h odds
# hampir selalu ada → eligible 67/92 = 73% di korpus ber-odds) sehingga dua
# komponen di sistem yang sama memberi penilaian BERLAWANAN atas market yang sama.
# Alasan 1x2 tak layak jadi rekomendasi taruhan:
#   - pick = argmax(ph, pd, pa) → Draw hanya 6,8% dari pick (base rate riil
#     26,2%); pd jadi argmax cuma 1,2% padahal mean 23,6% → "argmax collapse"
#     (persis alasan Hvattum & Arntzen 2010 mengevaluasi 1x2 dengan RPS, bukan
#     hit-rate: argmax membuang informasi distribusi)
#   - akurasi korpus 49,6% (n=3.644) = TERENDAH dari 6 market; pick Away 41,4%
#   - pasar efisien soal arah (audit NT: 1x2 −EV) → edge arah jarang riil
# 1x2 TETAP dikirim ke prompt sebagai KONTEKS arah, hanya tak boleh dipilih.
_AI_MARKET_EXCLUDED = frozenset({"1x2"})

# ...dan exclusion itu harus soal BET-nya, bukan LABEL-nya: EU handicap GARIS 0 di
# sistem ini adalah bet 1x2 yang dilabeli ulang — `model_pct`-nya P(menang outright)
# yang IDENTIK dengan 1x2 (terverifikasi 1.771/1.973 = 89,8% baris EU-0 di korpus)
# dan `_pick_odds` mengambil harganya dari `h2h`. Verifikasi E2E match 316 (Bali
# United vs Persijap): begitu 1x2 di-exclude, saran langsung pindah ke
# "eu_handicap Away 0" @4.50 dengan edge +17,4pp yang SAMA PERSIS → tanpa guard ini
# fix #1 hanya kosmetik. Garis ±1/±2 = bet yang genuinely beda → tetap boleh.
_AI_EU_LINE_EXCLUDED = (0.0,)


def _eu_line(pvalue: str | None) -> float | None:
    """Garis dari prediction_value EU ("Home 0", "Away +1", "Home -1") → float."""
    parts = (pvalue or "").split()
    if len(parts) < 2:
        return None
    try:
        return float(parts[1])
    except ValueError:
        return None


def _policy_excluded(ptype: str, pvalue: str | None) -> bool:
    """True bila pick ini dilarang jadi saran AI oleh KEBIJAKAN (bukan gate data)."""
    if ptype in _AI_MARKET_EXCLUDED:
        return True
    if ptype == "eu_handicap" and _eu_line(pvalue) in _AI_EU_LINE_EXCLUDED:
        return True
    return False

# Tag yang menandai `implied=` di reasoning BUKAN kuotasi pasar (audit kelas-2
# 2026-07-27). Tanpa guard ini panel menyodorkan phantom edge: 104/104 baris
# ber-tag [AH-no-odds] terparse +edge (s/d +41,6pp) padahal konsumen pipeline
# sudah melihat edge=0. Ini pola bug AH #4 / kelas-2 yang terulang di layer ke-3.
_NONREAL_EDGE_TAGS = ("[AH-no-odds", "[EU-no-odds", "[OU-no-odds",
                      "[OU-line-no-quote", "[1x2-no-odds")
# EU: anchor real = {dc, 1x2, 1x2c, ah±x}; {const, base} = konstanta (kelas-2).
_EU_NONREAL_ANCHOR = ("[const]", "[base]")
# BTTS sengaja TETAP ber-edge vs baseline sqrt-team (kelas-2: KEEP-FLAGGED —
# baseline itu genuinely informatif, kalibrasi monoton) tapi HARUS dilabeli
# baseline, bukan pasar, supaya tak dibandingkan numerik lawan edge pasar.
_BTTS_BASELINE_TAG = "[league]"


def _interp_odds(lines: list[dict] | None, target: float, key: str) -> float | None:
    """Odds untuk `target` line dari ladder via interpolasi LINEAR di ruang implied-prob
    (1/odds), lalu balik ke odds — lebih benar dari interpolasi odds langsung (odds
    non-linear). Exact match dikembalikan apa adanya; di luar rentang → clamp endpoint.
    Skip entri tanpa odds valid (>1.0). Dipakai utk garis AH/OU yang tak diquote persis
    (mis. AH -0.25 di antara 0 & -0.5; OU 2.75 di antara 2.5 & 3.0)."""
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


def _pick_odds(ptype: str, pvalue: str, summary: dict | None) -> float | None:
    """Odds bookmaker riil untuk pick (ptype, pvalue) dari get_odds_summary.
    None bila tak tersedia. Mirror market_service._pick_raw_odds (versi ringkas)."""
    if not summary:
        return None
    parts = (pvalue or "").split()
    direction = parts[0] if parts else ""
    line = None
    if len(parts) > 1:
        try:
            line = float(parts[1])
        except ValueError:
            line = None
    if ptype == "1x2":
        h = summary.get("h2h") or {}
        return {"Home": h.get("home"), "Draw": h.get("draw"), "Away": h.get("away")}.get(direction)
    if ptype == "over_under":
        if line is None or direction not in ("Over", "Under"):
            return None
        quote = resolve_totals_quote(
            line,
            direction,
            summary.get("totals"),
            summary.get("totals_lines"),
        )
        return float(quote["raw_odds"]) if quote["executable"] else None
    if ptype == "asian_handicap":
        _key = "home" if direction == "Home" else "away"
        # ladder.line = perspektif HOME; best_ah_line (di prediction_value) = handicap
        # perspektif SISI. Away handicap X ≡ home-line −X → negasi utk Away; Home apa adanya.
        # (Verif 15768 "Away +0.50": negasi → ~2.09 [benar, Bosnia+0.5 menang 1-1];
        #  tanpa negasi → 5.08 salah.)
        if line is not None:
            _ladder_line = line if direction == "Home" else -line
            return _interp_odds(summary.get("spreads_lines"), _ladder_line, _key)
        return None
    if ptype == "btts":
        b = summary.get("btts") or {}
        return b.get("home_odds" if direction.lower() == "yes" else "away_odds")
    if ptype == "double_chance":
        dc = summary.get("double_chance") or {}
        return dc.get(direction)   # "1X"/"X2"/"12"
    if ptype == "eu_handicap":
        # EU +1 ↔ double_chance (1X/X2); EU 0 ↔ h2h; EU -1/-2 tak ada quote langsung → None
        if line == 1.0 or (len(parts) > 1 and parts[1] == "+1"):
            dc = summary.get("double_chance") or {}
            return dc.get("1X" if direction == "Home" else "X2")
        if line == 0.0:
            h = summary.get("h2h") or {}
            return h.get("home" if direction == "Home" else "away")
        return None
    return None

# Reliabilitas market NT dari audit leak-free n=58 (lihat project_nt_market_audit).
# Dipakai agar AI MENGKRITISI best_bet di market noise, bukan mengendorse buta.
_NT_MARKET_RELIABILITY = {
    "asian_handicap": ("EDGE",   "satu-satunya market NT ber-edge terbukti (+18pp, LB 63.5% > breakeven)"),
    "over_under":     ("NOISE",  "TIDAK ada edge terbukti di NT (realized −2pp, LB 47.5%)"),
    "btts":           ("NOISE",  "noise di NT (−3pp, LB 40.8%)"),
    "1x2":            ("NOISE",  "−EV; pasar efisien soal arah NT"),
    "eu_handicap":    ("NOISE",  "tidak ada edge terbukti di NT"),
    "double_chance":  ("PRICED", "hit-rate tinggi tapi −EV (sudah priced)"),
}


# Tier prioritas best-bet NT (urutan reliabilitas audit: AH proven; EU/1x2 terburuk).
# Mencegah analis mengejar phantom-edge market NOISE (mis. EU) di ATAS AH/OU.
# Lower = lebih diutamakan. (Caveat: di-tune di n=58 → prior, bukan kepastian.)
_NT_BB_TIER = {"asian_handicap": 0, "over_under": 1, "btts": 1,
               "eu_handicap": 2, "1x2": 2, "double_chance": 3}


def _nt_better_tier_exists(rows: list[dict], sug_type: str) -> bool:
    """True bila ada market eligible ber-edge PASAR positif dgn tier LEBIH BAIK dari
    sug_type (NT only). Syarat edge-riil ditambahkan di FIX #1: dulu phantom edge
    (implied konstanta) bisa memicu penolakan pick yang sebenarnya lebih andal."""
    st = _NT_BB_TIER.get(sug_type, 9)
    return any(r["ai_eligible"] and _pos_real(r)
               and _NT_BB_TIER.get(r["type"], 9) < st for r in rows)


def _select_eligible(rows: list[dict], is_nt: bool) -> tuple[dict | None, bool]:
    """Pick deterministik dari eligible. Return (row|None, no_value).

    Urutan (FIX #1 — edge PASAR dan edge BASELINE tak boleh diperingkat dalam satu
    skala; itu mixed-anchor bias yang persis ditutup audit kelas-2 untuk EU):
      1. ada edge PASAR positif → peringkat numerik edge (NT: tier reliabilitas dulu)
      2. tak ada, tapi ada edge BASELINE positif (BTTS) → peringkat CONFIDENCE
      3. tak ada sama sekali → least-negative edge pasar, lalu confidence (no_value)
    Catatan: tie-break tahap 3 dulu `(edge, odds, conf)` → saat banyak edge tak
    diketahui ia memilih odds TERPANJANG (longshot) padahal justru sedang no-value;
    sekarang confidence didahulukan atas odds.
    """
    el = [r for r in rows if r["ai_eligible"]]
    if not el:
        return None, False
    real = [r for r in el if _pos_real(r)]
    if real:
        if is_nt:
            best = min(real, key=lambda r: (_NT_BB_TIER.get(r["type"], 9), -(r["edge_pp"] or -999.0)))
        else:
            best = max(real, key=lambda r: (r["edge_pp"], r["odds"] or 0, r["confidence_pct"]))
        return best, False
    base = [r for r in el if _pos_base(r)]
    if base:
        best = max(base, key=lambda r: (r["confidence_pct"], r["odds"] or 0))
        return best, False
    best = max(el, key=lambda r: (r["edge_pp"] if r["edge_pp"] is not None else -999.0,
                                  r["confidence_pct"], r["odds"] or 0))
    return best, True


def _favorite_from_h2h(summary: dict | None) -> str | None:
    h = (summary or {}).get("h2h") or {}
    ih, ia = h.get("implied_home"), h.get("implied_away")
    if ih is None or ia is None:
        return None
    return "Home" if ih > ia else "Away"


def _directional_consensus(db, match: Match, rows: list[dict], summary: dict | None, is_nt: bool) -> dict:
    """Favorit per sumber INDEPENDEN (Model/Pasar/FIFA) + tingkat kesepakatan. 'Model' =
    pick 1x2 final (sudah memuat DC-NT + LLM). FIFA hanya NT. Insight robust = saat
    sumber-sumber sepakat arah."""
    model_fav = None
    for r in rows:
        if r["type"] == "1x2" and r["pick"]:
            model_fav = r["pick"].split()[0]   # Home/Away/Draw
            break
    market_fav = _favorite_from_h2h(summary)
    fifa_fav = None
    if is_nt:
        try:
            from backend.services.fifa_ranking_service import build_match_fifa_ranking_summary
            fr = build_match_fifa_ranking_summary(db, match.id)
            if fr:
                hr = (fr.get("home") or {}).get("rank"); ar = (fr.get("away") or {}).get("rank")
                if hr and ar:
                    fifa_fav = "Home" if hr < ar else "Away"
        except Exception:
            pass
    sources = {"Model": model_fav, "Pasar": market_fav}
    if is_nt:
        sources["FIFA"] = fifa_fav
    dirs = [v for v in sources.values() if v in ("Home", "Away")]
    # FIX #2 (2026-07-27): `unanimous` dulu True walau HANYA ADA 1 sumber arah.
    # Saat odds absen → market_fav=None → dirs=["Home"] → count=1/total=1 →
    # unanimous=True → prompt mencetak "ROBUST — semua sumber sepakat" dan UI
    # memberi badge hijau, padahal itu model sepakat dengan DIRINYA SENDIRI.
    # Terjadi 8/44 analisis tersimpan; digabung SYSTEM rule (7) lama ("konsensus
    # kuat → insight utama, sebut tim favoritnya") jadi mesin narasi "tim X
    # menang" tanpa dasar (77% teks ber-framing arah-tim-menang, termasuk saat
    # market pilihannya O/U atau BTTS). Konsensus menuntut ≥2 sumber arah.
    agreement = None
    _insufficient = len(dirs) < 2
    if not _insufficient:
        from collections import Counter
        top, cnt = Counter(dirs).most_common(1)[0]
        agreement = {"direction": top,
                     "team": match.home_team if top == "Home" else match.away_team,
                     "count": cnt, "total": len(dirs), "unanimous": cnt == len(dirs)}

    def _name(v):
        return {"Home": match.home_team, "Away": match.away_team, "Draw": "Seri"}.get(v, "?")
    return {"sources": {k: _name(v) for k, v in sources.items()}, "agreement": agreement,
            # dipakai prompt + UI: bedakan "tidak ada konsensus" dari "belum dihitung"
            "n_dir_sources": len(dirs), "insufficient_sources": _insufficient}


_SCHEMA = {
    "type": "object",
    "properties": {
        "analysis": {"type": "string"},
        "suggested_market_type": {"type": "string"},   # "" bila best_bet sudah ada / tak ada yg layak
        "suggested_selection": {"type": "string"},
        "suggested_rationale": {"type": "string"},
        "suggested_caveat": {"type": "string"},
    },
    "required": ["analysis", "suggested_market_type", "suggested_selection",
                 "suggested_rationale", "suggested_caveat"],
    "additionalProperties": False,
}


def _edge_from_reasoning(reasoning: str | None, ptype: str = "") -> tuple[float | None, str | None]:
    """(edge_pp, sumber_implied) dari reasoning. Sumber ∈ {"pasar", "baseline"}.

    Return (None, None) bila `implied=` bukan kuotasi bandar → edge TAK DIKETAHUI,
    dan JANGAN disodorkan sebagai "edge vs pasar" (lihat _NONREAL_EDGE_TAGS).
    BTTS ber-tag [league] tetap mengembalikan nilainya tapi dilabeli "baseline".

    Token `model=` diambil yang TERAKHIR: jalur cross-market menulis ulang nilai
    pasca-flip di ekor reasoning, sedangkan `re.search` (token PERTAMA) membaca
    nilai basi — paritas dengan fix kelas-1 di `odds_service._parse_model_prob`.
    """
    if not reasoning:
        return None, None
    ms = _EDGE_RE.findall(reasoning)
    if not ms:
        return None, None
    if any(t in reasoning for t in _NONREAL_EDGE_TAGS):
        return None, None
    if ptype == "eu_handicap" and any(t in reasoning for t in _EU_NONREAL_ANCHOR):
        return None, None
    _model, _implied = ms[-1]
    _edge = round(float(_model) - float(_implied), 1)
    if ptype == "btts" and _BTTS_BASELINE_TAG in reasoning:
        return _edge, "baseline"
    return _edge, "pasar"


def _pos_real(r: dict) -> bool:
    """Edge POSITIF vs kuotasi pasar riil — satu-satunya yang boleh diperingkat numerik."""
    return r.get("edge_source") == "pasar" and (r.get("edge_pp") or 0) > 0


def _pos_base(r: dict) -> bool:
    """Edge positif vs baseline (BTTS) — informatif, tapi yardstick beda dari pasar."""
    return r.get("edge_source") == "baseline" and (r.get("edge_pp") or 0) > 0


def _pos_any(r: dict) -> bool:
    return _pos_real(r) or _pos_base(r)


def _data_quality_from_predictions(preds: list[Prediction]) -> dict:
    for prediction in preds:
        if not prediction.feature_snapshot:
            continue
        try:
            quality = json.loads(prediction.feature_snapshot).get("data_quality")
        except (TypeError, ValueError):
            continue
        if isinstance(quality, dict):
            return {
                "tier": quality.get("tier") or "unknown",
                "issues": list(quality.get("issues") or []),
                "lambda_source": quality.get("lambda_source") or {},
                "has_xg": quality.get("has_xg"),
                "has_odds": quality.get("has_odds"),
            }
    return {
        "tier": "unknown",
        "issues": ["metadata kualitas prediksi belum tersedia"],
        "lambda_source": {},
        "has_xg": None,
        "has_odds": None,
    }


def _current_prediction_readiness(db, match: Match, preds: list[Prediction]) -> dict:
    """Use the same live gate as the prediction/readiness API.

    A persisted prediction snapshot is evidence of the original run, not proof
    that its odds are still fresh. If this evaluation itself fails, fail closed:
    analysis may still explain the model, but no bet can be recommended.
    """
    try:
        from backend.services.prediction_readiness_service import build_current_prediction_readiness

        return build_current_prediction_readiness(db, match, prediction_rows=preds)
    except Exception as exc:
        logger.warning("[AI-Analysis] live readiness failed for match %s: %s", match.id, exc)
        return {
            "ready_for_market_selection": False,
            "selection_status": "SUPPRESSED",
            "blocking_reason_codes": ["READINESS_EVALUATION_FAILED"],
            "advisory_reason_codes": [],
            "reason_codes": ["READINESS_EVALUATION_FAILED"],
        }


def _collect(db, match: Match) -> tuple[list[dict], dict | None, dict | None, dict, dict]:
    preds = db.query(Prediction).filter(Prediction.match_id == match.id).all()
    by_type = {p.prediction_type: p for p in preds}
    try:
        from backend.services import odds_service
        _summary = odds_service.get_odds_summary(match.id, db)
    except Exception:
        _summary = None
    rows = []
    for t in _MKT_ORDER:
        p = by_type.get(t)
        if not p:
            continue
        _odds = _pick_odds(t, p.prediction_value, _summary)
        _edge, _edge_src = _edge_from_reasoning(p.reasoning, t)
        rows.append({
            "type": t,
            "label": _MKT_LABEL.get(t, t),
            "pick": p.prediction_value,
            "confidence_pct": round((p.confidence or 0) * 100),
            "edge_pp": _edge,
            "edge_source": _edge_src,          # "pasar" | "baseline" | None (tak diketahui)
            "gated": bool(p.is_gated),
            "value_bet": bool(p.is_value_bet),
            "odds": round(_odds, 2) if isinstance(_odds, (int, float)) else None,
            # eligible jadi saran AI: pick tak di-exclude kebijakan (paritas
            # _bb_scores + guard EU-0) + tidak gated + odds DIKETAHUI & > ambang
            "policy_excluded": _policy_excluded(t, p.prediction_value),
            "ai_eligible": (not _policy_excluded(t, p.prediction_value))
                           and (not bool(p.is_gated))
                           and isinstance(_odds, (int, float)) and _odds > _AI_MIN_ODDS,
        })
    best_bet = None
    if match.best_bet:
        try:
            best_bet = json.loads(match.best_bet)
        except Exception:
            best_bet = None
    return (
        rows,
        best_bet,
        _summary,
        _data_quality_from_predictions(preds),
        _current_prediction_readiness(db, match, preds),
    )


def _signature(rows: list[dict], best_bet: dict | None, data_quality: dict | None = None,
               readiness: dict | None = None) -> str:
    payload = json.dumps(
        {"rows": [(r["type"], r["pick"], r["confidence_pct"], r["gated"],
                   r["edge_pp"], r.get("edge_source"), r.get("odds")) for r in rows],
         "bb": best_bet,
         "data_quality": data_quality or {},
         "readiness": readiness or {},
         "contract_version": _ANALYSIS_CONTRACT_VERSION},
        sort_keys=True, ensure_ascii=False, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _build_prompt(match: Match, rows: list[dict], best_bet: dict | None,
                  consensus: dict | None = None, is_nt: bool = False,
                  data_quality: dict | None = None,
                  readiness: dict | None = None) -> str:
    lines = [
        f"Pertandingan: {match.home_team} vs {match.away_team} ({match.league}).",
        "",
        "Hasil prediksi pipeline per market (Home = tuan rumah = tim kiri):",
    ]
    quality = data_quality or {}
    lines.extend([
        "",
        f"KUALITAS DATA PREDIKSI: tier={(quality.get('tier') or 'unknown').upper()}",
        "Peringatan: " + ("; ".join(quality.get("issues") or []) or "tidak ada"),
        "Jika tier LOW/MEDIUM, tetap pilih market eligible tetapi caveat wajib menyebut fondasi data terbatas.",
    ])
    readiness = readiness or {}
    if not readiness.get("ready_for_market_selection", True):
        lines.extend([
            "",
            "STATUS TARUHAN: HARD-BLOCKED.",
            "Alasan blokir: " + "; ".join(readiness.get("blocking_reason_codes") or ["tidak tersedia"]),
            "Jangan rekomendasikan market atau Best Bet. Jelaskan singkat bahwa taruhan ditahan.",
        ])
    for r in rows:
        tags = []
        if r.get("policy_excluded"):
            tags.append("KONTEKS SAJA — TAK BOLEH DISARANKAN (kebijakan)")
        if r["gated"]:
            tags.append("GATED/dikecualikan")
        if r["value_bet"]:
            tags.append("VALUE-BET")
        if r["odds"] is not None and r["odds"] <= _AI_MIN_ODDS:
            tags.append(f"ODDS RENDAH ≤{_AI_MIN_ODDS} (tak boleh disarankan)")
        odds = f"{r['odds']:.2f}" if r["odds"] is not None else "n/a"
        # Label edge HARUS menyebut yardstick-nya: edge vs kuotasi pasar tidak
        # sebanding dengan edge vs baseline, dan "tak diketahui" bukan "nol/negatif".
        if r["edge_pp"] is None:
            edge = "TAK DIKETAHUI (implied bukan kuotasi pasar — jangan klaim value)"
        elif r.get("edge_source") == "baseline":
            edge = f"{r['edge_pp']:+.1f}pp vs BASELINE tim (bukan harga pasar)"
        else:
            edge = f"{r['edge_pp']:+.1f}pp vs pasar"
        lines.append(
            f"- {r['label']}: pilih '{r['pick']}' | odds {odds} | confidence {r['confidence_pct']}% | "
            f"edge {edge}{' | ' + ', '.join(tags) if tags else ''}"
        )
    lines.append("")

    if not readiness.get("ready_for_market_selection", True):
        lines.extend([
            "",
            "TUGAS — Jelaskan singkat hasil model dan alasan mengapa taruhan ditahan.",
            "Untuk memenuhi schema, isi suggested_market_type, suggested_selection, "
            "suggested_rationale, dan suggested_caveat dengan string kosong.",
        ])
        return "\n".join(lines)

    # Konsensus arah — KONTEKS pendukung, bukan headline (lihat FIX #2 di
    # _directional_consensus + SYSTEM rule (7)). Hanya dicetak bila ≥2 sumber arah.
    _ag = (consensus or {}).get("agreement")
    if _ag:
        _src = ", ".join(f"{k}:{v}" for k, v in (consensus.get("sources") or {}).items())
        _rob = "semua sumber sepakat" if _ag["unanimous"] else f"{_ag['count']}/{_ag['total']} sepakat"
        lines.append(
            f"KONSENSUS ARAH ({_ag['total']} sumber): {_src} → {_ag['count']}/{_ag['total']} ke "
            f"{_ag['team']} ({_rob}).")
        lines.append(
            "  CATATAN INDEPENDENSI: Model & Pasar BUKAN sumber independen penuh — keduanya "
            "estimator atas kekuatan tim yang SAMA (korelasi tinggi), jadi kesepakatan mereka "
            "bukan bukti sekuat dua pengamatan independen. Konsensus arah = KONTEKS, BUKAN "
            "alasan memilih market direksional dan BUKAN headline analisis.")
    elif (consensus or {}).get("insufficient_sources"):
        lines.append(
            f"KONSENSUS ARAH: TIDAK TERSEDIA — hanya {(consensus or {}).get('n_dir_sources', 0)} "
            "sumber arah (odds pasar absen) → DILARANG menyebut ada konsensus / 'robust' / "
            "'sumber sepakat' / 'didukung konsensus'.")

    # Reliabilitas market NT (meta-knowledge audit) — supaya AI tak mengendorse market noise.
    if is_nt:
        lines.append("\nRELIABILITAS MARKET NT (audit leak-free n=58 — hipotesis KUAT, bukan kepastian):")
        for r in rows:
            rel = _NT_MARKET_RELIABILITY.get(r["type"])
            if rel:
                lines.append(f"  - {r['label']}: {rel[0]} — {rel[1]}")
    lines.append("")

    if best_bet:
        _bb_mkt = best_bet.get("market")
        lines.append(
            f"BEST BET MODEL PRIMARY: {_bb_mkt} {best_bet.get('selection')}. "
            "Ini adalah satu-satunya rekomendasi utama. Tugasmu hanya memberi narasi "
            "pendukung/kritik atas pick model tersebut; jangan memilih market lain. "
            "Isi seluruh field suggested_* dengan string kosong."
        )
        return "\n".join(lines)

    _eligible = [r for r in rows if r["ai_eligible"]]
    _elig_names = ", ".join(r["type"] for r in _eligible) or "(tidak ada)"
    # WAJIB selalu pilih 1 best bet (keputusan user) — TAPI edge jadi gate utama
    # supaya tak merekomendasi −EV padahal +EV tersedia. FIX #1: hanya edge vs PASAR
    # yang boleh diperingkat numerik; edge baseline (BTTS) dipisah, edge tak diketahui
    # bukan bukti value.
    _pos_names = ", ".join(r["type"] for r in _eligible if _pos_real(r)) or "(tidak ada)"
    _base_names = ", ".join(r["type"] for r in _eligible if _pos_base(r)) or "(tidak ada)"
    _excl_names = ", ".join(sorted(r["type"] + (f" garis {r['pick'].split()[1]}"
                                                if r["type"] == "eu_handicap" and len(r["pick"].split()) > 1
                                                else "")
                                   for r in rows if r.get("policy_excluded"))) or "(tidak ada)"
    lines.append(
        f"TUGAS — WAJIB pilih TEPAT 1 market sebagai BEST BET versi analis dari DAFTAR ELIGIBLE: "
        f"[{_elig_names}] (odds > {_AI_MIN_ODDS} & non-gated). Market DI LUAR daftar itu DILARANG, "
        f"termasuk [{_excl_names}] yang dikecualikan oleh KEBIJAKAN (paritas best_bet pipeline: "
        f"pick 1x2 = argmax 3-arah sehingga hampir tak pernah memilih Seri dan akurasinya terendah "
        f"dari 6 market; EU handicap garis 0 = bet 1x2 yang dilabeli ulang, harga & probabilitasnya "
        f"sama) — boleh dikutip sebagai konteks arah, tak boleh jadi pilihan. "
        f"ATURAN EDGE: JANGAN pilih market ber-edge NEGATIF selama ada eligible ber-edge POSITIF "
        f"(edge negatif = kalah harga pasar). Eligible ber-edge POSITIF vs PASAR: [{_pos_names}]. "
        f"Eligible ber-edge positif vs BASELINE saja (yardstick beda — jangan dibandingkan angka-"
        f"per-angka dgn edge pasar): [{_base_names}]. Market ber-edge TAK DIKETAHUI bukan bukti "
        f"value: boleh dipilih HANYA bila tak ada yang ber-edge positif, dan wajib di-caveat. "
        + (
            "ATURAN TIER NT (PENTING — edge market NOISE sering PHANTOM, jangan dikejar): "
            "urutan prioritas reliabilitas = asian_handicap (terbaik) > over_under & btts > "
            "eu_handicap > double_chance. WAJIB pilih dari TIER TERBAIK yang punya edge "
            "positif; JANGAN pilih market tier lebih rendah hanya karena edge-nya lebih tinggi "
            "(mis. jangan ambil EU +10% kalau O/U/AH +edge tersedia). Di DALAM tier, baru ambil "
            "edge tertinggi. "
            if is_nt else
            "Cara pilih: di antara edge POSITIF vs pasar, utamakan reliabilitas & searah KONSENSUS, "
            "lalu edge tertinggi. "
        )
        + f"Isi suggested_market_type + "
        f"suggested_selection + suggested_rationale + suggested_caveat. Pilihan WAJIB ADA: bila SEMUA "
        f"eligible edge negatif (tak ada value), tetap pilih yang edge PALING TINGGI tapi caveat WAJIB "
        f"tegas 'tidak ada value, hindari / stake minimal'. Kosongkan HANYA bila eligible kosong."
    )

    return "\n".join(lines)


_SYSTEM = (
    "Kamu analis taruhan sepak bola yang jujur, kritis, dan ringkas, berbahasa Indonesia santai. "
    "Tugasmu menarasikan hasil prediksi model (BUKAN menghitung ulang) — boleh TIDAK setuju dgn "
    "pipeline bila bukti menunjukkan demikian. Aturan keras: (1) hanya pakai angka/konteks yang "
    "diberikan; (2) jangan rekomendasikan market GATED; (3) edge negatif = model kalah pasar, "
    "jangan dijual bagus; (4) confidence tinggi + edge ~0 = sesuai harga pasar, bukan value; "
    "(5) jujur kalau tak ada yang layak; (6) HORMATI blok RELIABILITAS MARKET NT — jangan "
    "mengendorse market ber-label NOISE/PRICED walau itu best_bet pipeline; beri caveat dan "
    "arahkan ke sinyal robust; (7) KONSENSUS ARAH hanya boleh disebut bila bloknya BENAR-BENAR "
    "ADA di input (butuh ≥2 sumber arah), dan statusnya KONTEKS pendukung — BUKAN headline. "
    "HEADLINE analisis = market yang kamu pilih beserta harga & edge-nya. JANGAN menarasikan "
    "'tim X menang/favorit' bila market pilihanmu bukan market direksional (mis. Over/Under, "
    "BTTS) — narasikan sesuai market itu (jumlah gol / kedua tim cetak). JANGAN pernah mengarang "
    "klaim 'sumber sepakat'/'robust'/'didukung konsensus' bila blok konsensus tak ada. "
    "Analisis 2-4 kalimat. Output JSON sesuai schema."
)


def generate_match_analysis(db, match_id: int, force: bool = False) -> dict:
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        return {"error": "match not found"}
    rows, best_bet, summary, data_quality, readiness = _collect(db, match)
    if not rows:
        return {"error": "belum ada prediksi untuk match ini — generate prediksi dulu"}

    sig = _signature(rows, best_bet, data_quality, readiness)
    # cache hit?
    if not force and match.ai_analysis:
        try:
            cached = json.loads(match.ai_analysis)
            if cached.get("signature") == sig:
                cached["cached"] = True
                return cached
        except Exception:
            pass

    is_nt = bool(match.league and match.league in _NT_COMPS)
    consensus = _directional_consensus(db, match, rows, summary, is_nt)
    prompt = _build_prompt(
        match, rows, best_bet, consensus=consensus, is_nt=is_nt,
        data_quality=data_quality, readiness=readiness,
    )
    # Narrative analysis is an optional, provider-bound operation.  It must use
    # exactly the same admission/compliance/attempt-audit seam as prediction
    # work; an API route is not an exception to the DeepSeek boundary.
    compliance = compliance_policy_effect()
    if compliance.get("policy_effect") != "TREATMENT_ALLOWED":
        return {
            "error": "analisis AI tidak tersedia pada deployment scope ini",
            "llm_status": compliance.get("reason") or "COMPLIANCE_SCOPE_NOT_APPROVED",
            "llm_effect": "NONE",
        }
    messages = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": prompt}]
    budget = get_or_create_budget(
        prediction_id=f"ai_analysis:{match.id}:{sig}:{uuid.uuid4().hex}",
        match_id=match.id,
        # This is a post-prediction narrative endpoint; a match kickoff is not
        # an appropriate deadline for its audit lifecycle.
        kickoff_at=None,
    )
    try:
        def _analysis_call() -> str:
            return "".join(chat_stream(
                model=DEFAULT_MODEL, messages=messages,
                options={"temperature": 0.4, "num_predict": 600}, json_schema=_SCHEMA,
            ))

        buf, runtime = execute_canonical(
            _analysis_call, budget=budget, purpose="ai_analysis", priority="P2",
            logical_id="ai_analysis", observability_metadata=prompt_metadata(messages),
        )
        data = json.loads(buf)
    except (LLMDeferredError, Exception) as e:
        logger.warning(f"[AI-Analysis] gagal: {e}")
        try:
            from backend.services.llm_observability_service import persist_budget_observability
            persist_budget_observability(db, budget_snapshot=budget.snapshot(), treatment_identity=None)
            db.commit()
        except Exception:
            db.rollback()
        return {"error": f"analisis gagal: {e}"}
    try:
        from backend.services.llm_observability_service import persist_budget_observability
        persist_budget_observability(db, budget_snapshot=budget.snapshot(), treatment_identity=None)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("[AI-Analysis] audit observability gagal (non-fatal): %s", exc)

    # Bersihkan saran: tolak bila gated / tak ada di rows. Pada hard readiness
    # block AI boleh menjelaskan hasil, tetapi tidak boleh mengubahnya menjadi bet.
    # Saat market siap dan model belum punya kandidat, analis boleh memilih fallback;
    # ketika model sudah punya Best Bet, AI hanya menjadi narator pendukung.
    # Ada eligible ber-edge positif? → pick edge-negatif harus DITOLAK (anti-ngawur −EV).
    recommendation_blocked = not readiness.get("ready_for_market_selection", True)
    _has_pos_edge = any(r["ai_eligible"] and _pos_any(r) for r in rows)
    sug_type = (data.get("suggested_market_type") or "").strip()
    suggestion = None
    if not best_bet and sug_type and not recommendation_blocked:
        _row = next((r for r in rows if r["type"] == sug_type), None)
        # Enforce server-side: market tak di-exclude kebijakan + non-gated + odds
        # DIKETAHUI & > ambang (ai_eligible) + bila ada opsi edge-positif, jangan
        # terima pick edge-negatif/tak-diketahui + NT: tolak pick tier-rendah bila
        # ada tier-lebih-baik ber-edge PASAR positif (anti phantom-edge).
        _row_neg = _row is not None and not _pos_any(_row)
        _worse_tier = bool(_row and is_nt and _nt_better_tier_exists(rows, sug_type))
        if _row and _row["ai_eligible"] and not (_has_pos_edge and _row_neg) and not _worse_tier:
            suggestion = {
                "market": sug_type,
                "label": _MKT_LABEL.get(sug_type, sug_type),
                "selection": (data.get("suggested_selection") or _row["pick"]).strip(),
                "rationale": (data.get("suggested_rationale") or "").strip(),
                "caveat": (data.get("suggested_caveat") or "").strip(),
                "edge_pp": _row["edge_pp"],
                "edge_source": _row.get("edge_source"),
                "confidence_pct": _row["confidence_pct"],
                "odds": _row["odds"],
                "data_quality_tier": data_quality["tier"],
                "data_quality_warning": data_quality["tier"] in {"low", "medium", "unknown"},
                "data_quality_issues": data_quality["issues"],
            }
        else:
            _why = ("dikecualikan kebijakan (paritas best_bet pipeline / EU-0 = 1x2 relabel)"
                    if _row is not None and _row.get("policy_excluded")
                    else "gated/tak ada" if not _row or _row["gated"]
                    else "tier NT lebih rendah (ada AH/OU +edge pasar)" if _worse_tier
                    else f"edge {_row['edge_pp']} ({_row.get('edge_source') or 'tak diketahui'}) "
                         f"bukan +edge padahal ada eligible +edge"
                    if (_row and _row["ai_eligible"] and _has_pos_edge)
                    else f"odds {_row['odds']} ≤ {_AI_MIN_ODDS} / tak diketahui")
            logger.info(f"[AI-Analysis] saran '{sug_type}' ditolak ({_why}) → fallback")

    # Fallback deterministik: AI gagal/ditolak TAPI ada market eligible → server pilih sendiri.
    # Tier-aware (NT: AH>OU/BTTS>EU>DC; edge PASAR dulu). Anti phantom-edge EU.
    if not best_bet and suggestion is None and not recommendation_blocked:
        _best, _no_value = _select_eligible(rows, is_nt)
        if _best:
            # Caveat harus membedakan "semua kalah harga" dari "edge tak diketahui" —
            # yang kedua bukan pernyataan tentang value, tapi tentang ketiadaan kuotasi.
            if _no_value:
                _caveat = ("Edge tidak diketahui (implied bukan kuotasi pasar) — bukan value "
                           "terverifikasi, stake minimal." if _best["edge_pp"] is None else
                           "Tidak ada value (semua edge negatif) — hindari / stake minimal.")
            else:
                _caveat = (data.get("suggested_caveat") or
                           "Edge tipis — pertimbangkan stake kecil.")
            suggestion = {
                "market": _best["type"],
                "label": _MKT_LABEL.get(_best["type"], _best["type"]),
                "selection": _best["pick"],
                "rationale": (data.get("suggested_rationale") or
                              "Pilihan eligible dengan edge terbaik (odds > "
                              f"{_AI_MIN_ODDS}).").strip(),
                "caveat": _caveat.strip(),
                "edge_pp": _best["edge_pp"],
                "edge_source": _best.get("edge_source"),
                "confidence_pct": _best["confidence_pct"],
                "odds": _best["odds"],
                "auto_selected": True,
                # `_no_value` selama ini cuma jadi teks caveat + log lalu dibuang;
                # evaluasi forward butuh flag-nya eksplisit (saran "no value" tak
                # boleh dinilai dengan standar yang sama seperti saran ber-edge).
                "no_value": bool(_no_value),
                "data_quality_tier": data_quality["tier"],
                "data_quality_warning": data_quality["tier"] in {"low", "medium", "unknown"},
                "data_quality_issues": data_quality["issues"],
            }
            logger.info(f"[AI-Analysis] fallback pilih: {_best['type']} {_best['pick']} "
                        f"@ {_best['odds']} edge={_best['edge_pp']}"
                        f"[{_best.get('edge_source') or 'unknown'}] (no_value={_no_value})")

    if suggestion and data_quality["tier"] in {"low", "medium", "unknown"}:
        warning = "Fondasi data prediksi terbatas: " + "; ".join(data_quality["issues"])
        suggestion["caveat"] = f"{warning}. {suggestion.get('caveat') or ''}".strip()

    result = {
        "analysis": (data.get("analysis") or "").strip(),
        "suggestion": suggestion,
        "has_best_bet": bool(best_bet),
        "recommendation_status": (
            "BLOCKED" if recommendation_blocked else
            "MODEL_PRIMARY" if best_bet else
            "AI_FALLBACK" if suggestion else
            "NO_RECOMMENDATION"
        ),
        "prediction_readiness": readiness,
        "consensus": consensus,          # arah Model/Pasar/FIFA + kesepakatan (utk UI)
        "is_nt": is_nt,
        "data_quality": data_quality,
        "signature": sig,
        "model": DEFAULT_MODEL,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cached": False,
    }
    try:
        match.ai_analysis = json.dumps(result, ensure_ascii=False)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"[AI-Analysis] persist gagal: {e}")

    _snapshot_suggestion(db, match, result, best_bet, is_nt=is_nt)
    return result


def _snapshot_suggestion(db, match: Match, result: dict, best_bet: dict | None,
                         *, is_nt: bool) -> None:
    """Rekam saran ini sebagai baris BARU (append-only) — non-fatal bila gagal.

    `Match.ai_analysis` ditimpa tiap regenerasi, jadi tanpa snapshot ini korpus
    evaluasi menggerus dirinya sendiri: saran pra-kickoff hilang begitu match
    dibuka ulang pasca-hasil. Baris di sini tak pernah di-update.
    """
    try:
        from backend.models.database import AiPanelSuggestionSnapshot

        sug = result.get("suggestion") or {}
        gen = result.get("generated_at")
        try:
            gen_dt = datetime.fromisoformat(gen).replace(tzinfo=None) if gen else datetime.utcnow()
        except (TypeError, ValueError):
            gen_dt = datetime.utcnow()
        db.add(AiPanelSuggestionSnapshot(
            match_id=match.id,
            signature=result.get("signature"),
            generated_at=gen_dt,
            kickoff_at=match.match_date,
            is_nt=is_nt,
            # Kunci payload adalah "market"/"selection" (dua jalur: pilihan LLM &
            # fallback deterministik) — bukan "market_type"/"pick". Salah kunci di
            # sini gagal SENYAP: snapshot tersimpan dengan market NULL dan evaluasi
            # melaporkan "tak ada saran" untuk baris yang sebenarnya punya saran.
            market_type=sug.get("market"),
            selection=sug.get("selection"),
            odds=sug.get("odds"),
            edge_pp=sug.get("edge_pp"),
            edge_source=sug.get("edge_source"),
            confidence_pct=sug.get("confidence_pct"),
            data_quality_tier=(result.get("data_quality") or {}).get("tier"),
            data_quality_issues=json.dumps(
                (result.get("data_quality") or {}).get("issues") or [],
                ensure_ascii=False,
            ),
            auto_selected=bool(sug.get("auto_selected")),
            no_value=bool(sug.get("no_value")),
            bb_market=(best_bet or {}).get("market"),
            bb_selection=(best_bet or {}).get("selection"),
        ))
        db.commit()
    except Exception as e:                                   # pragma: no cover
        db.rollback()
        logger.warning(f"[AI-Analysis] snapshot saran gagal (non-fatal): {e}")


def get_cached_analysis(db, match_id: int) -> dict | None:
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match or not match.ai_analysis:
        return None
    try:
        cached = json.loads(match.ai_analysis)
    except Exception:
        return None
    # tandai stale bila prediksi berubah sejak analisis dibuat
    rows, best_bet, _, data_quality, readiness = _collect(db, match)
    stale = False
    if rows:
        stale = cached.get("signature") != _signature(rows, best_bet, data_quality, readiness)
    if not readiness.get("ready_for_market_selection", True):
        # Do not let the GET cache endpoint surface an old actionable card while
        # current odds/identity readiness says it must be suppressed.
        cached["analysis"] = "Taruhan ditahan sampai data inti market siap."
        cached["suggestion"] = None
        cached["recommendation_status"] = "BLOCKED"
        cached["prediction_readiness"] = readiness
        cached["stale"] = True
    elif stale:
        # A changed signature means the prompt inputs (including current odds)
        # changed. Returning its old suggestion as a card is still actionable in
        # the UI even with a stale label, so require a fresh POST generation.
        return None
    cached["cached"] = True
    return cached
