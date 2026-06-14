"""
Player module — feature vector kaya + role-aware impact + REPLACEMENT DELTA →
capped/gated/auditable λ modifier (per-tim) + shadow-variant logging.

Prinsip: JANGAN pakai kekuatan ABSOLUT pemain (double-count team-xG). Hitung DELTA:
impact pemain vs baseline posisi di skuad tim. Untuk WC, club stats = PRIOR kekuatan
pemain, di-pakai dalam bentuk DELTA. **CAVEAT (follow-up #1):** delta TIDAK sepenuhnya
meng-cancel level liga — skuad NT berisi pemain dari liga berbeda (Embolo Ligue 1 vs
rekan Bundesliga/MLS), jadi baseline campur-liga. Karena itu `adjusted_player_impact`
= att_impact × league_strength_factor disiapkan (factor default 1.0, schema-ready) agar
nanti impact bisa di-rescale ke referensi umum sebelum delta. NT recent form di-report
terpisah (jangan samakan Eredivisie 1:1 dgn WC).

Output: feature vector per pemain (+ league_strength_factor/source_confidence/
competition_tier/adjusted_player_impact) + role impact + replacement delta +
expected-minutes (leak-safe) contribution + lineup multiplier (cap ±5%) + status per-tim
+ shadow variants (team_only/missing_only/lineup_delta/full) + debug top-contributors.
Konstanta v1 — TUNABLE (belum dikalibrasi; validasi forward via harness_player_module.py).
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

# ── #1 league strength / competition tier (schema-ready; default 1.0) ─────────
# CATATAN: nilai SENGAJA default 1.0 — belum ada koefisien tervalidasi. Mengisi
# faktor "asal" = fabrikasi yg meracuni delta. Tabel di-stub kosong; isi setelah
# kalibrasi (mis. dari rating liga UEFA/Elo). _league_strength() return 1.0 sampai itu.
_LEAGUE_STRENGTH: dict[str, float] = {}     # substring nama liga → faktor (kosong = semua 1.0)
_TOP5_HINTS = ("premier league", "laliga", "la liga", "serie a", "bundesliga", "ligue 1")
_SECOND_HINTS = ("championship", "laliga 2", "serie b", "2. bundesliga", "ligue 2",
                 "eredivisie", "primeira", "liga portugal")


def _league_strength(league: str | None) -> float:
    lg = (league or "").lower()
    for k, v in _LEAGUE_STRENGTH.items():
        if k in lg:
            return float(v)
    return 1.0


def _competition_tier(league: str | None) -> str:
    lg = (league or "").lower()
    if any(h in lg for h in _NT_LEAGUE_HINTS):
        return "nt"
    if any(h in lg for h in _TOP5_HINTS):
        return "top5"
    if any(h in lg for h in _SECOND_HINTS):
        return "second"
    return "other" if lg else "unknown"


def _source_confidence(p: dict, has_deep: bool, apps: float) -> float:
    """Keyakinan DATA (bukan skala impact). Deep season stats + cukup apps → tinggi."""
    if not has_deep:
        return 0.3
    if apps >= 5:
        return 1.0
    if apps >= 2:
        return 0.6
    return 0.4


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
    """Feature vector lengkap per pemain (availability + attacking + role-aware + NT form +
    league-strength/source-confidence)."""
    ss = _season(p)
    has_deep = bool(ss)
    mins = float(p.get("minutes") or 0)
    apps = float(p.get("appearances") or 0)
    rel = round(mins / (mins + _W_MIN_DENOM), 3)
    grp = _pos_group(p.get("position"))
    league = p.get("league")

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

    # #1 league-strength rescale (default 1.0) — delta pakai adjusted, bukan raw
    lsf = _league_strength(league)
    adj_impact = round(att_impact * lsf, 4)

    return {
        "name": p.get("player_name"), "pos": grp,
        "league": league, "competition_tier": _competition_tier(league),
        "league_strength_factor": lsf,
        "source_confidence": _source_confidence(p, has_deep, apps),
        "minutes": int(mins), "matches": int(apps),
        "minutes_per_match": round(mins / apps, 1) if apps else None,
        "reliability": rel,
        "npxg90": round(npxg90, 3), "xa90": round(xa90, 3), "shots90": round(shots90, 2),
        "chances_created90": round(cc90, 3), "touches_box90": round(tob90, 2),
        "goals_minus_xg_shrunk": g_minus_xg, "assists_minus_xa_shrunk": a_minus_xa,
        "def_actions90": round(da90, 2), "recoveries90": round(rec90, 2),
        "aerials90": round(aer90, 2), "goals_prevented": goals_prevented,
        "att_impact": att_impact,                 # raw role impact
        "adjusted_player_impact": adj_impact,     # × league_strength_factor (dipakai delta)
        "nt_recent": nt,                          # club vs NT separation (WC)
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


def _expected_minutes(f: dict, is_confirmed: bool) -> tuple[float, str]:
    """#4 leak-safe expected minutes.

    Default (lineup BELUM confirmed = predicted XI): pakai HISTORICAL role
    (season minutes/match, leak-free) — JANGAN asumsikan 90 buta & JANGAN pakai
    menit aktual match ini. Confirmed XI (info sah pra-kickoff): starter → 90.
    """
    hist = min(90.0, f["minutes"] / f["matches"]) if f["matches"] else 0.0
    if is_confirmed:
        # XI dikonfirmasi sebelum KO → dia start; ekspektasi ≈90 (floor historis)
        return round(max(hist, 70.0) if hist > 0 else 90.0, 1), "confirmed_xi"
    # predicted XI → historical role (rotasi tercermin di hist < 90)
    return round(hist if hist > 0 else 45.0, 1), "historical_role"


def _team_report(team_name: str, lineup_players: list[dict], squad_rows: list,
                 lineup_confirmed: bool = False, bench_players: list | None = None) -> dict:
    starters = [p for p in lineup_players if p.get("is_starting")]
    missing = [p for p in lineup_players if not p.get("is_starting")]

    feats = [player_features(p) for p in starters]
    feats = [f for f in feats if f]

    # bench (pengganti hari ini) → replacement-level per posisi (pemain absen/ditarik
    # diganti dari bangku, bukan rata-rata skuad). Best att-impact bench per posisi.
    bench_feats = [player_features(p) for p in (bench_players or [])]
    bench_feats = [f for f in bench_feats if f]
    bench_by_pos: dict[str, float] = {}
    for bf in bench_feats:
        cur = bench_by_pos.get(bf["pos"])
        if cur is None or bf["adjusted_player_impact"] > cur:
            bench_by_pos[bf["pos"]] = bf["adjusted_player_impact"]
    bench_strength = round(sum(f["adjusted_player_impact"] for f in bench_feats) / len(bench_feats), 4) \
        if bench_feats else None

    # baseline per-posisi dari skuad (replacement baseline) — pakai adjusted_player_impact
    squad_feats = [player_features({
        "player_name": getattr(r, "player_name", None), "position": getattr(r, "position", None),
        "league": getattr(r, "league", None),
        "minutes": getattr(r, "minutes", None), "appearances": getattr(r, "appearances", None),
        "season_stats_json": getattr(r, "season_stats_json", None),
        "recent_matches_json": getattr(r, "recent_matches_json", None),
        "xg_pg": getattr(r, "xg_pg", None), "xa_pg": getattr(r, "xa_pg", None),
    }) for r in squad_rows]
    pos_baseline = {}
    for grp in ("FWD", "MID", "DEF", "GK"):
        vals = [f["adjusted_player_impact"] for f in squad_feats if f["pos"] == grp and f["minutes"] >= 270]
        pos_baseline[grp] = round(sum(vals) / len(vals), 4) if vals else _POS_BASELINE[grp]

    # replacement delta + expected-minutes contribution per starter
    contribs = []
    for f in feats:
        base = pos_baseline.get(f["pos"], _POS_BASELINE[f["pos"]])
        delta = f["adjusted_player_impact"] - base
        exp_min, exp_src = _expected_minutes(f, lineup_confirmed)
        contrib = round(delta * exp_min / 90.0, 4)
        contribs.append({"name": f["name"], "pos": f["pos"], "delta": round(delta, 4),
                         "exp_min": round(exp_min), "exp_min_source": exp_src,
                         "contribution": contrib, "npxg90": f["npxg90"], "xa90": f["xa90"],
                         "reliability": f["reliability"]})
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
        # pengganti = bench di posisi sama bila ada (lebih akurat); else baseline×0.5 (kasar)
        replacement = bench_by_pos.get(grp, base * 0.5)
        miss_att += max(0.0, mf["adjusted_player_impact"] - replacement) * rel   # att di atas pengganti
        miss_def += _DEF_WEIGHT.get(grp, 0.0) * rel
        if grp == "GK" and rel >= 0.4:
            gk_absence = 1
        if rel >= 0.4:
            miss_names.append(f"{mf['name']}({grp})")
    miss_att, miss_def = round(miss_att, 3), round(miss_def, 3)

    cov = round(sum(min(float(p.get("minutes") or 0), 990) for p in starters) / (11 * 990), 3) if starters else 0.0
    avg_rel = round(sum(f["reliability"] for f in feats) / len(feats), 3) if feats else 0.0
    n_att = sum(1 for f in feats if f["npxg90"] or f["xa90"])
    avg_src_conf = round(sum(f["source_confidence"] for f in feats) / len(feats), 3) if feats else 0.0

    if not starters or n_att == 0:
        status = "SKIPPED"
    elif cov >= _ACT_COVERAGE and avg_rel >= _ACT_RELIABILITY and n_att >= _ACT_ATT_DATA:
        status = "ACTIVE"
    elif cov >= _LOW_COVERAGE:
        status = "LOW_CONFIDENCE"
    else:
        status = "PROMPT_ONLY"

    injected = (status == "ACTIVE")     # #2: hanya ACTIVE yg masuk λ
    contribs_sorted = sorted(contribs, key=lambda c: c["contribution"], reverse=True)
    return {
        "team": team_name, "status": status, "injected_into_lambda": injected,
        "coverage_score": cov, "reliability_score": avg_rel,
        "source_confidence_avg": avg_src_conf,
        "n_starters": len(starters), "n_att_data": n_att,
        "lineup_confirmed": lineup_confirmed,
        "expected_minutes_source": ("confirmed" if lineup_confirmed else "historical_role"),
        "lineup_att_delta": lineup_att_delta, "att_delta_z": att_delta_z,
        "missing_att_loss": miss_att, "missing_def_loss": miss_def,
        "missing_att_z": round(miss_att / _SCALE_MISS_ATT, 3),
        "missing_def_z": round(miss_def / _SCALE_MISS_DEF, 3),
        "gk_absence_flag": gk_absence, "missing_key": miss_names,
        "replacement_baseline": pos_baseline,
        "n_bench": len(bench_feats), "bench_strength": bench_strength,
        "bench_by_pos": {k: round(v, 4) for k, v in bench_by_pos.items()},
        "top_positive": contribs_sorted[:3],
        "top_negative": contribs_sorted[-3:][::-1] if len(contribs_sorted) >= 1 else [],
        "features": feats,
    }


def _clamp(m):
    return round(max(_CLAMP[0], min(_CLAMP[1], m)), 4)


def _variant_mults(own, opp):
    """#3 shadow variants — semua dihitung, produksi pakai 'full'."""
    z_att = max(-1.0, min(1.0, own.get("att_delta_z") or 0.0))
    z_ma = own.get("missing_att_z") or 0.0
    opp_ok = (opp.get("coverage_score") or 0.0) >= _OPP_MIN_COV
    z_od = (opp.get("missing_def_z") or 0.0) if opp_ok else 0.0
    gk = (opp.get("gk_absence_flag") or 0) if opp_ok else 0
    return {
        "team_only": 1.0,
        "missing_only": _clamp(math.exp(-_BETA_MISS_ATT * z_ma + _BETA_OPP_DEF * z_od + _BETA_GK * gk)),
        "lineup_delta": _clamp(math.exp(_BETA_ATT * z_att)),
        "full_player_module": _clamp(math.exp(
            _BETA_ATT * z_att - _BETA_MISS_ATT * z_ma + _BETA_OPP_DEF * z_od + _BETA_GK * gk)),
    }


