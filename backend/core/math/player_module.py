"""
Player module — DELTA-vs-baseline, capped/gated/auditable modifier λ (per-tim).

Prinsip (diskusi user+teman, uji leak-free n=20 masih null): player JANGAN jadi kekuatan
ABSOLUT tim (double-count team-xG). Yang dihitung = DELTA: XI hari ini vs XI normal tim,
absensi kunci vs kekuatan normal, GK/def absence. Masuk λ sebagai multiplier KECIL (cap ±5%),
HANYA bila coverage/reliability cukup (status per-tim). Sparse → tetap diolah & di-output,
tapi status LOW_CONFIDENCE/PROMPT_ONLY (TIDAK dipaksa ke λ). Auditable: status+coverage+
reasons per match. Konstanta v1 — TUNABLE (Tahap 3 baru di-learn).
"""
import json
import math

# Shrinkage / impact
_W_MIN_DENOM = 900.0
_TOUCHES_SCALE = 50.0
_POS_BASELINE = {"FWD": 0.40, "MID": 0.15, "DEF": 0.05, "GK": 0.01}
_DEF_WEIGHT = {"GK": 1.0, "DEF": 0.8, "MID": 0.35, "FWD": 0.0}

# Skala delta → z (v1, belum dikalibrasi)
_SCALE_ATT_DELTA = 0.45
_SCALE_MISS_ATT  = 0.30
_SCALE_MISS_DEF  = 0.50

# Beta multiplier (v1)
_BETA_ATT      = 0.05
_BETA_MISS_ATT = 0.04
_BETA_OPP_DEF  = 0.04
_BETA_GK       = 0.03
_CLAMP = (0.95, 1.05)   # cap ±5% — jangan buka ±10% sblm backtest positif

# Threshold status per-tim
_ACT_COVERAGE   = 0.75
_ACT_RELIABILITY = 0.50
_ACT_ATT_DATA   = 4
_LOW_COVERAGE   = 0.50    # < ini → PROMPT_ONLY
_OPP_MIN_COV    = 0.50    # cross-team term (opp def/gk) dihitung hanya bila opp coverage ≥ ini


def _pos_group(position: str | None) -> str:
    p = (position or "").upper()
    if p in ("G", "GK") or "KEEPER" in p:
        return "GK"
    if p in ("D", "DEF", "CB", "LB", "RB", "FB") or "BACK" in p:
        return "DEF"
    if p in ("F", "FW", "FWD", "ST") or "STRIKER" in p or "WING" in p or "FORWARD" in p:
        return "FWD"
    return "MID"


def _season(p: dict) -> dict:
    try:
        return json.loads(p.get("season_stats_json") or "{}")
    except Exception:
        return {}


def _per90(ss: dict, key: str):
    s = ss.get(key)
    return s.get("per90") if isinstance(s, dict) else None


def _att_impact_90(p: dict) -> float | None:
    ss = _season(p)
    npxg = _per90(ss, "non_penalty_xg") or _per90(ss, "expected_goals") or p.get("xg_pg")
    xa = _per90(ss, "expected_assists") or p.get("xa_pg")
    tob = _per90(ss, "touches_in_opposition_box")
    if npxg is None and xa is None:
        return None
    raw = 0.55 * (npxg or 0.0) + 0.35 * (xa or 0.0) + 0.10 * ((tob or 0.0) / _TOUCHES_SCALE)
    mins = float(p.get("minutes") or 0)
    w = mins / (mins + _W_MIN_DENOM)
    base = _POS_BASELINE.get(_pos_group(p.get("position")), 0.15)
    return round(w * raw + (1 - w) * base, 4)


def _reliability(p: dict) -> float:
    mins = float(p.get("minutes") or 0)
    return round(mins / (mins + _W_MIN_DENOM), 3)


