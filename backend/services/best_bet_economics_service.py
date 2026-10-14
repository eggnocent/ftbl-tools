"""Shadow/forward plumbing for the robust-EV Best Bet policy."""

from __future__ import annotations

import os
import uuid
import hashlib
import json

from backend.core.best_bet_quote_contract import (
    AVAILABLE,
    economics_status,
    valid_executable_odds,
)

from backend.core.betting_economics import (
    POLICY_EXCLUDED_MARKETS,
    BettingContract,
    evaluate_candidates,
)
from backend.core.bet_candidate import ou_settlement_probabilities
from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN
from backend.core.prediction.ah_margin_surface import settlement_probabilities
from backend.models.database import BestBetDecisionSnapshot


POLICY_VERSION = "robust_ev_v1"
_DEFAULT_UNCERTAINTY_RADIUS = 0.10
_SELECTOR_ARMS = {"legacy", "robust_ev_shadow", "robust_ev_production"}


def configured_selector_arm() -> str:
    """Return the active arm; robust-EV is production by explicit approval."""
    arm = os.getenv("BEST_BET_SELECTOR_ARM", "robust_ev_production").strip().lower()
    return arm if arm in _SELECTOR_ARMS else "robust_ev_production"


def _normalise_margins(raw: dict | None) -> dict[int, float]:
    values: dict[int, float] = {}
    for key, value in (raw or {}).items():
        try:
            margin, probability = int(key), float(value)
        except (TypeError, ValueError):
            continue
        if probability >= 0:
            values[margin] = values.get(margin, 0.0) + probability
    total = sum(values.values())
    return {margin: probability / total for margin, probability in values.items()} if total > 0 else {}


def _contract_exclusion_reasons(result: dict, distribution: dict, distribution_reason: str) -> list[str]:
    """Explain why a market cannot become an executable economic contract."""
    if result.get("gated"):
        reasons = ["MARKET_GATED"]
        if result.get("gate_reason"):
            reasons.append(f"GATE_REASON:{result['gate_reason']}")
        return reasons
    if not distribution:
        return [distribution_reason]
    return [str(result.get("economics_status") or "UNAVAILABLE_MISSING_EXACT_QUOTE")]


def _execution_status(item: dict, market_odds: dict, *, policy_excluded: bool = False) -> str:
    """Validate the explicit quote identity before constructing a contract.

    No fallback from a loose odds summary is allowed here.  The market result
    must already identify the selected exact quote; otherwise an old result
    dictionary could manufacture an executable candidate after selection.
    """
    observed = item.get("quote_observed_at")
    if not item.get("probability_policy_version", "").startswith("ou_"):
        observed = observed or market_odds.get("fetched_at")
    status = economics_status(
        execution_status=item.get("execution_status"),
        entry_odds=item.get("entry_odds"),
        quote_source=item.get("quote_source"),
        quote_observed_at=observed,
        quote_stale=bool(item.get("quote_stale") or market_odds.get("quote_stale")),
        policy_excluded=policy_excluded,
    )
    item["economics_status"] = status
    item["quote_observed_at"] = observed
    item["best_bet_eligible"] = status == AVAILABLE and not bool(item.get("gated"))
    return status


def _fair_odds(contract: BettingContract) -> float | None:
    """Fair decimal price for a complete settlement contract, if defined."""
    if len(contract.probabilities) == 2:
        return (1.0 / contract.probabilities[0]) if contract.probabilities[0] > 0 else None
    # Five-state Asian payoff vector: win/half-win/push/half-loss/loss.
    win_exposure = contract.probabilities[0] + 0.5 * contract.probabilities[1]
    loss_exposure = contract.probabilities[4] + 0.5 * contract.probabilities[3]
    return (1.0 + loss_exposure / win_exposure) if win_exposure > 0 else None


