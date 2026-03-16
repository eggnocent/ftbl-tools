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
    match_league: str | None = None,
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
        "Champions League":  {"Home": 47.0, "Draw": 25.0, "Away": 28.0},
        "Europa League":     {"Home": 45.0, "Draw": 26.0, "Away": 29.0},
        "Conference League": {"Home": 45.0, "Draw": 26.0, "Away": 29.0},
    }
    _DEFAULT_1X2_BL = {"Home": 46.0, "Draw": 26.0, "Away": 28.0}
    _bl_1x2 = (
        _LEAGUE_1X2_BASELINE.get(match_league or "", _DEFAULT_1X2_BL)
        if match_league else _DEFAULT_1X2_BL
    )

    # Ambil arah dari LLM Turn 1; fallback ke stat_fav jika LLM tidak valid.
    # Ambiguity gate: jika selisih ph vs pa < 8pp, match terlalu ketat untuk
    # dipercayakan ke LLM — LLM sering flip-flop di range ini → pakai stat_fav.
    _llm_valid = turn1_1x2 in ("Home", "Away", "Draw")
    _match_ambiguous = abs(ph - pa) < 8.0
    if _match_ambiguous and _llm_valid and turn1_1x2 != "Draw":
        logger.info(
            f"[PySelect] Ambiguity gate: |ph-pa|={abs(ph-pa):.1f}pp<8pp → "
            f"LLM={turn1_1x2} diabaikan, pakai stat_fav={stat_fav}"
        )
    pick_1x2 = (
        stat_fav if _match_ambiguous and turn1_1x2 != "Draw"
        else (turn1_1x2 if _llm_valid else stat_fav)
    )

    # [1] Draw gate KETAT (35%) — hanya pick Draw jika probability cukup tinggi DAN tertinggi.
    # Data historis: Draw accuracy < 30% di bawah 35% → sangat selektif.
    # Threshold dinaikkan 28% → 35%.
    _draw_is_highest = pd_ >= ph and pd_ >= pa
    if pick_1x2 == "Draw" and (pd_ < 35.0 or not _draw_is_highest):
        pick_1x2 = stat_fav
        logger.info(
            f"[PySelect] Draw gate: LLM=Draw tapi pd={pd_:.1f}%<35% atau bukan tertinggi "
            f"(ph={ph:.1f}% pa={pa:.1f}%) → override ke {pick_1x2}"
        )

    # [2] Forebet override — Forebet pakai Poisson algoritmik independent.
    # Override hanya jika Forebet confident (≥37% Draw / ≥40% Home/Away).
    if forebet_data:
        _fb_pred = str(forebet_data.get("prediction_1x2") or "").strip()
        _fb_phome = float(forebet_data.get("prob_home") or 0)
        _fb_pdraw = float(forebet_data.get("prob_draw") or 0)
        _fb_paway = float(forebet_data.get("prob_away") or 0)
        _fb_prob_map = {"Home": _fb_phome, "Draw": _fb_pdraw, "Away": _fb_paway}
        if _fb_pred in ("Home", "Draw", "Away"):
            _fb_threshold = 37.0 if _fb_pred == "Draw" else 40.0
            _fb_prob = _fb_prob_map.get(_fb_pred, 0.0)
            if _fb_prob >= _fb_threshold and _fb_pred != pick_1x2:
                # Draw gate tetap berlaku walau Forebet override ke Draw
                _fb_ok = True
                if _fb_pred == "Draw" and (pd_ < 35.0 or not _draw_is_highest):
                    _fb_ok = False
                    logger.info(
                        f"[PySelect] Forebet override ke Draw diblokir Draw gate "
                        f"(pd={pd_:.1f}%, highest={_draw_is_highest})"
                    )
                if _fb_ok:
                    logger.info(
                        f"[PySelect] Forebet override: {pick_1x2}→{_fb_pred} "
                        f"(fb_prob={_fb_prob:.0f}% ≥ {_fb_threshold:.0f}%)"
                    )
                    pick_1x2 = _fb_pred

    # [3] Home skeptic gate — hindari Home pick yang lemah ketika lambda gap minimal.
    # Match sangat ketat (lam_gap < 0.3) dengan ph rendah = lebih mungkin Draw/Away.
    if pick_1x2 == "Home" and lam_gap < 0.3 and ph < 45.0 and pa >= ph - 5.0:
        _skeptic_new = "Draw" if (pd_ >= 27.0 and _draw_is_highest) else "Away"
        logger.info(
            f"[PySelect] Home skeptic: lam_gap={lam_gap:.2f}<0.3, ph={ph:.1f}%<45%, "
            f"pa={pa:.1f}% dekat → {_skeptic_new}"
        )
        pick_1x2 = _skeptic_new

    # Update stat_fav agar AH/EU downstream konsisten
    if pick_1x2 != "Draw":
        stat_fav = pick_1x2

    model_pct_1x2 = ph if pick_1x2 == "Home" else (pa if pick_1x2 == "Away" else pd_)

    # [5] Bookmaker odds untuk edge calculation + edge-flip jika negative edge besar
    h2h_odds = (market_odds or {}).get("h2h", {})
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
            if _flip_blocked:
                logger.info(
                    f"[PySelect] odds-flip BLOCKED: flip→Home tapi Away lebih kuat "
                    f"(λ_away={lam_away:.2f} vs λ_home={lam_home:.2f}, pa={pa:.1f}%)"
                )
            elif _best_ha_edge > 0 and _best_ha != pick_1x2 and _best_ha_pct >= 28.0:
                logger.info(
                    f"[PySelect] 1X2 odds-flip: {pick_1x2}(odds_edge={_current_odds_edge:+.1f}%) "
                    f"→ {_best_ha}(odds_edge={_best_ha_edge:+.1f}%)"
                )
                pick_1x2 = _best_ha
                model_pct_1x2 = _best_ha_pct
                implied_1x2 = implied_home if _best_ha == "Home" else implied_away
                stat_fav = pick_1x2
    else:
        implied_1x2 = _bl_1x2.get(pick_1x2, 46.0)

    edge_1x2 = round(model_pct_1x2 - implied_1x2, 1)

    # [4] Confidence calibration dengan caps:
    conf_1x2 = _calibrate_confidence(model_pct_1x2)
    # Cap jika lambda gap kecil → pertandingan ketat, model tidak yakin
    if lam_gap < 0.3:
        conf_1x2 = min(conf_1x2, 0.60)
    # Cap jika selisih ph-pa kecil → 1x2 sangat uncertain
    if abs(ph - pa) < 5.0:
        conf_1x2 = min(conf_1x2, 0.57)
    # Cap jika edge vs implied < 3pp → tidak ada conviction
    if abs(edge_1x2) < 3.0:
        conf_1x2 = min(conf_1x2, 0.55)

    result_1x2 = {
        "prediction": pick_1x2, "confidence": conf_1x2,
        "reasoning": (
            f"LLM={turn1_1x2 or 'n/a'} → final={pick_1x2}; "
            f"Poisson: Home={ph:.1f}% Draw={pd_:.1f}% Away={pa:.1f}%; "
            f"λ_gap={lam_gap:.2f}; "
            f"model={model_pct_1x2:.1f}% vs implied={implied_1x2:.1f}% → edge={edge_1x2:+.1f}%"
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
            _btts_xga_blend_note = f" [xGA-blend↑: Poisson={p_btts_yes:.1f}% xGA-implied={_p_btts_xga:.1f}% → eff={_p_btts_yes:.1f}%]"
            logger.info(
                f"[PySelect] BTTS xGA-blend↑: Poisson={p_btts_yes:.1f}% "
                f"xGA-implied={_p_btts_xga:.1f}% → eff={_p_btts_yes:.1f}% "
                f"(h_xga={h_xga:.3f} a_xga={a_xga:.3f})"
            )
        elif _p_btts_xga < p_btts_yes - 10.0:
            # Overprediction: xGA implies lebih rendah dari Poisson → blend ke bawah
            _p_btts_yes = round(0.60 * p_btts_yes + 0.40 * _p_btts_xga, 1)
            _btts_xga_blend_note = f" [xGA-blend↓: Poisson={p_btts_yes:.1f}% xGA-implied={_p_btts_xga:.1f}% → eff={_p_btts_yes:.1f}%]"
            logger.info(
                f"[PySelect] BTTS xGA-blend↓: Poisson={p_btts_yes:.1f}% "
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

    # Per-league BTTS Yes historical rate — dari data pasar bookmaker
    # Dipakai sebagai implied baseline untuk gap calculation (ganti flat 50%)
    _LEAGUE_BTTS_BASELINE: dict[str, float] = {
        "Premier League":    54.0,
        "Bundesliga":        53.0,
        "La Liga":           50.0,
        "Serie A":           48.0,
        "Ligue 1":           51.0,
        "Championship":      50.0,
        "League One":        49.0,
        "League Two":        48.0,
        "Champions League":  50.0,
        "Europa League":     49.0,
        "Conference League": 49.0,
    }
    _btts_league_baseline = (
        _LEAGUE_BTTS_BASELINE.get(match_league or "", 50.0)
        if match_league else 50.0
    )

    # Threshold dinaikkan 42% → 50%:
    # Data: BTTS Yes di range 42-50% akurasi hanya ~46% (di bawah baseline).
    # Hanya pick BTTS Yes jika model confidence >= 50%.
    _btts_yes_threshold = 50.0
    if cup_context and cup_context.get("first_leg") is None:
        _btts_yes_threshold = 60.0  # butuh conviction kuat untuk BTTS Yes di leg 1
        # Forebet override: jika Forebet strongly predicts BTTS Yes, revert threshold
        _fb_btts = float((forebet_data or {}).get("prob_btts_yes", 0))
        _fb_over25 = float((forebet_data or {}).get("prob_over25", 0))
        _forebet_btts_override = _fb_btts >= 60.0 or (_fb_btts >= 50.0 and _fb_over25 >= 75.0)
        if _forebet_btts_override:
            _btts_yes_threshold = 50.0
            logger.info(f"[Cup-BTTS] Forebet override: prob_btts_yes={_fb_btts:.0f}% / prob_over25={_fb_over25:.0f}% → threshold kept at 50%")
        else:
            logger.info(f"[Cup-BTTS] Leg 1 threshold raised: 50% → 60% (effective BTTS={_p_btts_yes:.1f}%)")

    # _has_xga: True jika league punya xG data (PL, Bundesliga, dll).
    # Championship/lower leagues: h_xga/a_xga ≈ 0 → jangan pakai xGA sebagai gate.
    _has_xga = h_xga >= 0.5 and a_xga >= 0.5

    if has_drought:
        # Scoring drought: butuh xGA sangat tinggi (kedua tim) untuk override ke Yes
        pick_btts = "Yes" if (_p_btts_yes >= 60.0 and _has_xga and h_xga > 1.2 and a_xga > 1.2) else "No"
    elif _p_btts_yes >= 65.0:
        pick_btts = "Yes"
    elif _p_btts_yes >= _btts_yes_threshold:  # >= 50%
        # Threshold dinaikkan: 42% → 50%. Range 42-50% terbukti coin-flip (46%).
        # Exception: kedua xGA sangat rendah (< 0.5) = tim ultra-defensive → tetap No.
        _both_ultra_defensive = _has_xga and h_xga < 0.5 and a_xga < 0.5
        pick_btts = "No" if _both_ultra_defensive else "Yes"
    else:
        pick_btts = "No"
    # BTTS No skeptic gate: jika P(Yes) > league baseline tapi kita pick No → conf capped
    if pick_btts == "No" and _p_btts_yes > _btts_league_baseline:
        logger.info(
            f"[PySelect] BTTS No skeptic: p_yes={_p_btts_yes:.1f}% > baseline={_btts_league_baseline:.0f}% tapi pick No → conf capped"
        )
    model_pct_btts = _p_btts_yes if pick_btts == "Yes" else (100.0 - _p_btts_yes)
    # Borderline zone (50-57%): turunkan confidence mencerminkan ketidakpastian
    conf_btts = 0.55 if 50.0 <= _p_btts_yes <= 57.0 else _calibrate_confidence(model_pct_btts)
    # Per-league implied baseline (menggantikan flat 50%)
    implied_btts = _btts_league_baseline
    edge_btts = round(model_pct_btts - implied_btts, 1)
    # Jika edge BTTS < 5% vs league baseline → tidak ada conviction, paksa confidence ke minimum
    if abs(edge_btts) < 5.0:
        conf_btts = 0.55
    # No skeptic gate: p_yes > baseline tapi pick No → confidence max 0.57
    if pick_btts == "No" and _p_btts_yes > _btts_league_baseline:
        conf_btts = min(conf_btts, 0.57)
    result_btts = {
        "prediction": pick_btts, "confidence": conf_btts,
        "reasoning": (
            f"Ensemble BTTS={p_btts_yes:.1f}%{_btts_xga_blend_note}; home xGA={h_xga:.2f} away xGA={a_xga:.2f}; "
            f"pick={pick_btts} model={model_pct_btts:.1f}% vs implied={implied_btts:.1f}%(league) → edge={edge_btts:+.1f}%"
        ),
    }

    # ── Over/Under — 100% Python, tidak bergantung LLM ──
    # Primer: λ_sum threshold.
    # Guard: xGA-implied total sebagai cross-check — mencegah Under bias ketika
    # lineup blend/adj menekan λ_away terlalu jauh dari apa yang xGA historis implikasikan.
    # [1] Cup: naikkan threshold O/U ke 2.8 — knockout match cenderung low-scoring
    # Non-cup threshold dinaikkan 2.5→2.65: lam_sum=2.5 → P(Over2.5)≈45.6% (model prob < 50%)
    _ou_threshold = 2.8 if cup_context else 2.65
    ou_dir = "Over" if lam_sum >= _ou_threshold else "Under"
    if cup_context and lam_sum < 2.8 and lam_sum >= 2.5:
        logger.info(f"[Cup-1] O/U threshold 2.8: λ_sum={lam_sum:.2f} < 2.8 → Under")
    elif not cup_context and lam_sum < 2.65 and lam_sum >= 2.5:
        logger.info(f"[OU-1] Threshold 2.65: λ_sum={lam_sum:.2f} in grey zone → Under")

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

    # λ-based minimum line floor: hindari rekomendasi trivial
    # Over: min 2.5 (hindari Over 1.5 yang trivial untuk lam_sum tinggi)
    # Under: min 2.5 (Under 1.5 hanya valid jika lam_sum ≤ ~1.0 — sangat jarang)
    # Min line floor 2.5 — tidak pernah turun ke 1.5 (trivial/phantom edge)
    all_ou_lines = [(lv, pct, ls) for lv, pct, ls in all_ou_lines if lv >= 2.5]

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

    # Pass 1: hanya kandidat dengan model confidence >= 60%
    for lv, pct, ls in all_ou_lines:
        mp, gap = _score_line(lv, pct)
        if mp >= 60.0 and gap > best_ou_gap:
            best_ou_gap = gap
            best_ou_line = ls
            best_ou_model_pct = mp

    # Pass 2 (fallback): tidak ada yang lolos 60% → ambil model_pct tertinggi dengan gate 55%
    # Min line tetap 2.5 — jangan fallback ke 1.5
    if best_ou_gap == -999.0:
        all_fallback = [(float(l), float(p), l) for l, p in ou_table.items()
                        if l in _OU_VALID_LINES and float(l) >= 2.5]
        for lv, pct, ls in all_fallback:
            mp, gap = _score_line(lv, pct)
            if mp >= 55.0 and mp > best_ou_model_pct:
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

    # ── Cross-market validation: BTTS Yes + Under 2.5 ──
    # BTTS Yes + Under 2.5 hanya valid untuk skor persis 1-1.
    # Jika P(1-1) rendah → kombinasi ini "phantom edge" yang menghasilkan 25% accuracy.
    # Fix: jika P(1-1) < 8%, flip pick dengan edge lebih lemah.
    if pick_btts == "Yes" and ou_dir == "Under" and best_ou_line == "2.5":
        _top_scores = poisson_data.get("top_scores") or []
        _p_1_1 = next(
            (float(s.get("prob", 0)) for s in _top_scores if s.get("score") == "1-1"), 0.0
        )
        logger.info(f"[Cross-market] BTTS Yes + Under 2.5 detected, P(1-1)={_p_1_1:.1f}%")
        if _p_1_1 < 8.0:
            # Flip weaker-edge pick to resolve conflict
            if abs(edge_btts) <= abs(edge_ou):
                # BTTS edge lebih lemah → flip BTTS Yes → No
                pick_btts = "No"
                model_pct_btts = round(100.0 - _p_btts_yes, 1)
                edge_btts = round(model_pct_btts - _btts_league_baseline, 1)
                conf_btts = 0.55
                result_btts.update({
                    "prediction": "No",
                    "confidence": conf_btts,
                    "reasoning": result_btts["reasoning"] + f" [cross→No: BTTS Yes+Under2.5, P(1-1)={_p_1_1:.1f}%<8%]",
                })
                logger.info(
                    f"[Cross-market] BTTS Yes→No (edge_btts={edge_btts:+.1f}% ≤ edge_ou={edge_ou:+.1f}%,"
                    f" P(1-1)={_p_1_1:.1f}%)"
                )
            else:
                # O/U edge lebih lemah → flip Under 2.5 → Over 2.5
                ou_dir = "Over"
                edge_ou = round(best_ou_model_pct - _TYPICAL_IMPLIED_OVER.get(float(best_ou_line), 55.0), 1)
                conf_ou = 0.55
                result_ou.update({
                    "prediction": "Over",
                    "confidence": conf_ou,
                    "reasoning": result_ou["reasoning"] + f" [cross→Over: BTTS Yes+Under2.5, P(1-1)={_p_1_1:.1f}%<8%]",
                })
                logger.info(
                    f"[Cross-market] O/U Under→Over (edge_ou={edge_ou:+.1f}% < edge_btts={edge_btts:+.1f}%,"
                    f" P(1-1)={_p_1_1:.1f}%)"
                )
        else:
            # P(1-1) ≥ 8%: valid tapi narrow — cap confidence kedua market
            conf_btts = min(conf_btts, 0.57)
            conf_ou = min(conf_ou, 0.57)
            result_btts["confidence"] = conf_btts
            result_ou["confidence"] = conf_ou
            logger.info(
                f"[Cross-market] BTTS Yes+Under2.5: P(1-1)={_p_1_1:.1f}%≥8% → confs capped 0.57"
            )

    # ── Asian Handicap ──
    # AH side follows 1X2 direction (plan: "AH side: mengikuti 1X2 direction").
    # If Turn 1 provides AH pick AND it conflicts with 1X2 direction (and 1X2 ≠ Draw),
    # override to 1X2 — LLM often confuses "AH side" with "underdog side".
    _ah_raw = turn1_ah_side if turn1_ah_side in ("Home", "Away") else (
        stat_fav if pick_1x2 == "Draw" else pick_1x2
    )
    if pick_1x2 != "Draw" and _ah_raw != pick_1x2:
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
    result_ah = {
        "side": ah_side, "line": best_ah_line, "confidence": conf_ah,
        "reasoning": (
            f"stat_fav={stat_fav}; side={ah_side} line={best_ah_line} "
            f"model={best_ah_pct:.1f}% vs implied={implied_ah:.1f}% → edge={edge_ah:+.1f}%"
        ),
    }

    # ── EU Handicap ──
    eu_side = ah_side
    # Baseline implied untuk EU 0 / EU -n (dari AH/1X2 market odds atau 50%)
    if spreads_odds:
        implied_eu_base = float(
            spreads_odds.get("implied_home" if eu_side == "Home" else "implied_away", 0.5)
        ) * 100
    elif h2h_odds:
        implied_eu_base = float(
            h2h_odds.get("implied_home" if eu_side == "Home" else "implied_away", 0.5)
        ) * 100
    else:
        implied_eu_base = 50.0

    # Typical implied untuk EU +1 (= DNB / Draw No Bet equivalent).
    # Bookmaker margin EU +1: ~3-4%. Home DNB biasa ~1.55-1.75 odds → implied 57-65%.
    _EU_PLUS1_IMPLIED = {"Home": 63.0, "Away": 58.0}

    def _eu_pct_fn(side: str, n: int) -> float | None:
        """P(side covers EU line at level n.
        n=-1: EU +1 (win OR draw, DNB)  → eu_table["+1.0"] / 100-eu_table["+0.0"]
        n= 0: EU  0 (win outright)      → eu_table["+0.0"] / pa
        n= 1: EU -1 (win by 2+)         → eu_table["-1.0"] / 1-eu_table["+2.0"]
        n= 2: EU -2 (win by 3+)         → eu_table["-2.0"] / 1-eu_table["+3.0"]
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
            # Away n≥1: P(away wins by n+1 goals) = 1 - eu_table[f"+{n+1:.1f}"]
            # Bug fix: was "+{n:.1f}" (off by one — returned pa instead of P(win by 2+))
            mirror_key = f"+{n + 1:.1f}"
            val = eu_table.get(mirror_key)
            return round(100.0 - float(val), 1) if val is not None else None

    # Selection: prefer EU +1 (DNB) as default — eliminates draw exposure.
    # EU 0 only when draw probability very low AND side has strong win probability.
    # EU -1 kept for genuinely dominant favorites (gate 65%).
    # Each line uses its own implied baseline for edge comparison.
    _EU_MIN_PCT = {-1: 58.0, 0: 0.0, 1: 65.0, 2: 45.0}
    best_eu_n    = -1
    best_eu_pct_val   = 50.0
    best_eu_edge_val  = -999.0

    for n in [-1, 0, 1, 2]:
        pct_n = _eu_pct_fn(eu_side, n)
        if pct_n is None:
            continue
        min_pct = _EU_MIN_PCT.get(n, 0.0)
        if pct_n < min_pct:
            logger.info(
                f"[PySelect] EU n={n} rejected: pct={pct_n:.1f}% < floor={min_pct:.0f}%"
            )
            continue
        # EU 0 extra gate: draw-prone match → draw = full loss, avoid EU 0
        if n == 0:
            _pside = ph if eu_side == "Home" else pa
            if pd_ > 20.0 or _pside < 55.0:
                logger.info(
                    f"[PySelect] EU 0 blocked: pd={pd_:.1f}% > 20% or P(side)={_pside:.1f}% < 55%"
                    f" → prefer EU +1"
                )
                continue
        implied_n = _EU_PLUS1_IMPLIED.get(eu_side, 60.0) if n == -1 else implied_eu_base
        edge_n = pct_n - implied_n
        if edge_n > best_eu_edge_val:
            best_eu_edge_val = edge_n
            best_eu_n = n
            best_eu_pct_val = pct_n

    # Fallback: nothing passed gates → force EU +1 unconditionally
    if best_eu_edge_val == -999.0:
        pct_plus1 = _eu_pct_fn(eu_side, -1)
        best_eu_n = -1
        best_eu_pct_val = pct_plus1 if pct_plus1 is not None else round(ph + pd_, 1)
        best_eu_edge_val = best_eu_pct_val - _EU_PLUS1_IMPLIED.get(eu_side, 60.0)
        logger.info(f"[PySelect] EU fallback to +1: pct={best_eu_pct_val:.1f}%")

    if best_eu_n == -1:
        best_eu_line_fmt = "+1"
    elif best_eu_n == 0:
        best_eu_line_fmt = "0"
    else:
        best_eu_line_fmt = f"-{best_eu_n}"

    implied_eu = _EU_PLUS1_IMPLIED.get(eu_side, 60.0) if best_eu_n == -1 else implied_eu_base
    edge_eu    = round(best_eu_edge_val, 1)
    conf_eu    = _calibrate_confidence(best_eu_pct_val)
    if edge_eu < 0:
        conf_eu = min(conf_eu, 0.52)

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
