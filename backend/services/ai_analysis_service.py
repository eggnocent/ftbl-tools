"""Analisis AI naratif atas hasil prediksi (gpt-4o-mini / provider aktif).

Membaca 6 market yang sudah diprediksi (Prediction rows + best_bet) lalu meminta
LLM menarasikan gambaran prediksi dalam Bahasa Indonesia. Jika TIDAK ada best_bet,
LLM menyarankan TEPAT 1 market (non-gated) sebagai pilihan diskresioner + caveat.

Grounded: LLM hanya diberi angka yang SUDAH dihitung pipeline (pick, confidence,
edge vs pasar, status gated/value) → tidak menghitung ulang / berhalusinasi. Untuk
saran, market yang `gated` dilarang; prioritas edge positif / value-bet; boleh bilang
"tidak ada yang layak" bila semua lemah.

Cache di Match.ai_analysis (JSON) dengan signature = hash dari prediksi saat ini →
re-generate prediksi otomatis meng-invalidate (signature beda). `force=True` paksa.
"""
import hashlib
import json
import logging
import re
from datetime import datetime, timezone

from backend.models.database import Match, Prediction
from backend.core.config import DEFAULT_MODEL
from backend.core.llm_provider import chat_stream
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
        _key = "over" if direction == "Over" else "under"
        if line is not None:
            _o = _interp_odds(summary.get("totals_lines"), line, _key)
            if _o is not None:
                return _o
        t = summary.get("totals") or {}
        return t.get(_key)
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
    """True bila ada market eligible +edge dgn tier LEBIH BAIK dari sug_type (NT only)."""
    st = _NT_BB_TIER.get(sug_type, 9)
    return any(r["ai_eligible"] and (r["edge_pp"] or -99) > 0
               and _NT_BB_TIER.get(r["type"], 9) < st for r in rows)


def _select_eligible(rows: list[dict], is_nt: bool) -> tuple[dict | None, bool]:
    """Pick deterministik dari eligible. +edge dulu; NT → tier reliabilitas (AH > OU/BTTS
    > EU/1x2 > DC) lalu edge tertinggi DALAM tier; non-NT → edge tertinggi. Bila semua
    eligible −edge → least-negative (no_value=True). Return (row|None, no_value)."""
    el = [r for r in rows if r["ai_eligible"]]
    if not el:
        return None, False
    pos = [r for r in el if (r["edge_pp"] or -99) > 0]
    if not pos:
        best = max(el, key=lambda r: (r["edge_pp"] if r["edge_pp"] is not None else -999.0,
                                      r["odds"] or 0, r["confidence_pct"]))
        return best, True
    if is_nt:
        best = min(pos, key=lambda r: (_NT_BB_TIER.get(r["type"], 9), -(r["edge_pp"] or -999.0)))
    else:
        best = max(pos, key=lambda r: (r["edge_pp"], r["odds"] or 0, r["confidence_pct"]))
    return best, False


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
    agreement = None
    if dirs:
        from collections import Counter
        top, cnt = Counter(dirs).most_common(1)[0]
        agreement = {"direction": top,
                     "team": match.home_team if top == "Home" else match.away_team,
                     "count": cnt, "total": len(dirs), "unanimous": cnt == len(dirs)}

    def _name(v):
        return {"Home": match.home_team, "Away": match.away_team, "Draw": "Seri"}.get(v, "?")
    return {"sources": {k: _name(v) for k, v in sources.items()}, "agreement": agreement}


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


def _edge_from_reasoning(reasoning: str | None) -> float | None:
    if not reasoning:
        return None
    m = _EDGE_RE.search(reasoning)
    return round(float(m.group(1)) - float(m.group(2)), 1) if m else None


def _collect(db, match: Match) -> tuple[list[dict], dict | None, dict | None]:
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
        rows.append({
            "type": t,
            "label": _MKT_LABEL.get(t, t),
            "pick": p.prediction_value,
            "confidence_pct": round((p.confidence or 0) * 100),
            "edge_pp": _edge_from_reasoning(p.reasoning),
            "gated": bool(p.is_gated),
            "value_bet": bool(p.is_value_bet),
            "odds": round(_odds, 2) if isinstance(_odds, (int, float)) else None,
            # eligible jadi saran AI: tidak gated + odds DIKETAHUI & > ambang
            "ai_eligible": (not bool(p.is_gated)) and isinstance(_odds, (int, float)) and _odds > _AI_MIN_ODDS,
        })
    best_bet = None
    if match.best_bet:
        try:
            best_bet = json.loads(match.best_bet)
        except Exception:
            best_bet = None
    return rows, best_bet, _summary