def _market_candidate_id(contract: BettingContract, quote_observed_at: str | None) -> str:
    """Stable identity for one concrete executable quote, never analysis-only."""
    payload = {
        "market": contract.market,
        "selection": contract.selection,
        "contract_key": contract.contract_key,
        "odds": contract.odds,
        "quote_source": contract.quote_source,
        "quote_observed_at": quote_observed_at,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _asian_total_contract(result: dict, totals: dict[int, float]):
    if result.get("gated") or not totals:
        return None
    try:
        direction = str(result["prediction"])
        line = float(result["line"])
        odds = float(result["entry_odds"])
    except (KeyError, TypeError, ValueError):
        return None
    if direction not in {"Over", "Under"} or not valid_executable_odds(odds):
        return None

    outcome_order = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)
    # Reuse the exact five-state O/U contract used by LLM candidate economics.
    # This removes a second quarter-line settlement implementation from the
    # Best Bet selector.
    probabilities = ou_settlement_probabilities(totals, direction, line)
    return BettingContract(
        market="over_under",
        selection=f"{direction} {line:g}",
        contract_key=f"ou:{direction.lower()}:{line:.2f}",
        odds=odds,
        probabilities=tuple(probabilities[outcome] for outcome in outcome_order),
        profit_by_outcome=(odds - 1.0, 0.5 * (odds - 1.0), 0.0, -0.5, -1.0),
        quote_source=str(result.get("quote_source") or ""),
        line=line,
    )


def _ah_contract(result: dict, margins: dict[int, float]):
    if result.get("gated") or not margins:
        return None
    try:
        side = str(result["side"])
        line = float(result["line"])
        odds = float(result["entry_odds"])
    except (KeyError, TypeError, ValueError):
        return None
    if side not in {"Home", "Away"} or not valid_executable_odds(odds):
        return None
    probabilities = settlement_probabilities(margins, side, line)
    outcome_order = (WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS)
    payout = (odds - 1.0, 0.5 * (odds - 1.0), 0.0, -0.5, -1.0)
    return BettingContract(
        market="asian_handicap",
        selection=f"{side} {line:+g}",
        contract_key=f"ah:{side.lower()}:{line:+.2f}",
        odds=odds,
        probabilities=tuple(float(probabilities[outcome]) for outcome in outcome_order),
        profit_by_outcome=payout,
        quote_source=str(result.get("quote_source") or ""),
        line=line,
    )


def _eu_contract(result: dict, margins: dict[int, float]):
    """EU lines are binary, but their exact quote may be a DC/1X2/AH proxy."""
    if result.get("gated") or not margins:
        return None
    try:
        side = str(result["side"])
        line = float(result["line"])
        odds = float(result["entry_odds"])
    except (KeyError, TypeError, ValueError):
        return None
    if side not in {"Home", "Away"} or not valid_executable_odds(odds):
        return None
    probability = sum(
        p for margin, p in margins.items()
        if ((margin if side == "Home" else -margin) + line) > 0.0
    )
    # Canonical contract key mirrors resolve_eu_quote's exact-equivalence rules.
    if line == 1.0:
        key = "dc:1x" if side == "Home" else "dc:x2"
    elif line == 0.0:
        key = f"1x2:{side.lower()}"
    else:
        key = f"ah:{side.lower()}:{-(abs(line) + 0.5):+.2f}"
    return BettingContract(
        market="eu_handicap",
        selection=f"{side} {line:+g}",
        contract_key=key,
        odds=odds,
        probabilities=(probability, 1.0 - probability),
        profit_by_outcome=(odds - 1.0, -1.0),
        quote_source=str(result.get("quote_source") or ""),
        line=line,
    )


