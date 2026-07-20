"""Prediction readiness gates derived from graph audit and 1xBet odds state."""

from __future__ import annotations

from typing import Any


_MARKET_REASON_CODES = {
    "1x2": "MARKET_1X2_MISSING",
    "h2h": "MARKET_1X2_MISSING",
    "over_under": "MARKET_OU_MISSING",
    "totals": "MARKET_OU_MISSING",
    "asian_handicap": "MARKET_AH_MISSING",
    "spreads": "MARKET_AH_MISSING",
    "btts": "MARKET_BTTS_MISSING",
    "double_chance": "MARKET_DC_MISSING",
}

_ACTION_META = {
    "REFRESH_1XBET_ODDS": {
        "code": "REFRESH_1XBET_ODDS",
        "label": "Refresh 1xBet Odds",
        "blocking_level": "market_selection",
        "endpoint": "POST /api/scrape/match/{match_id}/odds",
        "after_success": "rerun_prediction_readiness",
    },
    "FIX_GRAPH_DATA": {
        "code": "FIX_GRAPH_DATA",
        "label": "Fix Graph Data",
        "blocking_level": "probability_model",
        "endpoint": None,
        "after_success": "rerun_prediction_readiness",
    },
}

_REASON_ACTIONS = {
    "ODDS_1XBET_MISSING": "REFRESH_1XBET_ODDS",
    "ODDS_1XBET_STALE": "REFRESH_1XBET_ODDS",
    "MARKET_1X2_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_AH_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_OU_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_BTTS_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_DC_MISSING": "REFRESH_1XBET_ODDS",
    "AUDIT_FAIL": "FIX_GRAPH_DATA",
    "PLAYER_POST_KICKOFF_BLOCKED": "NO_ACTION_INFO",
    "PLAYER_FEATURE_SHADOW_ONLY": "NO_ACTION_INFO",
    "DRY_RUN": "NO_ACTION_INFO",
}


