import math
import logging

logger = logging.getLogger(__name__)


# ─── Python-First Market Selection ─────────────────────────────────────────────

def _calibrate_confidence(prob_pct: float) -> float:
    """Map model probability % to calibrated confidence [0-1]."""
    if prob_pct >= 70: return 0.73
    if prob_pct >= 60: return 0.67
    if prob_pct >= 50: return 0.62
    return 0.55


def _python_select_markets(
    poisson_data: dict,
    market_odds: dict | None,
    forebet_data: dict | None,
    h2h: list[dict],
    turn1_verdict: str,
    home_team: str,
    away_team: str,
    turn1_1x2: str = "",
    turn1_ou: str = "",
    turn1_ah_side: str = "",
    home_off_mom: float | None = None,
    home_def_mom: float | None = None,
    away_off_mom: float | None = None,
    away_def_mom: float | None = None,
    home_xga_pm: float | None = None,
    away_xga_pm: float | None = None,
    home_streaks: dict | None = None,
    away_streaks: dict | None = None,
    cup_context: dict | None = None,
) -> dict:
    """
    Python-driven market selection. LLM Turn 1 provides direction picks;
    all line selection, edge, confidence → 100% Python.
    Output format compatible with _save_predictions() flat dict.
    """
    p1x2 = poisson_data.get("p1x2", {})
    ph   = float(p1x2.get("home", 33.3))
    pd_  = float(p1x2.get("draw", 33.3))
    pa   = float(p1x2.get("away", 33.3))
    p_btts_yes = float(poisson_data.get("p_btts", {}).get("yes", 50.0))
    ou_table = poisson_data.get("ou_table", {})
    at_table = poisson_data.get("at_table", {})
    ah_table = poisson_data.get("ah_table", {})
    eu_table = poisson_data.get("eu_table", {})
    lam_home = float(poisson_data.get("lambda_home", 1.3))
    lam_away = float(poisson_data.get("lambda_away", 1.3))
    lam_gap  = abs(lam_home - lam_away)
    lam_sum  = lam_home + lam_away
    stat_fav = "Home" if ph >= pa else "Away"

    # ── 1X2 ──
    pick_1x2 = turn1_1x2 if turn1_1x2 in ("Home", "Away", "Draw") else stat_fav
    model_pct_1x2 = ph if pick_1x2 == "Home" else (pa if pick_1x2 == "Away" else pd_)
    conf_1x2 = _calibrate_confidence(model_pct_1x2)
    if lam_gap > 1.5 and conf_1x2 > 0.70:
        conf_1x2 = 0.70
    if abs(ph - pa) < 5.0 and conf_1x2 > 0.62:
        conf_1x2 = 0.62
    # ── Forebet 1X2 direction override ──
    # Forebet is an independent Poisson-based algorithm with real match calibration.
    # When its top pick conflicts with our Poisson/LLM pick, it's a meaningful
    # correction signal — especially for lopsided λ cases (e.g. 73.7% Home vs Forebet Draw).
    _fb_override_1x2 = False
    if forebet_data:
        _fb_h = float(forebet_data.get("prob_home") or 0)
        _fb_d = float(forebet_data.get("prob_draw") or 0)
        _fb_a = float(forebet_data.get("prob_away") or 0)
        if _fb_h + _fb_d + _fb_a >= 90:
            _fb_top_pct, _fb_top = max(
                [(_fb_h, "Home"), (_fb_d, "Draw"), (_fb_a, "Away")],
                key=lambda t: t[0],
            )
            # Threshold berbeda tergantung arah override:
            # - Draw: 37% cukup (Draw adalah "safe pick" di match seimbang; 37% >> 33.3% random)
            # - Home/Away flip: tetap 40% (membalik arah lebih berisiko, butuh sinyal lebih kuat)
            _fb_threshold = 37.0 if _fb_top == "Draw" else 40.0
            if _fb_top != pick_1x2 and _fb_top_pct >= _fb_threshold:
                # Hanya override jika Forebet cukup yakin sesuai threshold-nya.
                logger.info(
                    f"[PySelect] Forebet 1X2 override: Poisson/LLM={pick_1x2}({model_pct_1x2:.1f}%) "
                    f"Forebet={_fb_top}({_fb_top_pct:.1f}%) → overriding to {_fb_top}"
                )
                pick_1x2 = _fb_top
                model_pct_1x2 = _fb_top_pct
                conf_1x2 = min(conf_1x2, 0.60)
                _fb_override_1x2 = True
                # Jika Forebet override mengubah pick ke arah yang berlawanan dari stat_fav,
                # update stat_fav agar AH line direction mengikuti Forebet (bukan Poisson).
                # Contoh: Poisson stat_fav=Home(43%), Forebet=Away(54%) → stat_fav harus Away.
                if pick_1x2 != "Draw" and pick_1x2 != stat_fav:
                    logger.info(f"[PySelect] stat_fav updated: {stat_fav} → {pick_1x2} (Forebet override)")
                    stat_fav = pick_1x2
    h2h_odds = (market_odds or {}).get("h2h", {})
    if h2h_odds:
        if pick_1x2 == "Home":
            implied_1x2 = float(h2h_odds.get("implied_home", 1 / 3)) * 100
        elif pick_1x2 == "Away":
            implied_1x2 = float(h2h_odds.get("implied_away", 1 / 3)) * 100
        else:
            implied_1x2 = float(h2h_odds.get("implied_draw",  1 / 3)) * 100

        # [4] Odds-implied prior — disabled, terlalu agresif membalik pick 1x2 di cup
        # Data: blending 20% odds memperparah regresi Panathinaikos (Home→Draw)
        # Odds pasar tidak selalu benar untuk tim kecil dengan likuiditas rendah
        # Simpan untuk referensi: mungkin worth diaktifkan hanya untuk big-market odds (>€1M volume)
        # if cup_context and not _fb_override_1x2:
        #     ... blend logic ...
    else:
        implied_1x2 = 100.0 / 3.0
    edge_1x2 = round(model_pct_1x2 - implied_1x2, 1)
    result_1x2 = {
        "prediction": pick_1x2, "confidence": conf_1x2,
        "reasoning": (
            f"Ensemble: Home={ph:.1f}% Draw={pd_:.1f}% Away={pa:.1f}%; "
            f"pick={pick_1x2} model={model_pct_1x2:.1f}% vs implied={implied_1x2:.1f}% → edge={edge_1x2:+.1f}%"
        ),
    }

    # ── BTTS (100% Python) ──
    home_nss = (home_streaks or {}).get("no_score_streak", 0)
    away_nss = (away_streaks or {}).get("no_score_streak", 0)
    has_drought = (home_nss >= 2) or (away_nss >= 2)
    h_xga = float(home_xga_pm or 0)
    a_xga = float(away_xga_pm or 0)

    # ── xGA-consistency correction ──
    # Ketika λ adjustment (lineup blend / opponent factor) menekan λ_away terlalu jauh
    # dari apa yang data xGA historis implikasikan, Poisson BTTS bisa undershoot signifikan.
    #
    # h_xga = home team xGA at home = proxy seberapa mudah away team mencetak gol di venue ini
    # a_xga = away team xGA away  = proxy seberapa mudah home team mencetak gol vs tim ini
    #
    # xGA-implied BTTS = P(away ≥ 1 | h_xga) × P(home ≥ 1 | a_xga)
    # Blend 40% xGA-implied hanya jika divergensi > 10% dan kedua xGA > threshold.
    # Tidak aktif saat has_drought (scoring drought override lebih reliable).
    _p_btts_yes = p_btts_yes  # effective value — bisa di-adjust oleh xGA blend
    _btts_xga_blend_note = ""
    if p_btts_yes >= 34.0 and h_xga >= 1.1 and a_xga >= 1.3 and not has_drought:
        _p_score_away_xga = (1.0 - math.exp(-h_xga)) * 100  # P(away ≥ 1) dari h_xga
        _p_score_home_xga = (1.0 - math.exp(-a_xga)) * 100  # P(home ≥ 1) dari a_xga
        _p_btts_xga = _p_score_away_xga * _p_score_home_xga / 100
        if _p_btts_xga > p_btts_yes + 10.0:
            # Divergensi signifikan: blend 40% xGA-implied untuk koreksi underprediction
            _p_btts_yes = round(0.60 * p_btts_yes + 0.40 * _p_btts_xga, 1)
            _btts_xga_blend_note = f" [xGA-blend: Poisson={p_btts_yes:.1f}% xGA-implied={_p_btts_xga:.1f}% → eff={_p_btts_yes:.1f}%]"
            logger.info(
                f"[PySelect] BTTS xGA-blend: Poisson={p_btts_yes:.1f}% "
                f"xGA-implied={_p_btts_xga:.1f}% → eff={_p_btts_yes:.1f}% "
                f"(h_xga={h_xga:.3f} a_xga={a_xga:.3f})"
            )

    # [Cup-BTTS] Penalty untuk cup matches — tim lebih defensive, BTTS lower than league average
    if cup_context:
        _is_leg1 = cup_context.get("first_leg") is None
        _comp_type = cup_context.get("competition_type", "")
        _agg = cup_context.get("aggregate")
        if _is_leg1:
            # Leg 1: kedua tim jaga clean sheet → BTTS probability diturunkan
            _cup_btts_factor = 0.80 if _comp_type == "uefa" else 0.88
            _p_btts_yes_before = _p_btts_yes
            _p_btts_yes = round(_p_btts_yes * _cup_btts_factor, 1)
            logger.info(
                f"[Cup-BTTS] Leg 1 penalty ×{_cup_btts_factor} ({_comp_type}): "
                f"{_p_btts_yes_before:.1f}% → {_p_btts_yes:.1f}%"
            )
        elif _agg:
            # Leg 2: sesuaikan berdasarkan aggregate leader
            leader = _agg.get("leader")
            if leader == "home":
                # Home leading — kemungkinan defend, BTTS lebih tinggi (away harus serang)
                _p_btts_yes = round(min(_p_btts_yes * 1.08, 85.0), 1)
                logger.info(f"[Cup-BTTS] Leg 2 home leads — BTTS boost ×1.08 → {_p_btts_yes:.1f}%")
            elif leader == "away":
                # Away leading — home harus serang, BTTS juga cenderung tinggi
                _p_btts_yes = round(min(_p_btts_yes * 1.08, 85.0), 1)
                logger.info(f"[Cup-BTTS] Leg 2 away leads — BTTS boost ×1.08 → {_p_btts_yes:.1f}%")
            # level: tidak ada adjustment

    # Cup leg 1: naikkan threshold minimum — tim lebih fokus jaga clean sheet
    _btts_yes_threshold = 42.0
    if cup_context and cup_context.get("first_leg") is None:
        _btts_yes_threshold = 60.0  # butuh conviction kuat untuk BTTS Yes di leg 1
        # Forebet override: jika Forebet strongly predicts BTTS Yes, revert threshold
        _fb_btts = float((forebet_data or {}).get("prob_btts_yes", 0))
        _fb_over25 = float((forebet_data or {}).get("prob_over25", 0))
        _forebet_btts_override = _fb_btts >= 60.0 or (_fb_btts >= 50.0 and _fb_over25 >= 75.0)
        if _forebet_btts_override:
            _btts_yes_threshold = 42.0
            logger.info(f"[Cup-BTTS] Forebet override: prob_btts_yes={_fb_btts:.0f}% / prob_over25={_fb_over25:.0f}% → threshold kept at 42%")
        else:
            logger.info(f"[Cup-BTTS] Leg 1 threshold raised: 42% → 60% (effective BTTS={_p_btts_yes:.1f}%)")

    if has_drought:
        pick_btts = "Yes" if (_p_btts_yes >= 65.0 and h_xga > 1.2 and a_xga > 1.2) else "No"
    elif _p_btts_yes >= 65.0:
        pick_btts = "Yes"
    elif _p_btts_yes >= _btts_yes_threshold and h_xga > 1.2 and a_xga > 1.2:
        pick_btts = "Yes"
    else:
        pick_btts = "No"
    model_pct_btts = _p_btts_yes if pick_btts == "Yes" else (100.0 - _p_btts_yes)
    # Borderline zone (42-55%): turunkan confidence mencerminkan ketidakpastian
    conf_btts = 0.55 if 42.0 <= _p_btts_yes <= 55.0 else _calibrate_confidence(model_pct_btts)
    implied_btts = 50.0
    edge_btts = round(model_pct_btts - implied_btts, 1)
    # Jika edge BTTS < 5% → tidak ada conviction, paksa confidence ke minimum
    if abs(edge_btts) < 5.0:
        conf_btts = 0.55
    result_btts = {
        "prediction": pick_btts, "confidence": conf_btts,
        "reasoning": (
            f"Ensemble BTTS={p_btts_yes:.1f}%{_btts_xga_blend_note}; home xGA={h_xga:.2f} away xGA={a_xga:.2f}; "
            f"pick={pick_btts} model={model_pct_btts:.1f}% vs implied={implied_btts:.1f}% → edge={edge_btts:+.1f}%"
        ),
    }

    # ── Over/Under — 100% Python, tidak bergantung LLM ──
    # Primer: λ_sum threshold.
    # Guard: xGA-implied total sebagai cross-check — mencegah Under bias ketika
    # lineup blend/adj menekan λ_away terlalu jauh dari apa yang xGA historis implikasikan.
    # [1] Cup: naikkan threshold O/U ke 2.8 — knockout match cenderung low-scoring
    _ou_threshold = 2.8 if cup_context else 2.5
    ou_dir = "Over" if lam_sum >= _ou_threshold else "Under"
    if cup_context and lam_sum < 2.8 and lam_sum >= 2.5:
        logger.info(f"[Cup-1] O/U threshold 2.8: λ_sum={lam_sum:.2f} < 2.8 → Under")

    # [2] Forebet avg_goals blend: external Poisson signal untuk O/U direction
    if forebet_data and cup_context:
        _fb_avg_goals = float(forebet_data.get("avg_goals") or 0)
        _fb_over25 = float(forebet_data.get("prob_over25") or 0)
        if _fb_avg_goals > 0:
            _blended_total = round(0.65 * lam_sum + 0.35 * _fb_avg_goals, 2)
            _fb_ou_dir = "Over" if _blended_total >= _ou_threshold else "Under"
            if _fb_ou_dir != ou_dir:
                logger.info(
                    f"[Cup-2] Forebet avg_goals blend: λ_sum={lam_sum:.2f} "
                    f"fb_avg={_fb_avg_goals:.2f} → blend={_blended_total:.2f} → {_fb_ou_dir}"
                )
                ou_dir = _fb_ou_dir
    # H2H override
    h2h_totals = [
        (m.get("home_score", 0) or 0) + (m.get("away_score", 0) or 0)
        for m in h2h
        if m.get("home_score") is not None and m.get("away_score") is not None
    ]
    h2h_avg, h2h_o25_rate = 0.0, 0.0
    if h2h_totals:
        h2h_avg = sum(h2h_totals) / len(h2h_totals)
        h2h_o25_rate = sum(1 for g in h2h_totals if g > 2.5) / len(h2h_totals) * 100
        # Minimum 3 H2H matches agar bisa override lambda direction
        if len(h2h_totals) >= 3 and h2h_avg >= 3.0 and h2h_o25_rate >= 60 and lam_sum >= 1.5:
            ou_dir = "Over"
        # [B] H2H low-scoring override → Under: H2H konsisten rendah lebih reliable dari λ
        elif len(h2h_totals) >= 3 and h2h_avg < 2.0 and h2h_o25_rate <= 33:
            prev_ou_dir = ou_dir
            ou_dir = "Under"
            logger.info(
                f"[B-H2H-Under] H2H avg={h2h_avg:.2f} gol/match, O2.5%={h2h_o25_rate:.0f}% "
                f"(≥3 match, avg<2.0, O2.5%≤33%) → force Under (was {prev_ou_dir})"
            )
    # xGA-implied total cross-check (setelah H2H override, sebelum line scan)
    # h_xga = Villarreal home xGA = expected goals by away team at this venue
    # a_xga = Elche away xGA   = expected goals by home team vs this opponent
    # Divergensi > 0.5 gol antara λ_sum dan xGA-total yang arahnya beda → blend 30% xGA
    _xga_total_implied = h_xga + a_xga  # reuse h_xga/a_xga dari BTTS block di atas
    if _xga_total_implied > 0.5 and abs(_xga_total_implied - lam_sum) > 0.5:
        _xga_ou_dir = "Over" if _xga_total_implied >= 2.5 else "Under"
        if ou_dir != _xga_ou_dir:
            # Arah bertentangan: blend 70% λ_sum + 30% xGA-total untuk keputusan final
            _blended_total = round(0.70 * lam_sum + 0.30 * _xga_total_implied, 2)
            ou_dir = "Over" if _blended_total >= 2.55 else "Under"
            logger.info(
                f"[PySelect] O/U xGA-cross-check: λ_sum={lam_sum:.2f} "
                f"xGA-total={_xga_total_implied:.2f} → blend={_blended_total:.2f} → {ou_dir}"
            )
    # [B] Cup leg 2 aggregate override: tim yang tertinggal harus cetak gol → lean Over
    if cup_context and cup_context.get("first_leg") is not None:
        _agg = cup_context.get("aggregate")
        if _agg:
            _leader = _agg.get("leader")
            _h_agg1 = _agg.get("home_agg_leg1") or 0
            _a_agg1 = _agg.get("away_agg_leg1") or 0
            _deficit = abs((_h_agg1 or 0) - (_a_agg1 or 0))
            if _leader in ("home", "away") and _deficit >= 1:
                ou_dir = "Over"
                logger.info(
                    f"[Cup-B-OU] Leg 2: {_leader} leads {_h_agg1}-{_a_agg1} agg, "
                    f"trailing team needs goals → O/U forced Over"
                )

    # Scan all lines to find best edge in chosen direction
    all_ou_lines: list[tuple[float, float, str]] = []
    for ls, pct in ou_table.items():
        try:
            all_ou_lines.append((float(ls), float(pct), ls))
        except (ValueError, TypeError):
            pass
    for ls, pct in at_table.items():
        try:
            all_ou_lines.append((float(ls), float(pct), ls))
        except (ValueError, TypeError):
            pass
    # Cap at 3.5 — lines ≥ 4.0 (e.g. Under 5.0) are trivially true and not real market bets
    all_ou_lines = [(lv, pct, ls) for lv, pct, ls in all_ou_lines if 1.5 <= lv <= 3.5]

    # Typical bookmaker implied probability per line (Over) — pakai saat odds tidak tersedia.
    # Ini mencegah Over 1.5 selalu menang hanya karena baseline 50% terlalu rendah.
    _TYPICAL_IMPLIED_OVER: dict[float, float] = {
        1.5: 83.0, 2.0: 68.0, 2.5: 53.0, 3.0: 37.0, 3.5: 24.0,
    }

    # λ-based minimum line floor: hindari rekomendasi trivial (Over 1.5 saat λ tinggi)
    if ou_dir == "Over":
        ou_min_line = 2.5 if lam_sum >= 3.0 else (2.0 if lam_sum >= 2.5 else 1.5)
    else:
        ou_min_line = 1.5  # Under: tetap mulai dari 1.5
    all_ou_lines = [(lv, pct, ls) for lv, pct, ls in all_ou_lines if lv >= ou_min_line]
    if not all_ou_lines:
        ou_min_line = 1.5  # fallback jika setelah filter kosong
        all_ou_lines = [(lv, pct, ls) for lv, pct, ls in
                        [(lv, pct, ls) for lv, pct, ls in
                         [(float(ls), float(p), ls) for ls, p in ou_table.items()
                          if 1.5 <= float(ls) <= 3.5]]
                        if lv >= 1.5]

    totals_odds = (market_odds or {}).get("totals", {})
    totals_line_float = None
    if totals_odds:
        try:
            totals_line_float = float(str(totals_odds.get("line", 2.5)))
        except (ValueError, TypeError):
            pass

    def _score_line(lv: float, pct: float) -> tuple[float, float]:
        """Return (model_pct, gap_vs_implied) untuk satu line."""
        mp = pct if ou_dir == "Over" else (100.0 - pct)
        if totals_odds and totals_line_float and abs(lv - totals_line_float) < 0.01:
            baseline = float(
                totals_odds.get("implied_over" if ou_dir == "Over" else "implied_under", 0.5)
            ) * 100
        else:
            baseline = _TYPICAL_IMPLIED_OVER.get(lv, 50.0) if ou_dir == "Over" else (
                100.0 - _TYPICAL_IMPLIED_OVER.get(lv, 50.0)
            )
        return mp, mp - baseline

    best_ou_line, best_ou_model_pct, best_ou_gap = "2.5", float(ou_table.get("2.5", 50.0)), -999.0

    # Pass 1: hanya kandidat dengan model confidence >= 57%
    for lv, pct, ls in all_ou_lines:
        mp, gap = _score_line(lv, pct)
        if mp >= 57.0 and gap > best_ou_gap:
            best_ou_gap = gap
            best_ou_line = ls
            best_ou_model_pct = mp

    # Pass 2 (fallback): tidak ada yang lolos 57% → ambil model_pct tertinggi dari semua line
    if best_ou_gap == -999.0:
        all_fallback = [(lv, pct, ls) for lv, pct, ls in
                        [(float(l), float(p), l) for l, p in ou_table.items() if 1.5 <= float(l) <= 3.5]]
        for lv, pct, ls in all_fallback:
            mp, gap = _score_line(lv, pct)
            if mp > best_ou_model_pct:
                best_ou_model_pct = mp
                best_ou_line = ls
                best_ou_gap = gap

    if totals_odds and totals_line_float and abs(float(best_ou_line) - totals_line_float) < 0.01:
        implied_ou = float(
            totals_odds.get("implied_over" if ou_dir == "Over" else "implied_under", 0.5)
        ) * 100
    else:
        implied_ou = _TYPICAL_IMPLIED_OVER.get(float(best_ou_line), 50.0) if ou_dir == "Over" else (
            100.0 - _TYPICAL_IMPLIED_OVER.get(float(best_ou_line), 50.0)
        )
    edge_ou = round(best_ou_model_pct - implied_ou, 1)
    conf_ou = _calibrate_confidence(best_ou_model_pct)
    # [6] Cross-market consistency check: BTTS=No + O/U Over ≥ 2.5 → contradiction
    # Jika model prediksi clean sheet salah satu tim (BTTS No) tapi juga Over 2.5+,
    # itu artinya butuh 3+ gol dengan 1 tim nol → unlikely. Turunkan confidence O/U.
    if cup_context and pick_btts == "No" and ou_dir == "Over" and float(best_ou_line) >= 2.5:
        _old_conf_ou = conf_ou
        conf_ou = min(conf_ou, 0.55)
        edge_ou = round(edge_ou * 0.7, 1)  # shrink edge juga
        logger.info(
            f"[Cup-6] Cross-market: BTTS=No + Over{best_ou_line} → contradiction, "
            f"conf_ou {_old_conf_ou:.2f}→{conf_ou:.2f} edge shrunk"
        )

    result_ou = {
        "prediction": ou_dir, "line": best_ou_line,
        "confidence": conf_ou,
        "reasoning": (
            f"λ_sum={lam_sum:.2f} H2H avg={h2h_avg:.1f} O2.5%={h2h_o25_rate:.0f}%; "
            f"{ou_dir} {best_ou_line} model={best_ou_model_pct:.1f}% vs implied={implied_ou:.1f}% → edge={edge_ou:+.1f}%"
        ),
    }

    # ── Asian Handicap ──
    # AH side follows 1X2 direction (plan: "AH side: mengikuti 1X2 direction").
    # If Turn 1 provides AH pick AND it conflicts with 1X2 direction (and 1X2 ≠ Draw),
    # override to 1X2 — LLM often confuses "AH side" with "underdog side".
    _ah_raw = turn1_ah_side if turn1_ah_side in ("Home", "Away") else (
        stat_fav if pick_1x2 == "Draw" else pick_1x2
    )
    if pick_1x2 == "Draw" and _fb_override_1x2:
        # Forebet forced a Draw prediction: use UNDERDOG side at +0.25.
        # Rationale: Draw signal = uncertainty → underdog +0.25 covers both Draw AND upset.
        # Using stat_fav's opponent avoids contradiction (AH favorite ≠ Draw 1X2).
        _ah_draw_side = "Away" if stat_fav == "Home" else "Home"
        logger.info(
            f"[PySelect] AH Draw-aligned: stat_fav={stat_fav} → AH={_ah_draw_side}+0.25 (underdog covers Draw)"
        )
        ah_side = _ah_draw_side
    elif pick_1x2 != "Draw" and _ah_raw != pick_1x2:
        logger.info(
            f"[PySelect] AH side override: LLM='{turn1_ah_side}' conflicts with "
            f"1X2={pick_1x2} → using {pick_1x2}"
        )
        ah_side = pick_1x2
    else:
        ah_side = _ah_raw
    is_ah_fav = (ah_side == stat_fav)
    # Build candidate lines: (line_key, model_pct) for ah_side
    ah_candidates: list[tuple[str, float]] = []
    if is_ah_fav:
        for lk in ("-0.25", "-0.75", "-1.25", "-1.75"):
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
        for lk in ("+0.25", "+0.75", "+1.25", "+1.75"):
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
    spreads_odds = (market_odds or {}).get("spreads", {})
    if spreads_odds:
        implied_ah = float(
            spreads_odds.get("implied_home" if ah_side == "Home" else "implied_away", 0.5)
        ) * 100
    else:
        implied_ah = 50.0
    # Pick: prefer shallowest line with edge ≥ 7%, else pick highest model_pct
    # Minimum pct gate: deeper lines (> ±0.25) require model_pct ≥ 45%
    _AH_MIN_PCT_DEEP = 45.0
    best_ah_line = "-0.25" if is_ah_fav else "+0.25"
    best_ah_pct  = 52.0
    pos_edge_ah = [(lk, pct) for lk, pct in ah_candidates if pct - implied_ah >= 7.0]
    if pos_edge_ah:
        best_ah_line, best_ah_pct = pos_edge_ah[0]  # shallowest first
    elif ah_candidates:
        best_ah_line, best_ah_pct = max(ah_candidates, key=lambda x: x[1])
    # Gate: reject deeper line if model_pct < 45% — fall back to ±0.25
    try:
        if abs(float(best_ah_line)) > 0.25 and best_ah_pct < _AH_MIN_PCT_DEEP:
            _shallow_key = "-0.25" if is_ah_fav else "+0.25"
            _shallow = [(lk, pct) for lk, pct in ah_candidates if lk == _shallow_key]
            if _shallow:
                best_ah_line, best_ah_pct = _shallow[0]
            else:
                best_ah_line, best_ah_pct = _shallow_key, 52.0
            logger.info(
                f"[PySelect] AH deeper line gated: pct={best_ah_pct:.1f}% < {_AH_MIN_PCT_DEEP}% → fallback {best_ah_line}"
            )
    except (ValueError, TypeError):
        pass
    # Apply caps
    fb_draw = float((forebet_data or {}).get("prob_draw") or 0)
    if fb_draw >= 38.0 and is_ah_fav:
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_pct = ah_table.get("-0.75" if ah_side == "Home" else "+0.75")
                if _cap_pct is not None:
                    best_ah_pct = float(_cap_pct) if ah_side == "Home" else round(100.0 - float(_cap_pct), 1)
                logger.info(f"[PySelect] AH capped at -0.75 (Forebet Draw={fb_draw:.0f}% ≥ 38%)")
        except (ValueError, TypeError):
            pass
    _away_surge = (away_off_mom or 0) > 15 and (away_def_mom or 0) > 15
    _home_surge = (home_off_mom or 0) > 15 and (home_def_mom or 0) > 15
    if _away_surge and ah_side == "Home":
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("-0.75")
                if _cap_p is not None: best_ah_pct = float(_cap_p)
                logger.info(f"[PySelect] AH Home capped at -0.75 (Away momentum surge)")
        except (ValueError, TypeError):
            pass
    if _home_surge and ah_side == "Away":
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("+0.75")
                if _cap_p is not None: best_ah_pct = round(100.0 - float(_cap_p), 1)
                logger.info(f"[PySelect] AH Away capped at -0.75 (Home momentum surge)")
        except (ValueError, TypeError):
            pass
    edge_ah = round(best_ah_pct - implied_ah, 1)
    conf_ah = _calibrate_confidence(best_ah_pct)
    if edge_ah < 0:
        conf_ah = min(conf_ah, 0.52)
    if _fb_override_1x2:
        conf_ah = min(conf_ah, 0.62)
    result_ah = {
        "side": ah_side, "line": best_ah_line, "confidence": conf_ah,
        "reasoning": (
            f"stat_fav={stat_fav}; side={ah_side} line={best_ah_line} "
            f"model={best_ah_pct:.1f}% vs implied={implied_ah:.1f}% → edge={edge_ah:+.1f}%"
        ),
    }

    # ── EU Handicap ──
    eu_side = ah_side
    if spreads_odds:
        implied_eu = float(
            spreads_odds.get("implied_home" if eu_side == "Home" else "implied_away", 0.5)
        ) * 100
    elif h2h_odds:
        implied_eu = float(
            h2h_odds.get("implied_home" if eu_side == "Home" else "implied_away", 0.5)
        ) * 100
    else:
        implied_eu = 50.0

    def _eu_pct_fn(side: str, n: int) -> float | None:
        """P(side covers EU handicap for n goals given.
        n=0: side wins outright; n=1: wins by 2+; n=2: wins by 3+.
        """
        if side == "Home":
            key = f"{-n:+.1f}" if n != 0 else "+0.0"
            val = eu_table.get(key)
            return float(val) if val is not None else None
        else:
            if n == 0:
                # Away covers EU 0 = Away wins outright (strict inequality A > H).
                # Use pa directly — avoids including Draw probability contamination
                # (100 - eu_table["+0.0"] gives P(Away wins OR draws), which is wrong).
                return round(pa, 1)
            mirror_key = f"+{n:.1f}"
            val = eu_table.get(mirror_key)
            # 100 - P(H + n > A) = P(A wins by n+1 goals) = P(Away covers -n EU)
            return round(100.0 - float(val), 1) if val is not None else None

    # Probability floor gates for deeper EU lines:
    # n=1 (-1 line, win by 2+) only if P ≥ 35%
    # n=2 (-2 line, win by 3+) only if P ≥ 20%
    _EU_MIN_PCT = {0: 0.0, 1: 35.0, 2: 20.0}
    best_eu_n = 0
    _init_pct = _eu_pct_fn(eu_side, 0)
    best_eu_pct_val = _init_pct if _init_pct is not None else 50.0
    best_eu_edge_val = best_eu_pct_val - implied_eu
    for n in [0, 1, 2]:
        pct_n = _eu_pct_fn(eu_side, n)
        if pct_n is None:
            continue
        if pct_n < _EU_MIN_PCT[n]:
            logger.info(
                f"[PySelect] EU n={n} rejected: pct={pct_n:.1f}% < floor={_EU_MIN_PCT[n]:.0f}%"
            )
            continue
        edge_n = pct_n - implied_eu
        if edge_n > best_eu_edge_val:
            best_eu_edge_val = edge_n
            best_eu_n = n
            best_eu_pct_val = pct_n
    best_eu_line_fmt = "0" if best_eu_n == 0 else f"-{best_eu_n}"
    edge_eu = round(best_eu_edge_val, 1)
    conf_eu = _calibrate_confidence(best_eu_pct_val)
    if edge_eu < 0:
        conf_eu = min(conf_eu, 0.52)
    if _fb_override_1x2:
        conf_eu = min(conf_eu, 0.62)
    result_eu = {
        "side": eu_side, "line": best_eu_line_fmt, "confidence": conf_eu,
        "reasoning": (
            f"EU line {best_eu_line_fmt} model={best_eu_pct_val:.1f}% "
            f"vs implied={implied_eu:.1f}% → edge={edge_eu:+.1f}%"
        ),
    }

    # ── Best Bet ──
    market_edges = {
        "1x2":            edge_1x2,
        "over_under":     edge_ou,
        "asian_handicap": edge_ah,
        "eu_handicap":    edge_eu,
        "btts":           edge_btts,
    }
    market_confs = {
        "1x2":            conf_1x2,
        "over_under":     conf_ou,
        "asian_handicap": conf_ah,
        "eu_handicap":    conf_eu,
        "btts":           conf_btts,
    }
    market_selections = {
        "1x2":            pick_1x2,
        "over_under":     f"{ou_dir} {best_ou_line}",
        "asian_handicap": f"{ah_side} {best_ah_line}",
        "eu_handicap":    f"{eu_side} {best_eu_line_fmt}",
        "btts":           pick_btts,
    }
    pos_edges = [(mk, e) for mk, e in market_edges.items() if e > 0]
    if cup_context:
        # [A] Exclude 1x2 from best_bet untuk cup — akurasi 1x2 cup historis rendah (~25%)
        pos_edges_cup = [(mk, e) for mk, e in pos_edges if mk != "1x2"]
        if pos_edges_cup:
            pos_edges = pos_edges_cup
            logger.info("[Cup-A] 1x2 excluded from best_bet candidates (cup/knockout)")
        # [C] Confidence floor 0.60 untuk cup — hindari best_bet dengan conviction rendah
        high_conf_edges = [(mk, e) for mk, e in pos_edges if market_confs[mk] >= 0.60]
        if high_conf_edges:
            pos_edges = high_conf_edges
            logger.info(f"[Cup-C] best_bet filtered to conf ≥ 0.60: {[mk for mk, _ in high_conf_edges]}")
        else:
            logger.info("[Cup-C] No market meets conf ≥ 0.60 — keeping all positive-edge markets")
    if pos_edges:
        best_mkt = max(pos_edges, key=lambda x: x[1])[0]
    else:
        _confs_for_best = {mk: c for mk, c in market_confs.items() if mk != "1x2"} if cup_context else market_confs
        best_mkt = max(_confs_for_best, key=_confs_for_best.get)
    best_bet = {
        "market":     best_mkt,
        "selection":  market_selections[best_mkt],
        "confidence": market_confs[best_mkt],
        "reasoning":  (
            f"Best edge: {market_selections[best_mkt]} → {market_edges[best_mkt]:+.1f}% "
            f"(conf={market_confs[best_mkt]:.2f})"
        ),
    }

    summary = {
        "overall_narrative": (
            f"{home_team} vs {away_team}: model picks {pick_1x2} "
            f"({ph:.0f}%/{pd_:.0f}%/{pa:.0f}%). {ou_dir} {best_ou_line} expected (λ={lam_sum:.2f})."
        ),
        "key_insight": (
            f"Best edge: {best_mkt} {market_selections[best_mkt]} ({market_edges[best_mkt]:+.1f}%)"
        ),
    }

    logger.info(
        f"[PySelect] 1X2={pick_1x2}({model_pct_1x2:.1f}%) "
        f"OU={ou_dir}{best_ou_line}({best_ou_model_pct:.1f}%) "
        f"AH={ah_side}{best_ah_line}({best_ah_pct:.1f}%) "
        f"EU={eu_side}{best_eu_line_fmt}({best_eu_pct_val:.1f}%) "
        f"BTTS={pick_btts}({model_pct_btts:.1f}%) | best={best_mkt} edge={market_edges[best_mkt]:+.1f}%"
    )
    # Cap confidence ke 0.55 jika edge vs implied > 25%
    # Edge besar tanpa dukungan data kuat = model tidak yakin, market lebih tahu
    _EDGE_OVERCONF_THRESHOLD = 25.0
    for _mkt, _res, _edge in [
        ("over_under",     result_ou,   edge_ou),
        ("btts",           result_btts, edge_btts),
        ("asian_handicap", result_ah,   edge_ah),
        ("eu_handicap",    result_eu,   edge_eu),
    ]:
        if abs(_edge) > _EDGE_OVERCONF_THRESHOLD and _res.get("confidence", 0) > 0.55:
            logger.warning(
                f"[EdgeCap] {_mkt} edge={_edge:+.1f}% > {_EDGE_OVERCONF_THRESHOLD}% "
                f"→ confidence capped {_res['confidence']} → 0.55"
            )
            _res["confidence"] = 0.55

    # [E] Cup: confidence cap per market berdasarkan historical accuracy
    # 1x2=38%, AH=67%, O/U=62%, BTTS=62%, EU=50% → cap sesuai ceiling masing-masing
    if cup_context:
        _cup_conf_caps = {
            "1x2":            0.55,   # 38% accuracy → tidak layak di atas 0.55
            "eu_handicap":    0.60,   # 50% accuracy → max 0.60
            "over_under":     0.65,   # 62% accuracy → max 0.65
            "btts":           0.65,   # 62% accuracy → max 0.65
            # asian_handicap: 67% → tidak di-cap (biarkan natural)
        }
        for _mkt, _cap in _cup_conf_caps.items():
            _res_map = {
                "1x2": result_1x2, "eu_handicap": result_eu,
                "over_under": result_ou, "btts": result_btts,
            }
            _res = _res_map[_mkt]
            if _res.get("confidence", 0) > _cap:
                logger.info(f"[Cup-E] {_mkt} conf {_res['confidence']:.2f}→{_cap:.2f} (cup accuracy cap)")
                _res["confidence"] = _cap

    return {
        "1x2":            result_1x2,
        "btts":           result_btts,
        "over_under":     result_ou,
        "asian_handicap": result_ah,
        "eu_handicap":    result_eu,
        "best_bet":       best_bet,
        "summary":        summary,
    }