def _binary_contract(market: str, result: dict, odds: float | None, source: str | None):
    if odds is None or result.get("gated"):
        return None
    try:
        p = float(result.get("model_probability", float(result["model_pct"]) / 100.0))
        odds = float(odds)
    except (KeyError, TypeError, ValueError):
        return None
    if not 0.0 <= p <= 1.0 or not valid_executable_odds(odds):
        return None
    selection = str(result.get("prediction") or result.get("side") or result.get("direction") or "")
    line = result.get("line")
    contract_key = f"{market}:{selection}:{line}"
    if market == "double_chance" and selection in {"1X", "X2", "12"}:
        contract_key = f"dc:{selection.lower()}"
    elif market == "1x2" and selection in {"Home", "Away"}:
        contract_key = f"1x2:{selection.lower()}"
    return BettingContract(
        market=market,
        selection=selection,
        contract_key=contract_key,
        odds=odds,
        probabilities=(p, 1.0 - p),
        profit_by_outcome=(odds - 1.0, -1.0),
        quote_source=str(source or ""),
        line=float(line) if line is not None and str(line).replace(".", "", 1).lstrip("-").isdigit() else None,
    )


def build_economic_shadow(result: dict, market_odds: dict | None, *, db=None) -> dict:
    """Build diagnostics without changing the production selector.

    AH is evaluated from the production margin distribution rather than a
    binary cover proxy. EU uses the same margins and is deduplicated against
    its exact DC/1X2/AH equivalent contract.
    """
    if result.get('_best_bet_context') is not None:
        from backend.services.best_bet_aggressive_service import build_candidates
        return build_candidates(result, market_odds, result['_best_bet_context'])
    market_odds = market_odds or {}
    markets = result
    contracts = []
    unsupported = {}

    # Kebijakan tingkat-market ditegakkan SEBELUM kontrak dibangun, bukan setelah
    # ranking: `1x2`/`eu_handicap` tak boleh jadi Best Bet berapa pun EV-nya
    # (lihat `POLICY_EXCLUDED_MARKETS` untuk buktinya). Sebelum 2026-08-09 hanya
    # jalur legacy yang menegakkannya — secara STRUKTURAL, lewat loop `_bb_scores`
    # yang cuma mengiterasi 4 market — sementara selektor ini membangun kandidat
    # dari keenam market dan hanya menyaring `gated`. Karena `1x2` ter-gate cuma
    # 0,1% dan `eu_handicap` 1,4% di korpus, pengecualiannya praktis lenyap begitu
    # arm `robust_ev_production` aktif: terukur 3 dari 13 match upcoming keluar
    # dengan `best_bet=eu_handicap`.
    #
    # Alasannya dicatat sebagai `POLICY_EXCLUDED_MARKET` di `unsupported` — jadi
    # market-nya tetap TERLIHAT di diagnostik (analisis tak hilang), yang dilarang
    # hanya kelayakannya jadi taruhan yang direkomendasikan.
    # Exclusion DINAMIS per-match (guard prior AH, `Away +0.50`, `|line| ≥ 1.00`,
    # NT-guard) ikut dihormati lewat kanal gate `bb_excluded_markets` yang diisi
    # `_python_select_markets`. Tanpa itu, exclusion tersebut hanya berlaku di
    # jalur legacy `_bb_scores` dan selektor ini bisa memenangkan kontrak yang
    # sengaja ditahan — mis. AH di garis yang belum punya prior terukur.
    #
    # Fallback ke himpunan statis saat kunci ABSEN adalah disengaja: pemanggil
    # lama & unit test memanggil fungsi ini dengan `result` minimal, dan
    # kebijakan tingkat-market tetap harus berlaku di sana.
    _dynamic_excluded = set(result.get("bb_excluded_markets") or ())
    _blocked_markets = set(POLICY_EXCLUDED_MARKETS) | _dynamic_excluded

    def _policy_blocked(market: str) -> bool:
        if market not in _blocked_markets:
            return False
        if markets.get(market):
            unsupported[market] = [
                "POLICY_EXCLUDED_MARKET" if market in POLICY_EXCLUDED_MARKETS
                else "BEST_BET_EXCLUDED_FOR_MATCH"
            ]
        return True
    from backend.core.ou_probability import settlement as canonical_ou_settlement
    _raw_totals = (result.get("poisson_probs") or {}).get("total_distribution")
    try:
        canonical_ou_settlement(_raw_totals, "Over", 2.5)
        totals = _normalise_margins(_raw_totals)
    except (ValueError, TypeError):
        totals = {}
    # `over_under` juga bisa di-exclude dinamis (4 titik di `market_service`),
    # dan ia dibangun DI LUAR loop kandidat — jadi guard-nya harus dipasang di
    # sini juga, kalau tidak jalur ini jadi satu-satunya yang bocor.
    ou_item = markets.get("over_under") or {}
    if ou_item:
        _execution_status(ou_item, market_odds, policy_excluded="over_under" in _blocked_markets)
    ou = None if _policy_blocked("over_under") or ou_item.get("economics_status") != AVAILABLE else _asian_total_contract(
        ou_item, totals
    )
    if ou:
        contracts.append(ou)
    elif markets.get("over_under"):
        unsupported["over_under"] = _contract_exclusion_reasons(
            markets["over_under"], totals, "TOTAL_DISTRIBUTION_MISSING"
        )

    for market in ("btts", "double_chance", "1x2"):
        if _policy_blocked(market):
            continue
        item = markets.get(market) or {}
        if item:
            _execution_status(item, market_odds, policy_excluded=market in _blocked_markets)
        odds = item.get("entry_odds")
        if market == "double_chance" and "model_pct" not in item:
            item = dict(item)
            p1x2 = (result.get("poisson_probs") or {}).get("p1x2") or {}
            pick = str(item.get("prediction") or "")
            if pick == "1X":
                item["model_pct"] = float(p1x2.get("home", 0)) + float(p1x2.get("draw", 0))
            elif pick == "X2":
                item["model_pct"] = float(p1x2.get("away", 0)) + float(p1x2.get("draw", 0))
            elif pick == "12":
                item["model_pct"] = float(p1x2.get("home", 0)) + float(p1x2.get("away", 0))
        source = item.get("quote_source")
        contract = _binary_contract(market, item, odds, source) if item.get("economics_status") == AVAILABLE else None
        if contract:
            contracts.append(contract)
        elif item and market not in unsupported:
            unsupported[market] = _contract_exclusion_reasons(item, {0: 1.0}, "MODEL_PROBABILITY_MISSING")
    margins = _normalise_margins((result.get("poisson_probs") or {}).get("margin_distribution"))
    for market, builder in (("asian_handicap", _ah_contract), ("eu_handicap", _eu_contract)):
        if _policy_blocked(market):
            continue
        item = markets.get(market) or {}
        if not item:
            unsupported[market] = ["MARKET_RESULT_MISSING"]
            continue
        _execution_status(item, market_odds, policy_excluded=market in _blocked_markets)
        contract = builder(item, margins) if item.get("economics_status") == AVAILABLE else None
        if contract:
            contracts.append(contract)
        else:
            unsupported[market] = _contract_exclusion_reasons(
                item, margins, "MARGIN_DISTRIBUTION_MISSING"
            )

    try:
        radius = float(os.getenv("BEST_BET_ROBUST_UNCERTAINTY_RADIUS", _DEFAULT_UNCERTAINTY_RADIUS))
    except (TypeError, ValueError):
        radius = _DEFAULT_UNCERTAINTY_RADIUS
    radius = max(0.0, min(radius, 2.0))
    uncertainty_meta = {
        contract.contract_key: {"radius": radius, "source": "STATIC_FALLBACK", "sample_size": 0}
        for contract in contracts
    }
    if db is not None and contracts:
        try:
            from backend.services.best_bet_uncertainty_service import uncertainty_by_contract
            empirical = uncertainty_by_contract(db, contracts)
            uncertainty_meta = {
                key: {"radius": estimate.radius, "source": estimate.source, "sample_size": estimate.sample_size}
                for key, estimate in empirical.items()
            }
        except Exception:
            # Shadow collection must remain available even when legacy evidence
            # contains malformed historical payloads.
            pass
    uncertainty = {key: item["radius"] for key, item in uncertainty_meta.items()}
    _, scored = evaluate_candidates(contracts, uncertainty_by_key=uncertainty)
    payload = []
    for contract, score in scored:
        market_item = markets.get(contract.market) or {}
        observed_at = market_item.get("quote_observed_at")
        fair_odds = _fair_odds(contract)
        payload.append({
            "market": contract.market,
            "selection": contract.selection,
            "contract_key": contract.contract_key,
            "odds": contract.odds,
            "line": contract.line,
            "quote_source": contract.quote_source,
            "quote_observed_at": observed_at,
            "market_candidate_id": _market_candidate_id(contract, observed_at),
            "economics_status": AVAILABLE,
            "settlement_contract": {
                "probabilities": list(contract.probabilities),
                "profit_by_outcome": list(contract.profit_by_outcome),
            },
            "model_probability": contract.probabilities[0],
            "uncertainty_radius": score.uncertainty_radius,
            "uncertainty_source": uncertainty_meta[contract.contract_key]["source"],
            "uncertainty_sample_size": uncertainty_meta[contract.contract_key]["sample_size"],
            "implied_probability": score.implied_probability,
            "expected_value": score.expected_value,
            "robust_expected_value": score.robust_expected_value,
            "fair_odds": fair_odds,
            "price_edge": ((contract.odds / fair_odds) - 1.0) if fair_odds else None,
            "eligible": score.eligible,
            "reasons": list(score.reasons),
        })
    best = max(
        (row for row in payload if row["eligible"]),
        key=lambda row: (row["robust_expected_value"], row["expected_value"]),
        default=None,
    )
    return {
        "selector_arm": configured_selector_arm(),
        "policy_version": POLICY_VERSION,
        "selection_status": "SHADOW_PICK" if best else "NO_BET",
        "best": best,
        "candidates": payload,
        "unsupported_markets": unsupported,
        "observability": {
            "candidate_count_total": sum(
                1 for market in ("1x2", "over_under", "asian_handicap", "btts", "eu_handicap", "double_chance")
                if isinstance(markets.get(market), dict)
            ),
            "economics_available_count": sum(
                item.get("economics_status") == AVAILABLE
                for item in markets.values() if isinstance(item, dict)
            ),
            "missing_exact_quote_count": sum(
                item.get("economics_status") == "UNAVAILABLE_MISSING_EXACT_QUOTE"
                for item in markets.values() if isinstance(item, dict)
            ),
            "stale_quote_count": sum(
                item.get("economics_status") == "UNAVAILABLE_STALE_QUOTE"
                for item in markets.values() if isinstance(item, dict)
            ),
            "invalid_quote_count": sum(
                item.get("economics_status") == "UNAVAILABLE_INVALID_QUOTE"
                for item in markets.values() if isinstance(item, dict)
            ),
            "ranking_candidate_count": len(payload),
            "best_bet_candidate_id": best.get("contract_key") if best else None,
        },
    }


