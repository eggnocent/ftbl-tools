"""
Player module (Tahap 1) — feature report DELTA-vs-baseline, REPORT-ONLY (λ tak disentuh).

Prinsip (hasil diskusi + uji leak-free n=9): player details JANGAN jadi bahan utama λ
(double-count team-xG). Pakai sbg KOREKSI kecil: "apakah XI hari ini menyimpang dari
kekuatan NORMAL tim?". Modul ini MENGHITUNG delta + would-be multiplier + alasan, TAPI
TIDAK mengubah λ (Tahap 1). Output auditable utk prompt/log + validasi forward.

Sumber per-pemain: kolom `season_stats_json` (per90 + percentile native FotMob) + `minutes`,
`position`, `is_starting`. Baseline ("XI normal") = top-11 by minutes dari skuad tim (rows
FotMob tim tsb). Semua konstanta v1 — TUNABLE, belum dikalibrasi.
"""
import json
import math

# Konstanta v1 (belum dikalibrasi — Tahap 3 baru di-learn)
_W_MIN_DENOM = 900.0          # w_minutes = min/(min+900) → shrinkage reliability
_TOUCHES_SCALE = 50.0         # normalisasi touches_opp_box/90 ke skala gol
_SCALE_ATT_DELTA = 0.45       # delta att (gol-unit) → z (≈ 1 starter top hilang)
_BETA_ATT = 0.05             # att-delta XI sendiri → λ sendiri
_BETA_MISS_ATT = 0.04        # missing attacker sendiri → TURUNkan λ sendiri
_BETA_OPP_DEF = 0.04         # opponent missing defender → NAIKkan λ sendiri
_CLAMP = (0.95, 1.05)        # cap awal ±5% (Tahap 2). Buka ±10% hanya stlh validasi besar.
# Baseline att_impact/90 per grup posisi (utk shrinkage pemain low-minutes)
_POS_BASELINE = {"FWD": 0.40, "MID": 0.15, "DEF": 0.05, "GK": 0.01}
# Bobot "loss" defensif per grup saat pemain absen (CB/DM/GK paling berdampak ke λ lawan)
_DEF_WEIGHT = {"GK": 1.0, "DEF": 0.8, "MID": 0.35, "FWD": 0.0}


def _pos_group(position: str | None) -> str:
    p = (position or "").upper()
    if p in ("G", "GK") or "KEEPER" in p:
        return "GK"
    if p in ("D", "DEF") or "BACK" in p or p in ("CB", "LB", "RB", "FB"):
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
    """0.55·npxG90 + 0.35·xA90 + 0.10·(touches_opp_box90/scale), di-shrink ke baseline posisi."""
    ss = _season(p)
    npxg = _per90(ss, "non_penalty_xg")
    if npxg is None:
        npxg = _per90(ss, "expected_goals") or p.get("xg_pg")
    xa = _per90(ss, "expected_assists") or p.get("xa_pg")
    tob = _per90(ss, "touches_in_opposition_box")
    if npxg is None and xa is None:
        return None
    raw = 0.55 * (npxg or 0.0) + 0.35 * (xa or 0.0) + 0.10 * ((tob or 0.0) / _TOUCHES_SCALE)
    # shrinkage by minutes → baseline posisi
    mins = float(p.get("minutes") or 0)
    w = mins / (mins + _W_MIN_DENOM)
    base = _POS_BASELINE.get(_pos_group(p.get("position")), 0.15)
    return round(w * raw + (1 - w) * base, 4)


def _reliability(p: dict) -> float:
    mins = float(p.get("minutes") or 0)
    return round(mins / (mins + _W_MIN_DENOM), 3)