def _signature(rows: list[dict], best_bet: dict | None) -> str:
    payload = json.dumps(
        {"rows": [(r["type"], r["pick"], r["confidence_pct"], r["gated"], r["edge_pp"]) for r in rows],
         "bb": best_bet},
        sort_keys=True, ensure_ascii=False, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _build_prompt(match: Match, rows: list[dict], best_bet: dict | None,
                  consensus: dict | None = None, is_nt: bool = False) -> str:
    lines = [
        f"Pertandingan: {match.home_team} vs {match.away_team} ({match.league}).",
        "",
        "Hasil prediksi pipeline per market (Home = tuan rumah = tim kiri):",
    ]
    for r in rows:
        tags = []
        if r["gated"]:
            tags.append("GATED/dikecualikan")
        if r["value_bet"]:
            tags.append("VALUE-BET")
        if r["odds"] is not None and r["odds"] <= _AI_MIN_ODDS:
            tags.append(f"ODDS RENDAH ≤{_AI_MIN_ODDS} (tak boleh disarankan)")
        edge = f"{r['edge_pp']:+.1f}pp" if r["edge_pp"] is not None else "n/a"
        odds = f"{r['odds']:.2f}" if r["odds"] is not None else "n/a"
        lines.append(
            f"- {r['label']}: pilih '{r['pick']}' | odds {odds} | confidence {r['confidence_pct']}% | "
            f"edge vs pasar {edge}{' | ' + ', '.join(tags) if tags else ''}"
        )
    lines.append("")

    # Konsensus arah (sumber independen) — insight paling robust kalau sepakat.
    _ag = (consensus or {}).get("agreement")
    if _ag:
        _src = ", ".join(f"{k}:{v}" for k, v in (consensus.get("sources") or {}).items())
        _rob = "ROBUST — semua sumber sepakat" if _ag["unanimous"] else f"{_ag['count']}/{_ag['total']} sepakat"
        lines.append(
            f"KONSENSUS ARAH (sumber independen): {_src} → {_ag['count']}/{_ag['total']} ke "
            f"{_ag['team']} ({_rob}).")

    # Reliabilitas market NT (meta-knowledge audit) — supaya AI tak mengendorse market noise.
    if is_nt:
        lines.append("\nRELIABILITAS MARKET NT (audit leak-free n=58 — hipotesis KUAT, bukan kepastian):")
        for r in rows:
            rel = _NT_MARKET_RELIABILITY.get(r["type"])
            if rel:
                lines.append(f"  - {r['label']}: {rel[0]} — {rel[1]}")
    lines.append("")

    _eligible = [r for r in rows if r["ai_eligible"]]
    _elig_names = ", ".join(r["type"] for r in _eligible) or "(tidak ada)"
    _bb_mkt = (best_bet or {}).get("market")
    _bb_rel = _NT_MARKET_RELIABILITY.get(_bb_mkt) if (best_bet and is_nt) else None
    _bb_note = ""
    if best_bet:
        if _bb_rel and _bb_rel[0] in ("NOISE", "PRICED"):
            _bb_note = (
                f"Best bet PIPELINE = {_bb_mkt} {best_bet.get('selection')}, TAPI market itu "
                f"reliabilitas {_bb_rel[0]} di NT ({_bb_rel[1]}) → JANGAN otomatis ikut; pilih market "
                f"lebih andal (AH bila eligible) atau yang searah konsensus, dan caveat best bet pipeline. ")
        else:
            _bb_note = (
                f"Best bet PIPELINE = {_bb_mkt} {best_bet.get('selection')} — boleh kamu dukung sebagai "
                f"pilihanmu BILA memang terbaik di antara eligible. ")
    # WAJIB selalu pilih 1 best bet (keputusan user) — TAPI edge jadi gate utama
    # supaya tak merekomendasi −EV padahal +EV tersedia.
    _pos = [r for r in _eligible if (r["edge_pp"] or -99) > 0]
    _pos_names = ", ".join(r["type"] for r in _pos) or "(tidak ada)"
    lines.append(
        f"TUGAS — WAJIB pilih TEPAT 1 market sebagai BEST BET versi analis dari DAFTAR ELIGIBLE: "
        f"[{_elig_names}] (odds > {_AI_MIN_ODDS} & non-gated). {_bb_note}"
        f"ATURAN EDGE: JANGAN pilih market ber-edge NEGATIF selama ada eligible ber-edge POSITIF "
        f"(edge negatif = kalah harga pasar). Eligible ber-edge POSITIF: [{_pos_names}]. "
        + (
            "ATURAN TIER NT (PENTING — edge market NOISE sering PHANTOM, jangan dikejar): "
            "urutan prioritas reliabilitas = asian_handicap (terbaik) > over_under & btts > "
            "eu_handicap & 1x2 > double_chance. WAJIB pilih dari TIER TERBAIK yang punya edge "
            "positif; JANGAN pilih market tier lebih rendah hanya karena edge-nya lebih tinggi "
            "(mis. jangan ambil EU +10% kalau O/U/AH +edge tersedia). Di DALAM tier, baru ambil "
            "edge tertinggi. "
            if is_nt else
            "Cara pilih: di antara edge POSITIF, utamakan reliabilitas & searah KONSENSUS, lalu "
            "edge tertinggi. "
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
    "arahkan ke sinyal robust; (7) bila KONSENSUS ARAH kuat (sumber sepakat), itu insight utama — "
    "angkat & sebut tim favoritnya. Analisis 2-4 kalimat. Output JSON sesuai schema."
)


def generate_match_analysis(db, match_id: int, force: bool = False) -> dict:
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        return {"error": "match not found"}
    rows, best_bet, summary = _collect(db, match)
    if not rows:
        return {"error": "belum ada prediksi untuk match ini — generate prediksi dulu"}

    sig = _signature(rows, best_bet)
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
    prompt = _build_prompt(match, rows, best_bet, consensus=consensus, is_nt=is_nt)
    try:
        buf = "".join(chat_stream(
            model=DEFAULT_MODEL,
            messages=[{"role": "system", "content": _SYSTEM},
                      {"role": "user", "content": prompt}],
            options={"temperature": 0.4, "num_predict": 600},
            json_schema=_SCHEMA,
        ))
        data = json.loads(buf)
    except Exception as e:
        logger.warning(f"[AI-Analysis] gagal: {e}")
        return {"error": f"analisis gagal: {e}"}

    # bersihkan saran: tolak bila gated / tak ada di rows. SELALU pilih (tak lagi
    # tergantung ada/tidaknya best_bet pipeline) — keputusan user: analyst harus selalu
    # punya best bet, walau pilihan sulit.
    # Ada eligible ber-edge positif? → pick edge-negatif harus DITOLAK (anti-ngawur −EV).
    _has_pos_edge = any(r["ai_eligible"] and (r["edge_pp"] or -99) > 0 for r in rows)
    sug_type = (data.get("suggested_market_type") or "").strip()
    suggestion = None
    if sug_type:
        _row = next((r for r in rows if r["type"] == sug_type), None)
        # Enforce server-side: non-gated + odds DIKETAHUI & > ambang (ai_eligible)
        # + bila ada opsi edge-positif, jangan terima pick edge-negatif
        # + NT: tolak pick tier-rendah bila ada tier-lebih-baik +edge (anti phantom-edge).
        _row_neg = _row and (_row["edge_pp"] or -99) <= 0
        _worse_tier = bool(_row and is_nt and _nt_better_tier_exists(rows, sug_type))
        if _row and _row["ai_eligible"] and not (_has_pos_edge and _row_neg) and not _worse_tier:
            suggestion = {
                "market": sug_type,
                "label": _MKT_LABEL.get(sug_type, sug_type),
                "selection": (data.get("suggested_selection") or _row["pick"]).strip(),
                "rationale": (data.get("suggested_rationale") or "").strip(),
                "caveat": (data.get("suggested_caveat") or "").strip(),
                "edge_pp": _row["edge_pp"],
                "confidence_pct": _row["confidence_pct"],
                "odds": _row["odds"],
            }
        else:
            _why = ("gated/tak ada" if not _row or _row["gated"]
                    else "tier NT lebih rendah (ada AH/OU +edge)" if _worse_tier
                    else f"edge {_row['edge_pp']} negatif padahal ada eligible +edge" if (_row and _row["ai_eligible"] and _has_pos_edge)
                    else f"odds {_row['odds']} ≤ {_AI_MIN_ODDS} / tak diketahui")
            logger.info(f"[AI-Analysis] saran '{sug_type}' ditolak ({_why}) → fallback")

    # Fallback deterministik: AI gagal/ditolak TAPI ada market eligible → server pilih sendiri.
    # Tier-aware (NT: AH>OU/BTTS>EU/1x2>DC; +edge dulu). Anti phantom-edge EU.
    if suggestion is None:
        _best, _no_value = _select_eligible(rows, is_nt)
        if _best:
            suggestion = {
                "market": _best["type"],
                "label": _MKT_LABEL.get(_best["type"], _best["type"]),
                "selection": _best["pick"],
                "rationale": (data.get("suggested_rationale") or
                              "Pilihan eligible dengan edge terbaik (odds > "
                              f"{_AI_MIN_ODDS}).").strip(),
                "caveat": (("Tidak ada value (semua edge negatif) — hindari / stake minimal."
                            if _no_value else (data.get("suggested_caveat") or
                                               "Edge tipis — pertimbangkan stake kecil."))).strip(),
                "edge_pp": _best["edge_pp"],
                "confidence_pct": _best["confidence_pct"],
                "odds": _best["odds"],
                "auto_selected": True,
            }
            logger.info(f"[AI-Analysis] fallback pilih: {_best['type']} {_best['pick']} "
                        f"@ {_best['odds']} edge={_best['edge_pp']} (no_value={_no_value})")

    result = {
        "analysis": (data.get("analysis") or "").strip(),
        "suggestion": suggestion,
        "has_best_bet": bool(best_bet),
        "consensus": consensus,          # arah Model/Pasar/FIFA + kesepakatan (utk UI)
        "is_nt": is_nt,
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
    return result


def get_cached_analysis(db, match_id: int) -> dict | None:
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match or not match.ai_analysis:
        return None
    try:
        cached = json.loads(match.ai_analysis)
    except Exception:
        return None
    # tandai stale bila prediksi berubah sejak analisis dibuat
    rows, best_bet, _ = _collect(db, match)
    if rows:
        cached["stale"] = cached.get("signature") != _signature(rows, best_bet)
    cached["cached"] = True
    return cached