def apply_configured_selector(result: dict, market_odds: dict | None, *, db=None) -> dict | None:
    """Apply robust-EV to the public Best Bet only when its arm is production.

    A robust no-bet intentionally clears a legacy pick.  This is not a fallback
    failure: abstention is the selector's economic decision.
    """
    if result.get('_best_bet_context') is not None:
        diagnostic = build_economic_shadow(result, market_odds, db=db)
        result['best_bet_observability'] = dict(diagnostic['observability'])
        result['best_bet_coverage'] = dict(diagnostic['coverage'])
        result['best_bet_policy_version'] = diagnostic['policy_version']
        # The final DeepSeek selector publishes its validated candidate. Keep
        # individual analysis picks intact, even when Best Bet chooses another line.
        result['best_bet'] = None
        result['best_bet_suppressed'] = None if diagnostic['best'] else {
            'candidate':None,'blocking_reason_codes':['NO_POSITIVE_NET_EV_CONTRACT'],
            'policy_version':diagnostic['policy_version'],
        }
        return diagnostic
    arm = configured_selector_arm()
    if arm != "robust_ev_production":
        return None
    diagnostic = build_economic_shadow(result, market_odds, db=db)
    for row in diagnostic.get("candidates") or []:
        market_result = result.get(row["market"])
        if not isinstance(market_result, dict):
            continue
        market_result.update({
            "economics_status": AVAILABLE,
            "analysis_candidate": False,
            "best_bet_eligible": not bool(market_result.get("gated")),
            "market_candidate_id": row["market_candidate_id"],
            "python_fair_odds": row["fair_odds"],
            "python_expected_return": row["expected_value"],
            "python_price_edge": row["price_edge"],
            "robust_ev": row["robust_expected_value"],
        })
    observability = result.setdefault("best_bet_observability", {})
    observability.update(diagnostic.get("observability") or {})
    best = diagnostic.get("best")
    if best is None:
        result["best_bet"] = None
        result["best_bet_suppressed"] = {
            "candidate": None,
            "blocking_reason_codes": ["ROBUST_EV_NO_EXECUTABLE_POSITIVE_CONTRACT"],
            "selector_arm": arm,
        }
        return diagnostic
    market_result = result.get(best["market"]) or {}
    result["best_bet"] = {
        "market": best["market"],
        "selection": best["selection"],
        # Kept for existing UI compatibility; economic selection itself is
        # governed by robust EV, not this recommendation confidence.
        "confidence": market_result.get("confidence"),
        "edge": market_result.get("edge"),
        "model_probability": best["model_probability"],
        "implied_probability": best["implied_probability"],
        "expected_value": best["expected_value"],
        "robust_expected_value": best["robust_expected_value"],
        "uncertainty_radius": best["uncertainty_radius"],
        "uncertainty_source": best["uncertainty_source"],
        "entry_odds": best["odds"],
        "quote_source": best["quote_source"],
        "quote_observed_at": best["quote_observed_at"],
        "market_candidate_id": best["market_candidate_id"],
        "selector_arm": arm,
        "reasoning": (
            f"Robust EV: {best['selection']} @ {best['odds']:.3f}; "
            f"EV={best['expected_value']:+.3f}u, robust={best['robust_expected_value']:+.3f}u "
            f"({best['uncertainty_source']}, n={best['uncertainty_sample_size']})"
        ),
    }
    result["best_bet_suppressed"] = None
    observability["best_bet_candidate_id"] = best["market_candidate_id"]
    summary = result.get("summary")
    if isinstance(summary, dict):
        summary["key_insight"] = result["best_bet"]["reasoning"]
    return diagnostic