def _team_report(team_name: str, lineup_players: list[dict], squad_rows: list) -> dict:
    """Report satu tim. lineup_players = hasil join (starters + missing). squad_rows =
    semua PlayerStats fotmob tim (utk baseline normal-XI). λ TIDAK disentuh."""
    starters = [p for p in lineup_players if p.get("is_starting")]
    missing  = [p for p in lineup_players if not p.get("is_starting")]

    # lineup_att = Σ att_impact starter (confirmed XI → minutes_share≈1)
    s_imp = [(_att_impact_90(p), p) for p in starters]
    s_valid = [(v, p) for v, p in s_imp if v is not None]
    lineup_att = round(sum(v for v, _ in s_valid), 3) if s_valid else None

    # baseline_att = Σ att_impact "normal XI" = top-11 by minutes dari skuad
    squad = [{"minutes": getattr(r, "minutes", None), "position": getattr(r, "position", None),
              "season_stats_json": getattr(r, "season_stats_json", None),
              "xg_pg": getattr(r, "xg_pg", None), "xa_pg": getattr(r, "xa_pg", None),
              "player_name": getattr(r, "player_name", None)} for r in squad_rows]
    squad.sort(key=lambda x: (x.get("minutes") or 0), reverse=True)
    normal_xi = squad[:11]
    b_imp = [_att_impact_90(p) for p in normal_xi]
    b_valid = [v for v in b_imp if v is not None]
    baseline_att = round(sum(b_valid), 3) if b_valid else None

    att_delta = att_delta_z = None
    if lineup_att is not None and baseline_att is not None:
        att_delta = round(lineup_att - baseline_att, 3)
        att_delta_z = round(att_delta / _SCALE_ATT_DELTA, 3)

    # missing losses (pemain kunci absen)
    miss_att = 0.0
    miss_def = 0.0
    miss_names = []
    for p in missing:
        imp = _att_impact_90(p)
        rel = _reliability(p)
        grp = _pos_group(p.get("position"))
        if imp is not None:
            miss_att += imp * rel
        miss_def += _DEF_WEIGHT.get(grp, 0.0) * rel
        if rel >= 0.4:
            miss_names.append(f"{p.get('player_name')}({grp})")
    miss_att = round(miss_att, 3)
    miss_def = round(miss_def, 3)

    # coverage & reliability
    n_valid_min = sum(1 for p in starters if (p.get("minutes") or 0) >= 450)
    cov_minutes = round(sum(min(float(p.get("minutes") or 0), 990) for p in starters) / (11 * 990), 3) if starters else 0.0
    avg_rel = round(sum(_reliability(p) for p in starters) / len(starters), 3) if starters else 0.0
    n_att_data = len(s_valid)

    # would-be multiplier (DIHITUNG, TIDAK diterapkan Tahap 1)
    mult = None
    if att_delta_z is not None:
        z = max(-1.0, min(1.0, att_delta_z))
        m = math.exp(_BETA_ATT * z)
        mult = round(max(_CLAMP[0], min(_CLAMP[1], m)), 4)

    return {
        "team": team_name,
        "n_starters": len(starters),
        "n_att_data": n_att_data,
        "coverage_minutes_pct": cov_minutes,
        "avg_reliability": avg_rel,
        "starters_min450": n_valid_min,
        "lineup_att": lineup_att,
        "baseline_att": baseline_att,
        "att_delta": att_delta,
        "att_delta_z": att_delta_z,
        "missing_att_loss": miss_att,
        "missing_def_loss": miss_def,
        "missing_key": miss_names,
        "would_be_multiplier": mult,   # informatif — TIDAK diterapkan ke λ (Tahap 1)
    }


def compute_player_module(home_team, away_team, home_players, away_players,
                          home_squad_rows, away_squad_rows) -> dict:
    """Report gabungan home+away + gate coverage + alasan. lambda_adjustment SELALU 0
    (Tahap 1). Return dict auditable."""
    h = _team_report(home_team, home_players or [], home_squad_rows or [])
    a = _team_report(away_team, away_players or [], away_squad_rows or [])

    def _gate(rep):
        # Gate "would-activate" (Tahap 2). coverage + reliability + cukup data serang.
        return (rep["coverage_minutes_pct"] >= 0.75
                and rep["starters_min450"] >= 7
                and rep["n_att_data"] >= 4)

    def _lambda_mult(own_att_z, own_miss_att, opp_miss_def):
        """Multiplier λ tim (cross-team, formula doc). att-delta sendiri (+),
        missing-att sendiri (−), opp missing-def (+). Clamp ±5%."""
        z = max(-1.0, min(1.0, own_att_z or 0.0))
        m = math.exp(_BETA_ATT * z
                     - _BETA_MISS_ATT * (own_miss_att or 0.0)
                     + _BETA_OPP_DEF * (opp_miss_def or 0.0))
        return round(max(_CLAMP[0], min(_CLAMP[1], m)), 4)

    # Multiplier final (DIHITUNG; diterapkan ke λ HANYA bila env PLAYER_MODULE_LAMBDA
    # aktif + gate lolos — lihat prediction_service step 8f). Tahap 1/default: TIDAK dipakai.
    home_mult = _lambda_mult(h["att_delta_z"], h["missing_att_loss"], a["missing_def_loss"])
    away_mult = _lambda_mult(a["att_delta_z"], a["missing_att_loss"], h["missing_def_loss"])

    reasons = []
    for side, rep in (("Home", h), ("Away", a)):
        if rep["att_delta_z"] is not None:
            if rep["att_delta_z"] >= 0.5:
                reasons.append(f"{side} XI sedikit DI ATAS baseline serang tim (z={rep['att_delta_z']:+.2f})")
            elif rep["att_delta_z"] <= -0.5:
                reasons.append(f"{side} XI DI BAWAH baseline serang tim (z={rep['att_delta_z']:+.2f})")
        if rep["missing_key"]:
            reasons.append(f"{side} absen kunci: {', '.join(rep['missing_key'][:4])}")

    return {
        "lineup_module_active": False,   # di-set True oleh prediction_service bila env+gate aktif
        "lambda_adjustment": 0,
        "would_activate_home": _gate(h),
        "would_activate_away": _gate(a),
        "home_lambda_multiplier": home_mult,
        "away_lambda_multiplier": away_mult,
        "home": h,
        "away": a,
        "main_reasons": reasons,
    }