def build_prediction_readiness(
    *,
    audit_snapshot: dict[str, Any] | None,
    market_odds: dict[str, Any] | None,
    model_result: dict[str, Any] | None = None,
    persist_requested: bool = False,
    backtest: bool = False,
    required_markets: tuple[str, ...] | None = None,
    match_league: str | None = None,
) -> dict[str, Any]:
    """Build multi-level readiness without blocking probability calculation."""
    audit = audit_snapshot or {}
    odds = market_odds or {}
    warnings = set(audit.get("warnings") or [])
    reason_codes: list[str] = []

    audit_result = audit.get("graph_audit_result")
    audit_ready = audit.get("ready_for_prediction_data_layer")
    ready_for_probability_model = audit_result in {"PASS", "WARN"} and audit_ready is not False
    if not ready_for_probability_model:
        reason_codes.append("AUDIT_FAIL" if audit_result == "FAIL" else "AUDIT_UNAVAILABLE")

    if "PLAYER_POST_KICKOFF_BLOCKED" in warnings:
        reason_codes.append("PLAYER_POST_KICKOFF_BLOCKED")

    odds_status = _odds_status(audit)
    # BACKTEST: audit hanya mengenali odds 1xBet, sedangkan korpus historis mayoritas
    # menyimpan odds Sofascore/bet365 (1.072 match) atau The Odds API — itu tetap
    # HARGA PASAR RIIL dan justru kontemporer dgn match-nya. Terima bila market yang
    # dibutuhkan memang ADA di market_odds; bukan mengabaikan absennya odds (kalau
    # kosong, kode ODDS_1XBET_MISSING tetap muncul). Produksi tak berubah.
    _avail_now = _available_markets(odds)
    _backtest_odds_ok = backtest and bool(_avail_now)
    if (odds_status == "NOT_AVAILABLE" or "ODDS_1XBET_MISSING" in warnings) and not _backtest_odds_ok:
        reason_codes.append("ODDS_1XBET_MISSING")
    elif odds_status == "STALE" or "ODDS_1XBET_STALE" in warnings:
        # FIX (2026-07-11, backtest PL 25/26): staleness diukur relatif ke SEKARANG —
        # utk match historis (backtest) odds pre-match yang tersimpan justru odds
        # kontemporer yang benar → STALE bukan bloker di mode backtest (tanpa ini
        # SEMUA best_bet backtest ter-null → BB accuracy tak pernah bisa dievaluasi).
        # ODDS_1XBET_MISSING tetap bloker (tak ada odds = beneran tak ada).
        if not backtest:
            reason_codes.append("ODDS_1XBET_STALE")
    elif odds_status == "INVALID":
        reason_codes.append("ODDS_1XBET_INVALID")

    required = required_markets or _required_markets_from_result(model_result)
    available_markets = _avail_now   # sudah dihitung di blok odds_status di atas
    missing_markets = [
        market for market in required
        if market not in available_markets
    ]
    if not any(code.startswith("ODDS_1XBET_") for code in reason_codes):
        for market in missing_markets:
            reason_codes.append(_MARKET_REASON_CODES.get(market, f"MARKET_{market.upper()}_MISSING"))

    # NT exemption: untuk national team competitions (WC, qualifiers, continental),
    # 1xBet sering tidak cover fixture → ODDS_1XBET_MISSING dan AUDIT_FAIL (dari
    # graph audit yang gagal karena odds/lineup absen) selalu blokir best_bet.
    # Tapi model NT tetap punya directional signal genuine (WC 2026: O/U 65.6% acc;
    # DC-NT ratings ter-validasi 54.5% 1x2 PIT). Exemption:
    # (1) Tolak hanya bila ada bloker FUNDAMENTAL: PLAYER_POST_KICKOFF_BLOCKED,
    #     MODEL_PROBABILITY_MISSING, atau audit FAIL karena data corruption (bukan odds absen)
    # (2) ODDS_1XBET_MISSING / AUDIT_FAIL karena lineup/odds kosong → IZINKAN market selection
    # (3) value_bet tetap di-suppress (edge vs fake implied = no genuine value signal)
    _nt_odds_exempt = False
    _nt_hard_blockers = {"PLAYER_POST_KICKOFF_BLOCKED", "MODEL_PROBABILITY_MISSING"}
    if match_league is not None:
        try:
            from backend.core.config import _NT_COMPETITIONS as _NT_COMP_READINESS
            if (match_league in _NT_COMP_READINESS
                    and not any(rc in _nt_hard_blockers for rc in reason_codes)):
                _nt_odds_exempt = True
        except ImportError:
            pass

    # BACKTEST exemption (2026-07-20) — pelengkap fix ODDS_1XBET_STALE (2026-07-11).
    # Match historis SELALU gagal graph audit karena artefak pre-match yang memang
    # tak pernah ada/tak tersimpan untuk pertandingan lampau (WHOSCORED_MATCH_ID_
    # MISSING, FOTMOB_LINEUP_MISSING, HISTORY_*_INCOMPLETE) — bukan korupsi data.
    # Tanpa ini AUDIT_FAIL memblokir market selection → best_bet SELALU null di
    # backtest → akurasi BB tak pernah bisa diukur (terverifikasi: 100 match PL
    # ber-odds lengkap, BEST BET 0/0).
    # Syarat ketat: (a) mode backtest, (b) probabilitas model ada, (c) TIDAK ada
    # bloker fundamental, (d) odds tetap WAJIB — kode ODDS_/MARKET_* di bawah tetap
    # menolak, jadi edge tetap dari harga pasar riil, bukan konstanta.
    # Produksi (backtest=False) TIDAK berubah sama sekali.
    _backtest_audit_exempt = (
        backtest
        and _model_probability_available(model_result)
        and not any(rc in _nt_hard_blockers for rc in reason_codes)
    )

    # For NT exempt matches: probability model gate passes if model probabilities exist
    # (regardless of graph audit result, which fails due to missing odds/lineup not data corruption)
    _eff_prob_ready = ready_for_probability_model or (
        _nt_odds_exempt and _model_probability_available(model_result)
    ) or _backtest_audit_exempt

    ready_for_market_selection = (
        _eff_prob_ready
        and (
            not any(code.startswith("ODDS_1XBET_") for code in reason_codes)
            or _nt_odds_exempt  # NT exemption: model signal valid without market pricing
        )
        and (not missing_markets or _nt_odds_exempt)
    )

    model_probability_available = _model_probability_available(model_result)
    if model_result is not None and not model_probability_available:
        reason_codes.append("MODEL_PROBABILITY_MISSING")

    ready_for_value_bet = ready_for_market_selection and model_probability_available

    if not persist_requested or backtest:
        reason_codes.append("DRY_RUN")
        ready_for_persist = False
    else:
        ready_for_persist = ready_for_value_bet
        if not ready_for_persist:
            reason_codes.append("PRODUCTION_DISABLED")

    reason_codes = _dedupe(reason_codes)
    required_action_codes = _required_action_codes(reason_codes)
    required_actions = [dict(_ACTION_META[code]) for code in required_action_codes]
    note = None
    if ready_for_probability_model and not ready_for_market_selection:
        note = "Model probability available, market selection unavailable because 1xBet odds missing/stale."

    return {
        "ready_for_probability_model": ready_for_probability_model,
        "ready_for_market_selection": ready_for_market_selection,
        "ready_for_value_bet": ready_for_value_bet,
        "ready_for_persist": ready_for_persist,
        "reason_codes": reason_codes,
        "required_action_codes": required_action_codes,
        "required_actions": required_actions,
        "note": note,
        # transparansi: gate mana yang dilewati via exemption (audit trail)
        "exemptions": [n for n, on in
                       (("nt_odds", _nt_odds_exempt), ("backtest_audit", _backtest_audit_exempt),
                        ("backtest_odds_any_source", _backtest_odds_ok))
                       if on],
    }