def _snapshot_from_candidate(*, match, candidate: dict | None, selector_arm: str, policy_version: str,
                             selection_status: str, legacy_payload: dict) -> BestBetDecisionSnapshot:
    candidate = candidate or {}
    return BestBetDecisionSnapshot(
        match_id=match.id,
        decision_id=str(uuid.uuid4()),
        selector_arm=selector_arm,
        policy_version=policy_version,
        kickoff_at=match.match_date,
        selection_status=selection_status,
        active_contract_key=candidate.get("contract_key"),
        active_market=candidate.get("market"),
        active_selection=candidate.get("selection"),
        active_line=candidate.get("line"),
        active_odds=candidate.get("odds"),
        quote_source=candidate.get("quote_source"),
        model_probability=candidate.get("model_probability"),
        calibrated_probability=None,
        robust_probability=None,
        implied_probability=candidate.get("implied_probability"),
        expected_value=candidate.get("expected_value"),
        robust_expected_value=candidate.get("robust_expected_value"),
        candidate_payload=legacy_payload,
        legacy_candidate_payload={"best_bet": legacy_payload.get("legacy_best_bet")},
    )


def _legacy_candidate(diagnostic: dict, result: dict, legacy_best_bet: dict | None) -> dict | None:
    if not legacy_best_bet:
        return None
    candidates = diagnostic["candidates"]
    direct = next(
        (item for item in candidates if item["market"] == legacy_best_bet.get("market")
         and item["selection"] == legacy_best_bet.get("selection")),
        None,
    )
    if direct or legacy_best_bet.get("market") != "eu_handicap":
        return direct
    eu = result.get("eu_handicap") or {}
    try:
        side, line = str(eu["side"]), float(eu["line"])
    except (KeyError, TypeError, ValueError):
        return None
    key = ("dc:1x" if side == "Home" else "dc:x2") if line == 1.0 else (
        f"1x2:{side.lower()}" if line == 0.0 else f"ah:{side.lower()}:{-(abs(line) + 0.5):+.2f}"
    )
    equivalent = next((item for item in candidates if item["contract_key"] == key), None)
    if equivalent is None:
        return None
    return {**equivalent, "market": "eu_handicap", "selection": legacy_best_bet.get("selection")}