def _team_report(team_name: str, lineup_players: list[dict], squad_rows: list) -> dict:
    starters = [p for p in lineup_players if p.get("is_starting")]
    missing  = [p for p in lineup_players if not p.get("is_starting")]

    # lineup_att (XI hari ini)
    s_valid = [(_att_impact_90(p), p) for p in starters]
    s_valid = [(v, p) for v, p in s_valid if v is not None]
    lineup_att = round(sum(v for v, _ in s_valid), 3) if s_valid else None

    # baseline_att (XI normal = top-11 menit skuad)
    squad = [{"minutes": getattr(r, "minutes", None), "position": getattr(r, "position", None),
              "season_stats_json": getattr(r, "season_stats_json", None),
              "xg_pg": getattr(r, "xg_pg", None), "xa_pg": getattr(r, "xa_pg", None)}
             for r in squad_rows]
    squad.sort(key=lambda x: (x.get("minutes") or 0), reverse=True)
    b_valid = [v for v in (_att_impact_90(p) for p in squad[:11]) if v is not None]
    baseline_att = round(sum(b_valid), 3) if b_valid else None

    att_delta = att_delta_z = None
    if lineup_att is not None and baseline_att is not None:
        att_delta = round(lineup_att - baseline_att, 3)
        att_delta_z = round(att_delta / _SCALE_ATT_DELTA, 3)

    # missing losses + GK absence
    miss_att = miss_def = 0.0
    gk_absence = 0
    miss_names = []
    for p in missing:
        grp = _pos_group(p.get("position"))
        rel = _reliability(p)
        imp = _att_impact_90(p)
        if imp is not None:
            miss_att += imp * rel
        miss_def += _DEF_WEIGHT.get(grp, 0.0) * rel
        if grp == "GK" and rel >= 0.4:
            gk_absence = 1
        if rel >= 0.4:
            miss_names.append(f"{p.get('player_name')}({grp})")
    miss_att = round(miss_att, 3)
    miss_def = round(miss_def, 3)

    # coverage & reliability
    cov = round(sum(min(float(p.get("minutes") or 0), 990) for p in starters) / (11 * 990), 3) if starters else 0.0
    n_min450 = sum(1 for p in starters if (p.get("minutes") or 0) >= 450)
    avg_rel = round(sum(_reliability(p) for p in starters) / len(starters), 3) if starters else 0.0
    n_att = len(s_valid)

    # status per-tim
    if not starters or n_att == 0:
        status = "SKIPPED"
    elif cov >= _ACT_COVERAGE and avg_rel >= _ACT_RELIABILITY and n_att >= _ACT_ATT_DATA:
        status = "ACTIVE"
    elif cov >= _LOW_COVERAGE:
        status = "LOW_CONFIDENCE"
    else:
        status = "PROMPT_ONLY"

    return {
        "team": team_name, "status": status,
        "coverage_score": cov, "reliability_score": avg_rel,
        "n_starters": len(starters), "n_att_data": n_att, "starters_min450": n_min450,
        "lineup_att": lineup_att, "baseline_att": baseline_att,
        "lineup_att_delta": att_delta, "att_delta_z": att_delta_z,
        "missing_att_loss": miss_att, "missing_def_loss": miss_def,
        "missing_att_z": round(miss_att / _SCALE_MISS_ATT, 3),
        "missing_def_z": round(miss_def / _SCALE_MISS_DEF, 3),
        "gk_absence_flag": gk_absence,
        "missing_key": miss_names,
    }


def _multiplier(own: dict, opp: dict) -> float:
    """player_multiplier λ tim (cross-team, coverage-aware). Term opp (def/gk) dihitung
    hanya bila opp coverage cukup (jangan paksa data sparse lawan masuk λ kita)."""
    z_att = max(-1.0, min(1.0, own.get("att_delta_z") or 0.0))
    z_ma  = own.get("missing_att_z") or 0.0
    opp_ok = (opp.get("coverage_score") or 0.0) >= _OPP_MIN_COV
    z_od  = (opp.get("missing_def_z") or 0.0) if opp_ok else 0.0
    gk    = (opp.get("gk_absence_flag") or 0) if opp_ok else 0
    m = math.exp(_BETA_ATT * z_att
                 - _BETA_MISS_ATT * z_ma
                 + _BETA_OPP_DEF * z_od
                 + _BETA_GK * gk)
    return round(max(_CLAMP[0], min(_CLAMP[1], m)), 4)


