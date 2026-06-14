"""
Player module — feature vector kaya + role-aware impact + REPLACEMENT DELTA →
capped/gated/auditable λ modifier (per-tim).

Prinsip: JANGAN pakai kekuatan ABSOLUT pemain (double-count team-xG). Hitung DELTA:
impact pemain vs baseline posisi di skuad tim. Untuk WC, club stats = PRIOR kekuatan
pemain, di-pakai dalam bentuk DELTA (level liga ter-kanselasi: bandingkan pemain vs
rekan-setim NT-nya; level absolut WC ditangani DC-NT team λ). NT recent form di-report
terpisah (jangan samakan Eredivisie 1:1 dgn WC).

Output: feature vector per pemain + role impact + replacement delta + expected-minutes
contribution + lineup multiplier (cap ±5%) + status per-tim + debug top-contributors.
Konstanta v1 — TUNABLE (belum dikalibrasi; validasi forward).
"""
import json
import math

# ── shrinkage / skala ────────────────────────────────────────────────────────
_W_MIN_DENOM = 900.0
_TOUCHES_SCALE = 50.0
_FINISH_SHRINK = 0.25         # bobot goals−xG (finishing noise → shrink keras)
_SCALE_ATT_DELTA = 0.45
_SCALE_MISS_ATT = 0.30
_SCALE_MISS_DEF = 0.50
# baseline att-impact/90 per posisi (cold-start bila skuad tipis)
_POS_BASELINE = {"FWD": 0.40, "MID": 0.15, "DEF": 0.05, "GK": 0.01}
_DEF_WEIGHT = {"GK": 1.0, "DEF": 0.8, "MID": 0.35, "FWD": 0.0}
# bobot kontribusi SERANG (untuk λ-for) per role — npxG + assist + sentuhan
_ATT_ROLE = {"FWD": (1.00, 0.50, 0.10), "MID": (0.75, 0.70, 0.05),
             "DEF": (0.35, 0.35, 0.00), "GK": (0.0, 0.0, 0.0)}
# beta multiplier
_BETA_ATT, _BETA_MISS_ATT, _BETA_OPP_DEF, _BETA_GK = 0.05, 0.04, 0.04, 0.03
_CLAMP = (0.95, 1.05)
# status threshold
_ACT_COVERAGE, _ACT_RELIABILITY, _ACT_ATT_DATA = 0.75, 0.50, 4
_LOW_COVERAGE, _OPP_MIN_COV = 0.50, 0.50
# kompetisi NT (utk pisahkan club vs NT form dari match-log)
_NT_LEAGUE_HINTS = ("world cup", "friendl", "nations league", "qualific", "euro",
                    "copa", "cup of nations", "asian cup", "confederations", "gold cup")


def _pos_group(position: str | None) -> str:
    p = (position or "").upper()
    if p in ("G", "GK") or "KEEPER" in p:
        return "GK"
    if p in ("D", "DEF", "CB", "LB", "RB", "FB") or "BACK" in p:
        return "DEF"
    if p in ("F", "FW", "FWD", "ST", "CF") or "STRIKER" in p or "WING" in p or "FORWARD" in p:
        return "FWD"
    return "MID"


def _season(p):
    try:
        return json.loads(p.get("season_stats_json") or "{}")
    except Exception:
        return {}


def _p90(ss, key, fallback=None):
    s = ss.get(key)
    return s.get("per90") if isinstance(s, dict) else fallback


def _val(ss, key):
    s = ss.get(key)
    return s.get("value") if isinstance(s, dict) else None