def capture_economic_shadow(db, *, match, result: dict, market_odds: dict | None,
                            legacy_best_bet: dict | None = None) -> BestBetDecisionSnapshot:
    diagnostic = build_economic_shadow(result, market_odds, db=db)
    deepseek_meta = result.get("deepseek_best_bet") or {}
    deepseek_id = deepseek_meta.get("selected_candidate_id") if deepseek_meta.get("validated") else None
    best = next(
        (row for row in diagnostic.get("candidates") or []
         if row.get("market_candidate_id") == deepseek_id),
        None,
    )
    if best is None and "deepseek_best_bet" not in result:
        best = diagnostic.get("best") or {}
    best = best or {}
    if result.get('_best_bet_context') is None:
        legacy_best_bet = legacy_best_bet or (
            result.get("best_bet") if isinstance(result.get("best_bet"), dict) else None
        )
    legacy_candidate = _legacy_candidate(diagnostic, result, legacy_best_bet)
    payload = {
        "candidates": diagnostic["candidates"],
        "unsupported_markets": diagnostic["unsupported_markets"],
        "uncertainty_policy": ('fixed_ranking_diagnostic_v1' if result.get('_best_bet_context') is not None
                               else "empirical_settled_q90_with_static_fallback_v1"),
        "legacy_best_bet": legacy_best_bet,
        "coverage": diagnostic.get('coverage'),
        "input_context": diagnostic.get('input_context'),
        "policy_version": diagnostic.get('policy_version'),
        "ah_candidate_contract_version": diagnostic.get('ah_candidate_contract_version'),
        "final_selection": result.get('deepseek_best_bet'),
    }
    active_arm = configured_selector_arm()
    robust_arm = "deepseek" if deepseek_id else (
        "robust_ev_production" if active_arm == "robust_ev_production" else "robust_ev_shadow"
    )
    robust_status = (
        "PRODUCTION_PICK" if best and robust_arm in {"deepseek", "robust_ev_production"}
        else "NO_BET" if "deepseek_best_bet" in result
        else diagnostic["selection_status"]
    )
    snapshot = _snapshot_from_candidate(
        match=match, candidate=best, selector_arm=robust_arm,
        policy_version=diagnostic.get('policy_version', POLICY_VERSION), selection_status=robust_status, legacy_payload=payload,
    )
    db.add(snapshot)
    legacy_snapshot = _snapshot_from_candidate(
        match=match, candidate=legacy_candidate, selector_arm="legacy",
        policy_version="legacy_point_in_time_v1",
        selection_status="LEGACY_PICK" if legacy_candidate else "NO_EXECUTABLE_LEGACY_CONTRACT",
        legacy_payload=payload,
    )
    db.add(legacy_snapshot)
    return snapshot