def compute_player_module(home_team, away_team, home_players, away_players,
                          home_squad_rows, away_squad_rows) -> dict:
    """Report + multiplier per-tim. Aplikasi ke λ dilakukan prediction_service (8f),
    HANYA utk tim ber-status ACTIVE. Modul ini SELALU output (tak skip senyap)."""
    h = _team_report(home_team, home_players or [], home_squad_rows or [])
    a = _team_report(away_team, away_players or [], away_squad_rows or [])

    h_mult = _multiplier(h, a)
    a_mult = _multiplier(a, h)
    h["player_lambda_multiplier"] = h_mult
    a["player_lambda_multiplier"] = a_mult

    reasons = []
    for side, rep in (("Home", h), ("Away", a)):
        if rep["att_delta_z"] is not None:
            if rep["att_delta_z"] >= 0.5:
                reasons.append(f"{side} lineup attacking delta DI ATAS baseline tim (z={rep['att_delta_z']:+.2f})")
            elif rep["att_delta_z"] <= -0.5:
                reasons.append(f"{side} lineup attacking delta DI BAWAH baseline tim (z={rep['att_delta_z']:+.2f})")
        if rep["gk_absence_flag"]:
            reasons.append(f"{side} GK utama absen")
        if rep["missing_key"]:
            reasons.append(f"{side} absen: {', '.join(rep['missing_key'][:3])}")
        if rep["status"] in ("LOW_CONFIDENCE", "PROMPT_ONLY"):
            reasons.append(f"{side} coverage xG tipis ({rep['coverage_score']}) → status {rep['status']}, "
                           f"adjustment {'tidak masuk λ' if rep['status']=='PROMPT_ONLY' else 'tidak masuk λ (low-conf)'}")
        elif rep["status"] == "SKIPPED":
            reasons.append(f"{side} tak ada data pemain → SKIPPED")

    overall = "ACTIVE" if (h["status"] == "ACTIVE" or a["status"] == "ACTIVE") else \
              ("LOW_CONFIDENCE" if "LOW_CONFIDENCE" in (h["status"], a["status"]) else
               ("PROMPT_ONLY" if "PROMPT_ONLY" in (h["status"], a["status"]) else "SKIPPED"))

    return {
        "player_module_status": overall,
        "home_player_lambda_multiplier": h_mult,
        "away_player_lambda_multiplier": a_mult,
        "player_coverage_score": {"home": h["coverage_score"], "away": a["coverage_score"]},
        "player_reliability_score": {"home": h["reliability_score"], "away": a["reliability_score"]},
        "lineup_att_delta": {"home": h["lineup_att_delta"], "away": a["lineup_att_delta"]},
        "missing_att_loss": {"home": h["missing_att_loss"], "away": a["missing_att_loss"]},
        "missing_def_loss": {"home": h["missing_def_loss"], "away": a["missing_def_loss"]},
        "gk_absence_flag": {"home": h["gk_absence_flag"], "away": a["gk_absence_flag"]},
        "player_module_reasons": reasons,
        "home": h, "away": a,
        # blok debug ringkas (audit per match)
        "debug": {
            "home_status": h["status"], "away_status": a["status"],
            "coverage": {"home": h["coverage_score"], "away": a["coverage_score"]},
            "reliability": {"home": h["reliability_score"], "away": a["reliability_score"]},
            "home_multiplier": h_mult, "away_multiplier": a_mult,
            "reasons": reasons,
        },
        "lambda_applied": {"home": False, "away": False},   # di-set prediction_service 8f
    }