def _multiplier(own, opp):
    return _variant_mults(own, opp)["full_player_module"]


def compute_player_module(home_team, away_team, home_players, away_players,
                          home_squad_rows, away_squad_rows,
                          home_lineup_confirmed: bool = False,
                          away_lineup_confirmed: bool = False,
                          home_bench_players: list | None = None,
                          away_bench_players: list | None = None) -> dict:
    h = _team_report(home_team, home_players or [], home_squad_rows or [], home_lineup_confirmed,
                     bench_players=home_bench_players)
    a = _team_report(away_team, away_players or [], away_squad_rows or [], away_lineup_confirmed,
                     bench_players=away_bench_players)
    h_var, a_var = _variant_mults(h, a), _variant_mults(a, h)
    h_mult, a_mult = h_var["full_player_module"], a_var["full_player_module"]
    h["player_lambda_multiplier"], a["player_lambda_multiplier"] = h_mult, a_mult
    h["shadow_variants"], a["shadow_variants"] = h_var, a_var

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
        # #2: top contributors hanya valid utk model bila ACTIVE; sisanya informational
        note = None if rep["injected_into_lambda"] else \
            "informational only, not injected into lambda"
        return {"status": rep["status"], "injected_into_lambda": rep["injected_into_lambda"],
                "coverage": rep["coverage_score"], "reliability": rep["reliability_score"],
                "source_confidence_avg": rep["source_confidence_avg"],
                "lineup_confirmed": rep["lineup_confirmed"],
                "expected_minutes_source": rep["expected_minutes_source"],
                "multiplier": mult, "shadow_variants": rep["shadow_variants"],
                "replacement_baseline": rep["replacement_baseline"],
                "n_bench": rep["n_bench"], "bench_strength": rep["bench_strength"],
                "contributors_note": note,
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
        # #3 shadow variants top-level (siap di-snapshot + dievaluasi harness)
        "shadow_variants": {"home": h_var, "away": a_var},
        "player_module_reasons": reasons,
        "home": h, "away": a,
        "debug": {"home": _dbg(h, h_mult), "away": _dbg(a, a_mult), "reasons": reasons},
        "lambda_applied": {"home": False, "away": False},
    }