def apply_prediction_readiness_gate(model_result: dict[str, Any], readiness: dict[str, Any]) -> dict[str, Any]:
    """Apply market/value readiness to model output without changing probabilities."""
    if not readiness.get("ready_for_market_selection"):
        model_result["best_bet"] = None
        model_result["market_selection_note"] = readiness.get("note")
        # FIX (2026-07-04, sanity-check regresi fix moderate #10): gate ini null-kan
        # best_bet TANPA sync summary.key_insight → invariant "best_bet None <=>
        # key_insight pesan default" (baru dibenerin di _python_select_markets)
        # bocor lagi di sini (readiness gate jalan SETELAH market_service return).
        # Ketemu via re-predict sanity-check match 21089 (EL): best_bet=null tapi
        # key_insight masih "Best edge: eu_handicap Home +1 (+5.9%)" — stale.
        _summary = model_result.get("summary")
        if isinstance(_summary, dict):
            _summary["key_insight"] = "No eligible best bet — all markets excluded"
    return model_result


def _odds_status(audit_snapshot: dict[str, Any]) -> str | None:
    details = audit_snapshot.get("details") or {}
    odds = details.get("odds") or {}
    status = odds.get("status")
    if status:
        return str(status)
    warnings = set(audit_snapshot.get("warnings") or [])
    if "ODDS_1XBET_MISSING" in warnings:
        return "NOT_AVAILABLE"
    if "ODDS_1XBET_STALE" in warnings:
        return "STALE"
    return None


def _required_markets_from_result(model_result: dict[str, Any] | None) -> tuple[str, ...]:
    if not model_result:
        return ("1x2",)
    predictions = model_result.get("predictions")
    if isinstance(predictions, dict):
        keys = tuple(k for k in predictions if k in _MARKET_REASON_CODES)
        if keys:
            return keys
    direct_keys = tuple(
        key for key in ("1x2", "over_under", "asian_handicap", "btts", "double_chance")
        if isinstance(model_result.get(key), dict) and model_result.get(key)
    )
    if direct_keys:
        return direct_keys
    return ("1x2",)


def _available_markets(market_odds: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    key_aliases = {
        "h2h": "1x2",
        "1x2": "1x2",
        "totals": "over_under",
        "over_under": "over_under",
        "spreads": "asian_handicap",
        "asian_handicap": "asian_handicap",
        "btts": "btts",
        "double_chance": "double_chance",
    }
    for key, alias in key_aliases.items():
        value = market_odds.get(key)
        if isinstance(value, dict) and value:
            out.add(alias)
    return out


def _model_probability_available(model_result: dict[str, Any] | None) -> bool:
    if model_result is None:
        return True
    if model_result.get("poisson_probs"):
        return True
    predictions = model_result.get("predictions")
    if isinstance(predictions, dict) and predictions:
        one_x_two = predictions.get("1x2") or {}
        if any(key in one_x_two for key in ("home_prob", "draw_prob", "away_prob", "prediction_value")):
            return True
    return any(key in model_result for key in ("1x2", "over_under", "btts", "asian_handicap"))


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _required_action_codes(reason_codes: list[str]) -> list[str]:
    actions: list[str] = []
    for reason in reason_codes:
        action = _REASON_ACTIONS.get(reason)
        if not action or action == "NO_ACTION_INFO":
            continue
        actions.append(action)
    return _dedupe(actions)