def player_features(p: dict) -> dict:
    """Feature vector lengkap per pemain (availability + attacking + role-aware + NT form)."""
    ss = _season(p)
    mins = float(p.get("minutes") or 0)
    apps = float(p.get("appearances") or 0)
    rel = round(mins / (mins + _W_MIN_DENOM), 3)
    grp = _pos_group(p.get("position"))

    npxg90 = _p90(ss, "non_penalty_xg") or _p90(ss, "expected_goals") or p.get("xg_pg") or 0.0
    xa90   = _p90(ss, "expected_assists") or p.get("xa_pg") or 0.0
    shots90 = _p90(ss, "shots") or 0.0
    cc90   = _p90(ss, "chances_created") or 0.0
    tob90  = _p90(ss, "touches_in_opposition_box") or 0.0
    # finishing/creativity over-perform, di-shrink keras (noise)
    goals_t = _val(ss, "goals"); xg_t = _val(ss, "expected_goals")
    ass_t = _val(ss, "assists"); xa_t = _val(ss, "expected_assists")
    g_minus_xg = round((((goals_t or 0) - (xg_t or 0)) / max(apps, 1)) * rel * _FINISH_SHRINK, 4)
    a_minus_xa = round((((ass_t or 0) - (xa_t or 0)) / max(apps, 1)) * rel * _FINISH_SHRINK, 4)

    # defensive/keeper feature (untuk debug + missing/gk; bukan λ-for)
    da90 = _p90(ss, "defensive_actions") or 0.0
    rec90 = _p90(ss, "recoveries") or 0.0
    aer90 = _p90(ss, "aerials_won") or 0.0
    xga_on = _val(ss, "expected_goals_conceded")   # xG against while on pitch (total)
    gc_on  = _val(ss, "goals_conceded")
    goals_prevented = round((xga_on - gc_on), 2) if (xga_on is not None and gc_on is not None) else None

    # NT recent form dari match-log (pisahkan dari club; leak-free saat di-filter caller)
    nt = _nt_recent(p)

    # role-aware ATTACKING impact (untuk λ-for) — di-shrink ke baseline posisi
    wn, wa, wt = _ATT_ROLE.get(grp, (0.5, 0.5, 0.0))
    raw_att = wn * npxg90 + wa * xa90 + wt * (tob90 / _TOUCHES_SCALE) + g_minus_xg + a_minus_xa
    base = _POS_BASELINE.get(grp, 0.15)
    att_impact = round(rel * raw_att + (1 - rel) * base, 4)

    return {
        "name": p.get("player_name"), "pos": grp,
        "minutes": int(mins), "matches": int(apps),
        "minutes_per_match": round(mins / apps, 1) if apps else None,
        "reliability": rel,
        "npxg90": round(npxg90, 3), "xa90": round(xa90, 3), "shots90": round(shots90, 2),
        "chances_created90": round(cc90, 3), "touches_box90": round(tob90, 2),
        "goals_minus_xg_shrunk": g_minus_xg, "assists_minus_xa_shrunk": a_minus_xa,
        "def_actions90": round(da90, 2), "recoveries90": round(rec90, 2),
        "aerials90": round(aer90, 2), "goals_prevented": goals_prevented,
        "att_impact": att_impact,         # dipakai λ-for delta
        "nt_recent": nt,                   # club vs NT separation (WC)
    }


def _nt_recent(p: dict, max_matches: int = 12) -> dict:
    """Form NT terakhir dari match-log (kompetisi NT saja). Terpisah dari club stats."""
    try:
        log = json.loads(p.get("recent_matches_json") or "[]")
    except Exception:
        return {"nt_matches": 0}
    g = mins = apps = 0
    rts = []
    for m in log:
        lg = (m.get("leagueName") or "").lower()
        if not any(h in lg for h in _NT_LEAGUE_HINTS):
            continue
        if m.get("onBench"):
            continue
        g += m.get("goals") or 0
        mins += m.get("minutesPlayed") or 0
        apps += 1
        rt = (m.get("ratingProps") or {}).get("rating")
        if rt:
            rts.append(float(rt))
        if apps >= max_matches:
            break
    return {
        "nt_matches": apps, "nt_minutes": mins, "nt_goals": g,
        "nt_g90": round(g / mins * 90, 3) if mins >= 90 else None,
        "nt_avg_rating": round(sum(rts) / len(rts), 2) if rts else None,
    }


