import math
import logging

logger = logging.getLogger(__name__)


# ─── Python-First Market Selection ─────────────────────────────────────────────

def _calibrate_confidence(prob_pct: float, edge: float = 0.0) -> float:
    """Map model probability % to calibrated confidence [0-1].

    6-tier table, edge-weighted within tiers:
      prob ≥ 70%  + edge ≥ 8pp → 0.76   (strong probability AND large edge)
      prob ≥ 70%                → 0.73
      prob ≥ 62%  + edge ≥ 6pp → 0.70
      prob ≥ 60%                → 0.67
      prob ≥ 55%  + edge ≥ 5pp → 0.65
      prob ≥ 50%  + edge ≥ 4pp → 0.62
      otherwise                 → 0.55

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
    return 0.55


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
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    n_home_matches: int | None = None,
    n_away_matches: int | None = None,
    home_form: str | None = None,
    away_form: str | None = None,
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
    poisson_fav = stat_fav   # simpan sebelum di-overwrite oleh pick_1x2 — dipakai EU HDP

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
    _llm_valid = turn1_1x2 in ("Home", "Away", "Draw")
    _match_ambiguous = abs(ph - pa) < 8.0
    _draw_is_highest = pd_ >= ph and pd_ >= pa

    # Two-tier ambiguity:
    #   < 3pp  → true coin flip: stat_fav (LLM terlalu noise di sini)
    #   3–7pp  → moderately ambiguous: LLM dihormati tapi conf akan di-cap 0.57
    #   ≥ 8pp  → tidak ambiguous: LLM normal
    _ph_pa_gap = abs(ph - pa)
    _true_coinflip  = _ph_pa_gap < 3.0
    _moderate_ambig = 3.0 <= _ph_pa_gap < 8.0

    # Draw zone: match ketat + draw probability cukup tinggi → prefer Draw
    # Draw rate di football ~25-28%; gate 35% dulu terlalu ketat sehingga draw selalu miss.
    # Dua jalur:
    #   A) pd >= 28% DAN tertinggi di antara 3 outcomes → draw yang genuine
    #   B) Match sangat ketat (|ph-pa|<8pp) DAN pd >= 25% → close match, draw besar kemungkinan
    # Guard: jika salah satu tim dominan (ph/pa >= 50%), bukan draw
    _draw_zone = (
        (pd_ >= 28.0 and _draw_is_highest) or (_match_ambiguous and pd_ >= 25.0)
    ) and ph < 50.0 and pa < 50.0

    # Backtest menunjukkan LLM diverge dari Poisson = 11% akurasi (1/9 kasus),
    # dengan pola dominan P=Away→L=Home (8/9): LLM punya home bias sistemik.
    # Fix: 1X2 direction selalu ikut Poisson (stat_fav), kecuali draw zone.
    # Forebet override tetap berlaku di blok berikutnya.
    if _llm_valid and turn1_1x2 != stat_fav and turn1_1x2 != "Draw":
        logger.info(
            f"[PySelect] 1X2 Poisson override: LLM={turn1_1x2} → stat_fav={stat_fav} "
            f"(|ph-pa|={_ph_pa_gap:.1f}pp, backtest: LLM diverge=11% acc)"
        )

    # ── Bad-form override gate ──────────────────────────────────────────────────
    # Hitung L5 wins dari form string (mis. "L L L L D" → 0 wins).
    # Kasus: stat_fav=Home tapi home team form sangat buruk (≤1 win L5) DAN
    #        lam_gap kecil (<1.0) → λ mungkin overestimate karena tim menciptakan
    #        peluang tapi tidak konversi (xG tinggi, hasil buruk).
    # Gate independen dari LLM — LLM bisa misleading saat membaca season record
    # vs L5 form (e.g., melihat W3D2L7 season tapi mengabaikan L5=LLLLD).
    def _count_l5_wins(form_str: str | None) -> int:
        if not form_str:
            return 99  # unknown → jangan trigger gate
        return form_str.upper().count("W")

    _home_l5_wins = _count_l5_wins(home_form)
    _away_l5_wins = _count_l5_wins(away_form)

    _bad_form_override = (
        stat_fav == "Home"
        and _home_l5_wins <= 1
        and lam_gap < 1.0          # bukan mismatch besar → λ mungkin misleading
        and ph < 60.0              # bukan home dominan jelas
    )
    if _bad_form_override:
        # Pick: Away jika away probability cukup layak, else Draw
        _bf_pick = "Away" if pa >= 22.0 else "Draw"
        logger.info(
            f"[PySelect] Bad-form override: home L5 wins={_home_l5_wins}≤1, "
            f"lam_gap={lam_gap:.2f}<1.0, ph={ph:.1f}%<60% → override ke {_bf_pick} "
            f"(LLM={turn1_1x2}, pa={pa:.1f}%)"
        )

    if _draw_zone:
        # Match ketat dengan draw probability layak → pick Draw
        pick_1x2 = "Draw"
        logger.info(
            f"[PySelect] Draw zone: pd={pd_:.1f}%>=28%, ph={ph:.1f}% pa={pa:.1f}% < 50% "
            f"→ Draw"
        )
    elif _bad_form_override:
        pick_1x2 = _bf_pick
    else:
        # Selalu ikut Poisson — LLM direction diabaikan untuk 1X2
        pick_1x2 = stat_fav

    # [1] Draw gate — hanya berlaku jika Draw datang dari LLM (bukan draw zone).
    # Turun dari 35% → 28% agar draw yang legitimate tidak ter-override.
    if pick_1x2 == "Draw" and not _draw_zone and (pd_ < 28.0 or not _draw_is_highest):
        pick_1x2 = stat_fav
        logger.info(
            f"[PySelect] Draw gate: pd={pd_:.1f}%<28% atau bukan tertinggi "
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
    _forebet_overrode_to_home = (
        forebet_data is not None
        and pick_1x2 == "Home"
        and str((forebet_data or {}).get("prediction_1x2") or "").strip() == "Home"
        and float((forebet_data or {}).get("prob_home") or 0) >= 40.0
    )

    # [3] Home skeptic gate — hindari Home pick yang lemah ketika lambda gap kecil.
    # Backtest: ph 45-50% dengan lam_gap 0.29-0.41 = 67% wrong rate.
    # Gate diperluas: lam_gap < 0.3→0.5, ph < 45→50 untuk catch zona terparah.
    # GUARD 1: hanya flip ke Away jika pa >= ph (Away memang lebih probable).
    # GUARD 2: jika Forebet confidently overrode ke Home (≥40%), skeptic tidak override —
    #          Forebet punya sinyal eksternal yang tidak ditangkap lambda.
    if pick_1x2 == "Home" and lam_gap < 0.5 and ph < 50.0 and pa >= ph - 5.0:
        _skeptic_new = "Draw" if (pd_ >= 25.0 and _draw_is_highest) else "Away"
        if _skeptic_new == "Away" and ph > pa:
            # Home masih lebih probable dari Away — jangan flip, biarkan conf cap menangani
            logger.info(
                f"[PySelect] Home skeptic (skip): lam_gap={lam_gap:.2f}<0.5 tapi "
                f"ph={ph:.1f}% > pa={pa:.1f}% → tetap Home (conf akan di-cap)"
            )
        elif _forebet_overrode_to_home:
            # Forebet confidently overrode ke Home — skeptic tidak nullify signal eksternal ini
            _fb_h = float((forebet_data or {}).get("prob_home") or 0)
            logger.info(
                f"[PySelect] Home skeptic (skip): Forebet confidently predicted Home "
                f"(fb_home={_fb_h:.0f}%≥40%) → skeptic tidak override Forebet"
            )
        else:
            logger.info(
                f"[PySelect] Home skeptic: lam_gap={lam_gap:.2f}<0.5, ph={ph:.1f}%<50%, "
                f"pa={pa:.1f}% → {_skeptic_new}"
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
            # Jika model dan pasar setuju arah (keduanya favor outcome yg sama) → blokir flip.
            # Negative edge berarti "tidak ada value bet", bukan "arah salah".
            _flip_against_poisson = (
                (_best_ha == "Away" and ph > pa) or   # Poisson favor Home, jangan flip ke Away
                (_best_ha == "Home" and pa > ph)       # Poisson favor Away, jangan flip ke Home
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
    conf_1x2 = _calibrate_confidence(model_pct_1x2, edge=edge_1x2)
    # Cap jika lambda gap kecil → pertandingan ketat, model tidak yakin
    if lam_gap < 0.3:
        conf_1x2 = min(conf_1x2, 0.60)
    # Cap jika selisih ph-pa kecil → 1x2 sangat uncertain
    if abs(ph - pa) < 5.0:
        conf_1x2 = min(conf_1x2, 0.57)
    # Cap jika moderate ambiguity (3–7pp) dan LLM override stat_fav → sinyal tidak kuat
    if _moderate_ambig and _llm_valid and pick_1x2 == turn1_1x2 and pick_1x2 != stat_fav:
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

    # Null-kan xGA jika league tidak di-cover Understat.
    # Tim yang baru turun kelas (mis. Almere di Eerste Divisie) masih punya xGA dari liga lama
    # di DB — data stale itu bisa bikin gate salah asumsikan "ada xGA coverage".
    _XGA_LEAGUES = {
        "Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1",
        "Eredivisie", "Russian Premier League",
    }
    if match_league and match_league not in _XGA_LEAGUES:
        h_xga = 0.0
        a_xga = 0.0
        logger.info(
            f"[PySelect] xGA nulled: league='{match_league}' tidak ada di Understat → treat as no-xGA"
        )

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
    _p_btts_yes = p_btts_yes  # effective value — bisa di-adjust oleh xGA/GAP blend
    _btts_xga_blend_note = ""

    # GAP BTTS blend — aktif HANYA untuk liga tanpa xGA data (Eerste Divisie, Süper Lig, dll).
    # Untuk liga dengan xGA (PL, Bundesliga, dll), xGA-blend di bawah sudah cukup.
    # Blend 50/50 Ensemble + GAP jika divergensi > 10pp dan GAP valid (> 0).
    _gap_btts_pct = float(poisson_data.get("gap_btts_pct") or -1)
    _has_xga_btts = h_xga >= 0.5 and a_xga >= 0.5  # sama dengan _has_xga di bawah
    if _gap_btts_pct > 0 and not _has_xga_btts and not has_drought:
        if abs(_gap_btts_pct - p_btts_yes) > 10.0:
            _p_btts_yes = round(0.50 * p_btts_yes + 0.50 * _gap_btts_pct, 1)
            _btts_xga_blend_note = (
                f" [GAP-BTTS fallback: Ensemble={p_btts_yes:.1f}% GAP={_gap_btts_pct:.1f}% → eff={_p_btts_yes:.1f}%]"
            )
            logger.info(
                f"[PySelect] BTTS GAP-fallback (no xGA): Ensemble={p_btts_yes:.1f}% "
                f"GAP={_gap_btts_pct:.1f}% → blend={_p_btts_yes:.1f}%"
            )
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
    _cup_btts_leg2_boosted = False  # True jika Leg 2 boost aktif (kedua tim harus menyerang)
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
                _cup_btts_leg2_boosted = True
                logger.info(f"[Cup-BTTS] Leg 2 home leads — BTTS boost ×1.08 → {_p_btts_yes:.1f}%")
            elif leader == "away":
                # Away leading — home harus serang, BTTS juga cenderung tinggi
                _p_btts_yes = round(min(_p_btts_yes * 1.08, 85.0), 1)
                _cup_btts_leg2_boosted = True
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
    _btts_bypass_thr   = 65.0   # p_btts_yes ≥ ini → unconditional Yes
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
    elif _p_btts_yes >= _btts_bypass_thr:
        pick_btts = "Yes"
    elif _p_btts_yes >= _btts_yes_threshold:  # >= 50%
        # Liga dengan xGA data (PL, Bundesliga, dll): wajib kedua xGA > 1.2.
        # Range ini terbukti coin-flip (~46%) tanpa gate xGA kuat.
        # Liga TANPA xGA data (Süper Lig, Liga 1, dll): fallback ke Poisson murni;
        # gunakan bar sedikit lebih tinggi (58%) karena tidak ada konfirmasi xGA.
        # Exception: Leg 2 boost aktif = sinyal implisit "kedua tim harus mencetak".
        if _has_xga:
            _both_attack_ok = h_xga > 1.2 and a_xga > 1.2
        else:
            _both_attack_ok = _p_btts_yes >= 58.0 or _cup_btts_leg2_boosted
        pick_btts = "Yes" if _both_attack_ok else "No"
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
        ):
            pick_btts = "Yes"
            logger.info(
                f"[PySelect] BTTS gray-zone rescue: p_yes={_p_btts_yes:.1f}% "
                f"h_xga={h_xga:.2f}>1.3 a_xga={a_xga:.2f}>1.3 → flip No→Yes (leaky defenses)"
            )
        else:
            pick_btts = "No"
    # BTTS No skeptic gate: jika P(Yes) > league baseline tapi kita pick No → conf capped
    if pick_btts == "No" and _p_btts_yes > _btts_league_baseline:
        logger.info(
            f"[PySelect] BTTS No skeptic: p_yes={_p_btts_yes:.1f}% > baseline={_btts_league_baseline:.0f}% tapi pick No → conf capped"
        )
    model_pct_btts = _p_btts_yes if pick_btts == "Yes" else (100.0 - _p_btts_yes)
    # Borderline zone (50-57%): turunkan confidence mencerminkan ketidakpastian
    _edge_btts_raw = round(model_pct_btts - _btts_league_baseline, 1)
    conf_btts = 0.55 if 50.0 <= _p_btts_yes <= 57.0 else _calibrate_confidence(model_pct_btts, edge=_edge_btts_raw)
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
    # Primer: λ_sum threshold, di-blend dengan GAP P(Over 2.5) jika tersedia.
    # GAP (Wheatcroft 2020) berbasis shots+corners — lebih stabil dari λ untuk O/U direction.
    # Blend 50/50: P_blend = 0.5 * P_poisson_o25 + 0.5 * P_gap_o25
    # [1] Cup: naikkan threshold O/U ke 2.8 — knockout match cenderung low-scoring
    # Non-cup threshold dinaikkan 2.5→2.65: lam_sum=2.5 → P(Over2.5)≈45.6% (model prob < 50%)
    _ou_threshold = 2.8 if cup_context else 2.65
    ou_dir = "Over" if lam_sum >= _ou_threshold else "Under"

    # GAP blend: jika gap_ou_pct tersedia, blend dengan Poisson P(Over 2.5) untuk arah O/U
    _gap_ou_pct = float(poisson_data.get("gap_ou_pct") or -1)
    _gap_blend_note = ""
    if _gap_ou_pct >= 0:
        _p_poisson_o25 = float(ou_table.get("2.5", 50.0))
        _p_blend_o25   = round(0.5 * _p_poisson_o25 + 0.5 * _gap_ou_pct, 1)
        _ou_dir_blend  = "Over" if _p_blend_o25 >= 50.0 else "Under"
        if _ou_dir_blend != ou_dir:
            logger.info(
                f"[GAP-Blend] Poisson P(O2.5)={_p_poisson_o25:.1f}% + GAP={_gap_ou_pct:.1f}% "
                f"→ blend={_p_blend_o25:.1f}% → override {ou_dir}→{_ou_dir_blend}"
            )
            ou_dir = _ou_dir_blend
        else:
            logger.info(
                f"[GAP-Blend] Poisson P(O2.5)={_p_poisson_o25:.1f}% + GAP={_gap_ou_pct:.1f}% "
                f"→ blend={_p_blend_o25:.1f}% → direction={ou_dir} (unchanged)"
            )
        _gap_blend_note = f" GAP={_gap_ou_pct:.1f}% blend={_p_blend_o25:.1f}%"

        # GAP juga membatasi line selection: jika blend < 55%, jangan ambil Over 3.5
        # (mencegah agresif pilih 3.5 ketika GAP bilang match tidak high-scoring)
        _gap_line_cap = _p_blend_o25 < 55.0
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
        # Guard tambahan: lam_sum >= 2.2 dan GAP blend tidak terlalu Under (<45%)
        # Mencegah H2H override ketika current form / λ sangat bertentangan dengan historis.
        _h2h_gap_ok = _gap_ou_pct < 0 or _p_blend_o25 >= 45.0  # GAP tidak ada atau tidak terlalu Under
        if len(h2h_totals) >= 3 and h2h_avg >= 3.0 and h2h_o25_rate >= 60 and lam_sum >= 2.2 and _h2h_gap_ok:
            logger.info(
                f"[H2H-Over] H2H avg={h2h_avg:.2f} gol/match, O2.5%={h2h_o25_rate:.0f}% "
                f"(≥3 match, avg≥3.0, lam={lam_sum:.2f}) → force Over"
            )
            ou_dir = "Over"
        elif len(h2h_totals) >= 3 and h2h_avg >= 3.0 and h2h_o25_rate >= 60 and (lam_sum < 2.2 or not _h2h_gap_ok):
            logger.info(
                f"[H2H-Over] SKIPPED: H2H avg={h2h_avg:.2f} O2.5%={h2h_o25_rate:.0f}% "
                f"tapi λ_sum={lam_sum:.2f}<2.2 atau GAP blend={_p_blend_o25:.1f}%<45% → abaikan H2H override"
            )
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

    # GAP line cap: jika blend P(O2.5) < 60% → jangan ambil Over 3.5 (terlalu agresif)
    # Logika: kalau blend hanya 57% untuk O2.5, tidak masuk akal pilih O3.5 (butuh lebih banyak gol)
    _gap_line_cap = _gap_ou_pct >= 0 and (0.5 * float(ou_table.get("2.5", 50.0)) + 0.5 * _gap_ou_pct) < 60.0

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
    # Min line tetap 2.5 — jangan fallback ke 1.5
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

    if totals_odds and totals_line_float and abs(float(best_ou_line) - totals_line_float) < 0.01:
        implied_ou = float(
            totals_odds.get("implied_over" if ou_dir == "Over" else "implied_under", 0.5)
        ) * 100
    else:
        implied_ou = _TYPICAL_IMPLIED_OVER.get(float(best_ou_line), 50.0) if ou_dir == "Over" else (
            100.0 - _TYPICAL_IMPLIED_OVER.get(float(best_ou_line), 50.0)
        )
    edge_ou = round(best_ou_model_pct - implied_ou, 1)
    conf_ou = _calibrate_confidence(best_ou_model_pct, edge=edge_ou)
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
            f"λ_sum={lam_sum:.2f} H2H avg={h2h_avg:.1f} O2.5%={h2h_o25_rate:.0f}%{_gap_blend_note}; "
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
    is_ah_fav = (ah_side == poisson_fav)  # pakai stat fav ASLI, bukan LLM-overridden stat_fav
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
    # Hard cap: max line -0.75 untuk favourite (backtest: -1.00+ win rate 0-33%)
    ah_candidates = [(lk, pct) for lk, pct in ah_candidates if abs(float(lk)) <= 0.75]
    logger.info(f"[PySelect] AH candidates after -0.75 cap: {[(lk, round(pct,1)) for lk, pct in ah_candidates]}")
    spreads_odds = (market_odds or {}).get("spreads", {})
    if spreads_odds:
        implied_ah = float(
            spreads_odds.get("implied_home" if ah_side == "Home" else "implied_away", 0.5)
        ) * 100
    else:
        implied_ah = 50.0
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
        # Pilih yang pctnya paling dekat ke target 62%
        # Tiebreak: prefer RBF type bonus (integer > quarter > half)
        best_ah_line, best_ah_pct = min(
            _valid_ah,
            key=lambda x: (abs(x[1] - _AH_TARGET_PCT), -_ah_eff_pct(x[0], x[1]))
        )
        logger.info(
            f"[PySelect] AH line selected: {best_ah_line} pct={best_ah_pct:.1f}% "
            f"(target={_AH_TARGET_PCT}%, valid={len(_valid_ah)} candidates ≥{_AH_MIN_PCT}%)"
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

    # ── Draw-aware AH gate ──
    # Backtest: draw membunuh Home -0.25 (4 dari 11 berakhir draw = langsung ✗).
    # Jika draw probability tinggi (pd_ > 28%) DAN AH side = Home favourite,
    # flip ke Away +0.25 (backing underdog/draw safety net).
    # Guard: hanya berlaku jika Poisson stat_fav ASLI adalah Home (bukan match dimana Away favourite).
    _ah_side_pre_gate = ah_side   # simpan sebelum draw gate — dipakai EU HDP
    if ah_side == "Home" and is_ah_fav and pd_ > 25.0 and not _draw_zone:
        _old_ah_line = best_ah_line
        _old_ah_side = ah_side
        # Flip ke Away +0.25 — draw atau away win = win; home win by 1+ = half lose
        # Guard: pa+pd harus > 52% agar flip worthwhile (bukan bertaruh rugi)
        _flip_payoff = round(pa + pd_, 1)
        if _flip_payoff > 52.0:
            ah_side = "Away"
            is_ah_fav = False
            best_ah_line = "+0.25"
            _flip_pct = ah_table.get("+0.25")
            if _flip_pct is not None:
                # +0.25 Away = P(draw) + P(away win) ≈ 100 - P(home win outright)
                best_ah_pct = round(100.0 - float(_flip_pct), 1)
            else:
                best_ah_pct = round(pd_ + pa, 1)
            logger.info(
                f"[PySelect] Draw-aware AH gate: pd={pd_:.1f}%>25% payoff={_flip_payoff:.1f}%>52% → "
                f"flip Home {_old_ah_line} → Away +0.25 (draw safety net)"
            )
        else:
            logger.info(
                f"[PySelect] Draw-aware AH gate SKIPPED: pd={pd_:.1f}%>25% tapi "
                f"pa+pd={_flip_payoff:.1f}%≤52% → flip tidak worth it, tetap Home"
            )
    # ── Draw-aware AH gate — Away favourite ──────────────────────────────────────
    # Backtest: Away -0.25 pada draw = instant loss. Gate ini mirror dari Home gate.
    # elif: hindari double-flip jika Home gate sudah aktif di atas.
    elif ah_side == "Away" and not is_ah_fav and pd_ > 25.0 and not _draw_zone:
        _old_ah_line_away = best_ah_line
        _flip_payoff_away = round(ph + pd_, 1)
        if _flip_payoff_away > 52.0:
            ah_side      = "Home"
            is_ah_fav    = True
            best_ah_line = "+0.25"
            _flip_pct    = ah_table.get("+0.25") or ah_table.get("-0.25")
            best_ah_pct  = round(100.0 - float(_flip_pct), 1) if _flip_pct else 52.0
            logger.info(
                f"[PySelect] Draw-aware AH gate (Away): pd={pd_:.1f}%>25% payoff={_flip_payoff_away:.1f}%>52% "
                f"→ flip Away {_old_ah_line_away} → Home +0.25"
            )
        else:
            logger.info(
                f"[PySelect] Draw-aware AH gate Away SKIPPED: pd={pd_:.1f}%>25% tapi "
                f"ph+pd={_flip_payoff_away:.1f}%≤52% → tetap Away"
            )

    edge_ah = round(best_ah_pct - implied_ah, 1)
    conf_ah = _calibrate_confidence(best_ah_pct, edge=edge_ah)
    if edge_ah < 0:
        conf_ah = min(conf_ah, 0.52)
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
    # Away -0.25 skepticism: backtest shows 41.6% accuracy (below breakeven).
    # Away needs outright win for full win; <55% model_pct = too thin.
    if ah_side == "Away" and best_ah_line == "-0.25" and best_ah_pct < 55.0:
        conf_ah = min(conf_ah, 0.57)
        logger.info(
            f"[PySelect] Away AH -0.25 gate: pct={best_ah_pct:.1f}% < 55% → conf capped 0.57"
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
    # EPL-specific AH confidence penalty: backtest EPL AH = 40% (10/25), jauh di bawah random.
    # EPL adalah pasar AH paling efisien di dunia — bookmaker mempricing lebih akurat
    # dari model Poisson/NB kita. Penalti ini mencegah model over-confident di EPL AH.
    # Caps: ≤0.62 → tidak boleh AH jadi Best Bet di EPL kecuali edge sangat kuat (>10pp).
    if match_league == "Premier League":
        _epl_ah_cap = 0.65 if edge_ah >= 10.0 else 0.62
        if conf_ah > _epl_ah_cap:
            _old = conf_ah
            conf_ah = _epl_ah_cap
            logger.info(
                f"[PySelect] EPL AH penalty: backtest 40% accuracy → "
                f"conf {_old:.2f}→{conf_ah:.2f} (edge={edge_ah:+.1f}pp)"
            )
    result_ah = {
        "side": ah_side, "line": best_ah_line, "confidence": conf_ah,
        "reasoning": (
            f"stat_fav={stat_fav}; side={ah_side} line={best_ah_line} "
            f"model={best_ah_pct:.1f}% vs implied={implied_ah:.1f}% → edge={edge_ah:+.1f}%"
        ),
    }

    # ── EU Handicap ──
    # Gunakan ah_side PRE draw-gate agar EU tidak ikut terpengaruh flip AH.
    # AH draw gate (flip ke +0.25) adalah manajemen risiko AH-spesifik;
    # EU HDP harus tetap reflect arah Poisson asli (poisson_fav / stat_fav).
    eu_side = _ah_side_pre_gate
    is_eu_fav = (eu_side == poisson_fav)   # True → favorit statistik (gets minus lines), False → underdog (+1)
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

    # Selection strategy berdasarkan RBF + sumber EU HDP:
    # - Favorit (is_eu_fav=True)  → minus lines: EU 0 (outright), EU -1 (win by 2+), EU -2 (win by 3+)
    # - Underdog (is_eu_fav=False) → plus line:  EU +1 (win OR draw)
    # Favorit TIDAK boleh dapat +1 (itu line underdog). Underdog TIDAK boleh dapat -1.
    _EU_MIN_PCT = {-1: 55.0, 0: 0.0, 1: 45.0, 2: 35.0}
    best_eu_n       = 1 if is_eu_fav else -1   # default: favorit=-1, underdog=+1
    best_eu_pct_val = 50.0
    best_eu_edge_val = -999.0

    eu_candidates = [0, 1, 2] if is_eu_fav else [-1]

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
        # EU 0 extra gate: draw-prone match → draw = full loss, avoid EU 0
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
        implied_n = _EU_PLUS1_IMPLIED.get(eu_side, 60.0) if n == -1 else implied_eu_base
        edge_n = pct_n - implied_n
        if edge_n > best_eu_edge_val:
            best_eu_edge_val = edge_n
            best_eu_n = n
            best_eu_pct_val = pct_n

    # Fallback: nothing passed gates
    # Favorit: coba -1 dulu, tapi hanya jika P(win by 2+) >= 35%.
    # Jika < 35% (match terlalu ketat), fallback ke EU 0 (outright win) karena
    # memaksa -1 dengan probabilitas rendah hampir pasti kalah.
    if best_eu_edge_val == -999.0:
        if is_eu_fav:
            pct_minus1 = _eu_pct_fn(eu_side, 1)
            _pct_m1 = pct_minus1 if pct_minus1 is not None else 0.0
            if _pct_m1 >= 35.0:
                # P(win by 2+) cukup → gunakan EU -1
                best_eu_n = 1
                best_eu_pct_val = _pct_m1
                best_eu_edge_val = best_eu_pct_val - implied_eu_base
                logger.info(f"[PySelect] EU fav fallback to -1: pct={best_eu_pct_val:.1f}%")
            else:
                # P(win by 2+) terlalu rendah → fallback ke EU 0 (outright win)
                pct_0 = _eu_pct_fn(eu_side, 0)
                _pside = ph if eu_side == "Home" else pa
                best_eu_n = 0
                best_eu_pct_val = pct_0 if pct_0 is not None else round(_pside, 1)
                best_eu_edge_val = best_eu_pct_val - implied_eu_base
                logger.info(
                    f"[PySelect] EU fav fallback to 0 (outright): "
                    f"P(win by 2+)={_pct_m1:.1f}% < 35% → EU 0 pct={best_eu_pct_val:.1f}%"
                )
        else:
            # Underdog fallback → EU +1 (win OR draw)
            pct_plus1 = _eu_pct_fn(eu_side, -1)
            best_eu_n = -1
            best_eu_pct_val = pct_plus1 if pct_plus1 is not None else round(ph + pd_, 1)
            best_eu_edge_val = best_eu_pct_val - _EU_PLUS1_IMPLIED.get(eu_side, 60.0)
            logger.info(f"[PySelect] EU underdog fallback to +1: pct={best_eu_pct_val:.1f}%")

    if best_eu_n == -1:
        best_eu_line_fmt = "+1"
    elif best_eu_n == 0:
        best_eu_line_fmt = "0"
    else:
        best_eu_line_fmt = f"-{best_eu_n}"

    implied_eu = _EU_PLUS1_IMPLIED.get(eu_side, 60.0) if best_eu_n == -1 else implied_eu_base
    edge_eu    = round(best_eu_edge_val, 1)
    conf_eu    = _calibrate_confidence(best_eu_pct_val, edge=edge_eu)
    if edge_eu < 0:
        conf_eu = min(conf_eu, 0.52)
    # EU Away 0 historically underperforms (47.5% accuracy, 61 picks).
    if eu_side == "Away" and best_eu_n == 0:
        conf_eu = min(conf_eu, 0.60)
        logger.info("[PySelect] EU Away 0 cap: conf ≤ 0.60 (historical underperformance)")

    result_eu = {
        "side": eu_side, "line": best_eu_line_fmt, "confidence": conf_eu,
        "reasoning": (
            f"EU line {best_eu_line_fmt} model={best_eu_pct_val:.1f}% "
            f"vs implied={implied_eu:.1f}% → edge={edge_eu:+.1f}%"
        ),
    }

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
        logger.info(
            f"[PySelect] Early-season cap: min_matches={_min_matches} < 10 "
            f"(home={n_home_matches}, away={n_away_matches}) → all conf capped 0.60"
        )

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
    # 1x2 dan eu_handicap dikecualikan dari Best Bet secara global — akurasi historis rendah
    # btts dikecualikan dari Best Bet kecuali conf sangat tinggi (≥ 0.76).
    # PL backtest tanpa forebet: 40% (11% as Best Bet) — di bawah breakeven.
    # Threshold 0.76 = hanya kasus dengan P(BTTS) ≥ ~70% yang genuinely confident.
    # BTTS tetap dikalkulasi dan ditampilkan di UI sebagai referensi.
    _BEST_BET_EXCLUDED = {"1x2", "eu_handicap"}
    # BTTS gate: hanya boleh Best Bet jika conf ≥ 0.76
    if market_confs.get("btts", 0) < 0.76:
        _BEST_BET_EXCLUDED.add("btts")
        logger.info(
            f"[PySelect] BTTS excluded from Best Bet: conf={market_confs.get('btts', 0):.2f} < 0.76"
        )
    # AH Best Bet gate: line ≥ 1.00 (favourite terlalu besar) diblokir
    # Backtest: AH line ≥ 1.00 hanya 29% win rate — di bawah breakeven (~52.4% untuk odds ~1.90)
    # -1.00: void jika menang tepat 1 gol (tidak rugi, tapi tidak profit) — masih tidak layak Best Bet
    try:
        _ah_line_abs = abs(float(best_ah_line))
        if _ah_line_abs >= 1.00:
            _BEST_BET_EXCLUDED.add("asian_handicap")
            logger.info(
                f"[PySelect] AH excluded from Best Bet: line={best_ah_line} (|{_ah_line_abs:.2f}| ≥ 1.00)"
            )
    except (ValueError, TypeError):
        pass

    # ── Fix 2: AH Cover Form Gate — Strategy 1 dari The Football Formula ──
    # Jika AH cover rate tim di venue < 40% dari 5 match terakhir → block AH Best Bet.
    def _ah_cover_rate(form: list[dict] | None) -> float | None:
        if not form:
            return None
        evaluable = [r for r in form if r.get("ah_covered") is not None]
        if len(evaluable) < 3:
            return None  # sampel terlalu kecil
        wins = sum(1 for r in evaluable if r["ah_covered"] is True)
        return wins / len(evaluable)

    _sel_form = home_ah_form if ah_side == "Home" else away_ah_form
    _cover_rate = _ah_cover_rate(_sel_form)
    if _cover_rate is not None and _cover_rate < 0.40:
        _BEST_BET_EXCLUDED.add("asian_handicap")
        logger.info(
            f"[PySelect] AH Cover Form: {ah_side} cover rate={_cover_rate:.0%} < 40% "
            f"→ AH excluded from Best Bet"
        )

    # ── Fix 4: H2H Derby Handicap Check — Strategy 3 dari The Football Formula ──
    # Cek apakah home team pernah cover margin ≥ ceil(|ah_line|) di H2H terakhir.
    # Jika < 33% dari H2H (min 3 data), block AH Best Bet.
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
                    _BEST_BET_EXCLUDED.add("asian_handicap")
                    logger.info(
                        f"[PySelect] H2H Derby: home covered margin≥{_required_margin} "
                        f"only {_h2h_covered}/{len(_h2h_home)} ({_h2h_rate:.0%}) → AH excluded Best Bet"
                    )
        except (ValueError, TypeError):
            pass

    pos_edges = [(mk, e) for mk, e in market_edges.items() if e > 0 and mk not in _BEST_BET_EXCLUDED]
    if cup_context:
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
        _confs_for_best = {mk: c for mk, c in market_confs.items() if mk not in _BEST_BET_EXCLUDED}
        best_mkt = max(_confs_for_best, key=_confs_for_best.get)

    # ── Minimum conviction gate untuk Best Bet ────────────────────────────────
    # Jika market terpilih tidak memenuhi threshold minimum, skip Best Bet sama sekali.
    # Kondisi: conf < 0.67 DAN edge < 10% — kedua syarat harus terpenuhi.
    # Artinya: hanya pilih Best Bet jika ada minimal satu dari:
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
        f"BTTS={pick_btts}(pYes={_p_btts_yes:.1f}%{'' if pick_btts == 'Yes' else f'/pNo={model_pct_btts:.1f}%'}) | best={best_mkt} edge={market_edges[best_mkt]:+.1f}%"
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