def _team_report(team_name: str, lineup_players: list[dict], squad_rows: list) -> dict:
    starters = [p for p in lineup_players if p.get("is_starting")]
    missing = [p for p in lineup_players if not p.get("is_starting")]

    feats = [player_features(p) for p in starters]
    feats = [f for f in feats if f]

    # baseline per-posisi dari skuad (replacement baseline)
    squad_feats = [player_features({
        "player_name": getattr(r, "player_name", None), "position": getattr(r, "position", None),
        "minutes": getattr(r, "minutes", None), "appearances": getattr(r, "appearances", None),
        "season_stats_json": getattr(r, "season_stats_json", None),
        "recent_matches_json": getattr(r, "recent_matches_json", None),
        "xg_pg": getattr(r, "xg_pg", None), "xa_pg": getattr(r, "xa_pg", None),
    }) for r in squad_rows]
    pos_baseline = {}
    for grp in ("FWD", "MID", "DEF", "GK"):
        vals = [f["att_impact"] for f in squad_feats if f["pos"] == grp and f["minutes"] >= 270]
        pos_baseline[grp] = round(sum(vals) / len(vals), 4) if vals else _POS_BASELINE[grp]

    # replacement delta + expected-minutes contribution per starter
    contribs = []
    for f in feats:
        base = pos_baseline.get(f["pos"], _POS_BASELINE[f["pos"]])
        delta = f["att_impact"] - base
        exp_min = 90.0 if f["minutes"] >= 270 else max(45.0, f["minutes"] / max(f["matches"], 1))
        contrib = round(delta * exp_min / 90.0, 4)
        contribs.append({"name": f["name"], "pos": f["pos"], "delta": round(delta, 4),
                         "exp_min": round(exp_min), "contribution": contrib,
                         "npxg90": f["npxg90"], "xa90": f["xa90"], "reliability": f["reliability"]})
    lineup_att_delta = round(sum(c["contribution"] for c in contribs), 3) if contribs else None
    att_delta_z = round(lineup_att_delta / _SCALE_ATT_DELTA, 3) if lineup_att_delta is not None else None

    # missing losses + GK absence (vs kekuatan normal)
    miss_att = miss_def = 0.0
    gk_absence = 0
    miss_names = []
    for p in missing:
        mf = player_features(p)
        grp = mf["pos"]; rel = mf["reliability"]
        base = pos_baseline.get(grp, _POS_BASELINE[grp])
        miss_att += max(0.0, mf["att_impact"] - base * 0.5) * rel   # kehilangan att di atas pengganti
        miss_def += _DEF_WEIGHT.get(grp, 0.0) * rel
        if grp == "GK" and rel >= 0.4:
            gk_absence = 1
        if rel >= 0.4:
            miss_names.append(f"{mf['name']}({grp})")
    miss_att, miss_def = round(miss_att, 3), round(miss_def, 3)

    cov = round(sum(min(float(p.get("minutes") or 0), 990) for p in starters) / (11 * 990), 3) if starters else 0.0
    avg_rel = round(sum(f["reliability"] for f in feats) / len(feats), 3) if feats else 0.0
    n_att = sum(1 for f in feats if f["npxg90"] or f["xa90"])

    if not starters or n_att == 0:
        status = "SKIPPED"
    elif cov >= _ACT_COVERAGE and avg_rel >= _ACT_RELIABILITY and n_att >= _ACT_ATT_DATA:
        status = "ACTIVE"
    elif cov >= _LOW_COVERAGE:
        status = "LOW_CONFIDENCE"
    else:
        status = "PROMPT_ONLY"

    contribs_sorted = sorted(contribs, key=lambda c: c["contribution"], reverse=True)
    return {
        "team": team_name, "status": status,
        "coverage_score": cov, "reliability_score": avg_rel,
        "n_starters": len(starters), "n_att_data": n_att,
        "lineup_att_delta": lineup_att_delta, "att_delta_z": att_delta_z,
        "missing_att_loss": miss_att, "missing_def_loss": miss_def,
        "missing_att_z": round(miss_att / _SCALE_MISS_ATT, 3),
        "missing_def_z": round(miss_def / _SCALE_MISS_DEF, 3),
        "gk_absence_flag": gk_absence, "missing_key": miss_names,
        "replacement_baseline": pos_baseline,
        "top_positive": contribs_sorted[:3],
        "top_negative": contribs_sorted[-3:][::-1] if len(contribs_sorted) >= 1 else [],
        "features": feats,
    }


def _multiplier(own, opp):
    z_att = max(-1.0, min(1.0, own.get("att_delta_z") or 0.0))
    z_ma = own.get("missing_att_z") or 0.0
    opp_ok = (opp.get("coverage_score") or 0.0) >= _OPP_MIN_COV
    z_od = (opp.get("missing_def_z") or 0.0) if opp_ok else 0.0
    gk = (opp.get("gk_absence_flag") or 0) if opp_ok else 0
    m = math.exp(_BETA_ATT * z_att - _BETA_MISS_ATT * z_ma + _BETA_OPP_DEF * z_od + _BETA_GK * gk)
    return round(max(_CLAMP[0], min(_CLAMP[1], m)), 4)


def compute_player_module(home_team, away_team, home_players, away_players,
                          home_squad_rows, away_squad_rows) -> dict:
    h = _team_report(home_team, home_players or [], home_squad_rows or [])
    a = _team_report(away_team, away_players or [], away_squad_rows or [])
    h_mult, a_mult = _multiplier(h, a), _multiplier(a, h)
    h["player_lambda_multiplier"], a["player_lambda_multiplier"] = h_mult, a_mult

    reasons = []
    for side, rep in (("Home", h), ("Away", a)):
        if rep["att_delta_z"] is not None and abs(rep["att_delta_z"]) >= 0.5:
            tp = rep["top_positive"][0]["name"] if rep["top_positive"] else "?"
            reasons.append(f"{side} lineup attacking delta {'DI ATAS' if rep['att_delta_z']>0 else 'DI BAWAH'} "
                           f"baseline (z={rep['att_delta_z']:+.2f}; top: {tp})")
        if rep["gk_absence_flag"]:
            reasons.append(f"{side} GK utama absen")
        if rep["missing_key"]:
            reasons.append(f"{side} absen: {', '.join(rep['missing_key'][:3])}")
        if rep["status"] in ("LOW_CONFIDENCE", "PROMPT_ONLY", "SKIPPED"):
            reasons.append(f"{side} coverage tipis ({rep['coverage_score']}) → {rep['status']}, tidak masuk λ")

    overall = "ACTIVE" if "ACTIVE" in (h["status"], a["status"]) else \
        ("LOW_CONFIDENCE" if "LOW_CONFIDENCE" in (h["status"], a["status"]) else
         ("PROMPT_ONLY" if "PROMPT_ONLY" in (h["status"], a["status"]) else "SKIPPED"))

    def _dbg(rep, mult):
        return {"status": rep["status"], "coverage": rep["coverage_score"],
                "reliability": rep["reliability_score"], "multiplier": mult,
                "replacement_baseline": rep["replacement_baseline"],
                "top_positive": [f"{c['name']}({c['pos']}) Δ{c['delta']:+.2f}" for c in rep["top_positive"]],
                "top_negative": [f"{c['name']}({c['pos']}) Δ{c['delta']:+.2f}" for c in rep["top_negative"]],
                "missing": rep["missing_key"]}

    return {
        "player_module_status": overall,
        "home_player_lambda_multiplier": h_mult, "away_player_lambda_multiplier": a_mult,
        "player_coverage_score": {"home": h["coverage_score"], "away": a["coverage_score"]},
        "player_reliability_score": {"home": h["reliability_score"], "away": a["reliability_score"]},
        "lineup_att_delta": {"home": h["lineup_att_delta"], "away": a["lineup_att_delta"]},
        "missing_att_loss": {"home": h["missing_att_loss"], "away": a["missing_att_loss"]},
        "missing_def_loss": {"home": h["missing_def_loss"], "away": a["missing_def_loss"]},
        "gk_absence_flag": {"home": h["gk_absence_flag"], "away": a["gk_absence_flag"]},
        "player_module_reasons": reasons,
        "home": h, "away": a,
        "debug": {"home": _dbg(h, h_mult), "away": _dbg(a, a_mult), "reasons": reasons},
        "lambda_applied": {"home": False, "away": False},
    }
