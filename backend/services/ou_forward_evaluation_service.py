"""Forward-only exact-line O/U evidence capture and settlement.

This module never feeds market selection.  It records the executable 1xBet
quote selected at prediction time, the matching closing quote, and the final
Asian-total settlement so ROI/CLV can be evaluated without retrospective odds.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from backend.models.database import Match, OuForwardEvaluation, Prediction
from backend.core.best_bet_surface import bb_surface_debug
from backend.core.timeframes import utc_naive, wib_naive_to_utc_naive
from backend.core.ou_evidence import entry_status, close_status, TIME_POLICY_VERSION
from backend.core.ou_probability import probability, settlement, PROBABILITY_POLICY_VERSION


BOOKMAKER = "1xBet"
CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)
DEFAULT_SELECTOR_ARM = "production_canonical_v1"
EVIDENCE_ELIGIBLE = "ELIGIBLE"
EVIDENCE_INELIGIBLE = "INELIGIBLE"


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


_as_datetime = utc_naive


def _exact_totals_quote(summary: dict[str, Any] | None, line: float, direction: str) -> dict[str, Any] | None:
    """Return only an executable quote for this exact selected line/direction."""
    for item in (summary or {}).get("totals_lines") or []:
        item_line = _as_float(item.get("line"))
        if item_line is None or abs(item_line - line) >= 0.01:
            continue
        odds = _as_float(item.get("over" if direction == "Over" else "under"))
        implied = _as_float(item.get("implied_over" if direction == "Over" else "implied_under"))
        if odds is not None and odds > 1.0 and implied is not None and 0.0 < implied < 1.0:
            return {
                "odds": odds,
                "devig_implied": implied,
                "line": item_line,
                "snapshot_at": _as_datetime(item.get("fetched_at")),
                "market_state": str(item.get("market_state") or "UNKNOWN").upper(),
            }
    return None


def _exact_model_probability(result: dict[str, Any], line: float, direction: str) -> float | None:
    try:
        return probability((result.get("poisson_probs") or {}).get("total_distribution"), direction, line)
    except (ValueError, TypeError):
        return None


def capture_entry_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    selector_arm: str = DEFAULT_SELECTOR_ARM,
    captured_at: datetime | None = None,
) -> OuForwardEvaluation | None:
    """Freeze the selected exact O/U quote at prediction time.

    A row is retained even when the quote is unavailable or post-kickoff.  That
    makes missing evidence visible rather than silently dropping opportunities.
    """
    selected = result.get("over_under") or {}
    direction = str(selected.get("prediction") or "")
    line = _as_float(selected.get("line"))
    if direction not in {"Over", "Under"} or line is None:
        return None
    now = utc_naive(captured_at or datetime.utcnow())
    prediction = (
        db.query(Prediction)
        .filter(Prediction.match_id == match.id, Prediction.prediction_type == "over_under")
        .order_by(Prediction.id.desc())
        .first()
    )
    quote = _exact_totals_quote(market_odds, line, direction)
    snapshot_at = (quote or {}).get("snapshot_at")
    status = entry_status(match.match_date, snapshot_at, now, (quote or {}).get("market_state")) if quote else "MISSING_EXACT_QUOTE"
    debug: dict[str, Any] = {"quote_source": "exact_totals_ladder", "captured_at": now.isoformat(),
                             "market_state": (quote or {}).get("market_state", "UNKNOWN"), "time_policy_version": TIME_POLICY_VERSION,
                             # `model_edge` (kolom) memuat edge TEREDAM. `edge_raw` adalah
                             # angka sebelum peredam keyakinan (Cross-6 ×0,7,
                             # DCI-OverPenalty ×0,6), jadi pasangan ini memisahkan "model
                             # melihat value" dari "aturan keyakinan menekan angkanya" —
                             # pemisahan yang mustahil tanpa merekamnya.
                             "edge_raw": selected.get("edge_raw"),
                             "edge_dampeners": list(selected.get("edge_dampeners") or []),
                             **bb_surface_debug(result, "over_under")}
    evidence_status = EVIDENCE_ELIGIBLE if status == "VALID" else EVIDENCE_INELIGIBLE
    # Every state is idempotent. A later transition (e.g. missing → valid) is
    # still recorded because it has a different entry_status, while repeated
    # refreshes cannot manufacture duplicate evidence or diagnostics.
    existing_query = db.query(OuForwardEvaluation).filter(
        OuForwardEvaluation.match_id == match.id,
        OuForwardEvaluation.selector_arm == selector_arm,
        OuForwardEvaluation.entry_status == status,
    )
    if status == "VALID":
        existing_query = existing_query.filter(
            OuForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        )
    existing = existing_query.order_by(OuForwardEvaluation.id).first()
    if existing is not None:
        return existing
    row = OuForwardEvaluation(
        prediction_id=prediction.id if prediction else None,
        match_id=match.id,
        bookmaker=BOOKMAKER,
        selector_arm=selector_arm,
        evidence_status=evidence_status,
        direction=direction,
        line=line,
        model_probability=_exact_model_probability(result, line, direction),
        probability_policy_version=PROBABILITY_POLICY_VERSION,
        time_policy_version=TIME_POLICY_VERSION,
        replay_snapshot_id=result.get("ou_replay_snapshot_id"),
        settlement_probabilities=(settlement(result["poisson_probs"]["total_distribution"], direction, line)
                                  if _exact_model_probability(result, line, direction) is not None else None),
        model_edge=_as_float(selected.get("edge")),
        confidence=_as_float(selected.get("confidence")),
        is_gated=bool(selected.get("gated")),
        entry_odds=quote["odds"] if quote and status == "VALID" else None,
        entry_devig_implied_prob=quote["devig_implied"] if quote and status == "VALID" else None,
        entry_snapshot_at=snapshot_at,
        entry_status=status,
        entry_debug_json=debug,
    )
    db.add(row)
    db.commit()
    return row


def capture_closing_snapshots(
    db: Session,
    *,
    match: Match,
    closing_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> dict[str, int]:
    """Attach only matching exact-line closing quotes to pending forward rows."""
    now = utc_naive(captured_at or datetime.utcnow())
    rows = db.query(OuForwardEvaluation).filter(
        OuForwardEvaluation.match_id == match.id,
        OuForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        OuForwardEvaluation.entry_status == "VALID",
        OuForwardEvaluation.closing_status == "PENDING",
    ).all()
    kickoff_at = wib_naive_to_utc_naive(match.match_date) if match.match_date else None
    stats = {
        "updated": 0,
        "valid": 0,
        "retry_pending": 0,
        "missing_exact_quote": 0,
        "outside_window": 0,
    }
    for row in rows:
        quote = _exact_totals_quote(closing_odds, float(row.line), row.direction)
        snapshot_at = quote.get("snapshot_at") if quote else None
        reason = close_status(match.match_date, snapshot_at, now, (quote or {}).get("market_state", "UNKNOWN")) if quote else "MISSING_EXACT_QUOTE"
        row.closing_debug_json = {"quote_source": "exact_totals_ladder", "captured_at": now.isoformat(),
                                  "market_state": (quote or {}).get("market_state", "UNKNOWN"),
                                  "time_policy_version": TIME_POLICY_VERSION, "last_attempt_reason": reason}
        if reason != "VALID" and kickoff_at and now <= kickoff_at + CLOSE_OPEN_AFTER:
            stats["retry_pending"] += 1
        else:
            row.closing_snapshot_at = snapshot_at
            row.closing_status = reason
            row.time_policy_version = TIME_POLICY_VERSION
            if quote:
                row.closing_odds = quote["odds"]
                row.closing_devig_implied_prob = quote["devig_implied"]
            stats["valid" if reason == "VALID" else "missing_exact_quote" if reason == "MISSING_EXACT_QUOTE" else "outside_window"] += 1
        stats["updated"] += 1
    if rows:
        db.commit()
    return stats


def _asian_total_result(total: int, line: float, direction: str) -> tuple[str, float]:
    """Asian O/U settlement and 1u profit multiplier before odds."""
    def _single(value: float) -> float:
        signed = total - value if direction == "Over" else value - total
        return 1.0 if signed > 0 else -1.0 if signed < 0 else 0.0

    quarter = abs(round(line * 4) % 2) == 1
    result = (_single(line - 0.25) + _single(line + 0.25)) / 2 if quarter else _single(line)
    return {
        1.0: ("WIN", 1.0), 0.5: ("HALF_WIN", 0.5), 0.0: ("PUSH", 0.0),
        -0.5: ("HALF_LOSS", -0.5), -1.0: ("LOSS", -1.0),
    }[result]


def settle_finished_evaluations(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Settle finished exact-line rows; no odds retrieval and no selector writes."""
    query = db.query(OuForwardEvaluation, Match).join(Match, Match.id == OuForwardEvaluation.match_id).filter(
        OuForwardEvaluation.evidence_status == EVIDENCE_ELIGIBLE,
        OuForwardEvaluation.settlement_status == "PENDING",
        Match.status == "finished", Match.home_score.isnot(None), Match.away_score.isnot(None),
    ).order_by(OuForwardEvaluation.id)
    if limit:
        query = query.limit(limit)
    settled = 0
    for row, match in query.all():
        result, multiplier = _asian_total_result(int(match.home_score) + int(match.away_score), float(row.line), row.direction)
        row.actual_home_score = int(match.home_score)
        row.actual_away_score = int(match.away_score)
        row.settlement_result = result
        row.profit_units = (
            (float(row.entry_odds) - 1.0) * multiplier if multiplier > 0 else multiplier
        ) if row.entry_odds and row.entry_odds > 1.0 else None
        row.settlement_status = "SETTLED"
        row.settled_at = datetime.utcnow()
        settled += 1
    if settled:
        db.commit()
    return {"settled": settled}


def block_execution(result, reason):
    """Fail closed without offering a legacy O/U Best Bet fallback.

    `reason` dipakai apa adanya sebagai `execution_status` — konvensi yang sama
    dengan AH (`MISSING_ALLOWED_EXACT_QUOTE`) dan O/U non-kanonik
    (`INVALID_CANONICAL_OU_DISTRIBUTION`). Sebelumnya semua sebab ditulis sebagai
    satu string tetap `UNAVAILABLE_OU_INTEGRITY`, sehingga dari baris DB tak bisa
    dibedakan: kuotasi hilang, quote pra-kickoff, anchor, atau snapshot replay yang
    gagal — audit 2026-10-14 kehilangan sebabnya persis karena ini.
    """
    item = result.get('over_under')
    if not isinstance(item, dict):
        return
    item.update(gated=True, gate_reason=reason, best_bet_eligible=False, bb_excluded=True, confidence=.52, raw_confidence=.52,
                economics_status=reason, execution_status=reason)
    # Alasan juga ditulis ke `reasoning` (kolom yang dipersist ke DB): `execution_status`
    # pada baris prediksi bisa ditimpa jalur lain, sedangkan `reasoning` dibaca audit.
    marker = f'[GATED: {reason}]'
    reasoning = item.get('reasoning') if isinstance(item.get('reasoning'), str) else ''
    if marker not in reasoning:
        item['reasoning'] = f'{reasoning} {marker}'.strip()
    for key in ('python_expected_return', 'python_fair_odds', 'python_price_edge', 'robust_ev', 'market_candidate_id'):
        item[key] = None
    result['bb_excluded_markets'] = sorted(set(result.get('bb_excluded_markets') or []) | {'over_under'})
    best = result.get('best_bet') or {}
    # Alternative Best Bet contracts have their own quote/probability check at
    # publication. A gate on the separate analysis line must not erase them.
    if best.get('market') == 'over_under' and not best.get('independent_contract'):
        result['best_bet_suppressed'] = {'candidate': result['best_bet'], 'blocking_reason_codes': [reason]}
        result['best_bet'] = None


def enforce_entry_contract(result, match, market_odds, *, captured_at=None):
    item = result.get('over_under') or {}
    try:
        line, direction = float(item['line']), item['prediction']
        p = probability((result.get('poisson_probs') or {}).get('total_distribution'), direction, line)
        # Yang diverifikasi adalah probabilitas KANONIK, bukan `model_probability`:
        # jalur produksi sengaja memasang OU market anchor pada `model_probability`
        # (market_service, "Anchor dipasang DI SINI JUGA") agar `model_pct` sepakat
        # dengan `edge`. Membandingkan angka ter-anchor terhadap distribusi mentah
        # membuat SETIAP pick ter-anchor diblokir palsu — dan karena λ anchor hanya
        # <1 di produksi (OU_MARKET_ANCHOR_LAMBDA=0.5, default modul 1.0), tak ada
        # test yang pernah melihatnya.
        canonical = (item.get('settlement_probabilities') or {}).get('win')
        if canonical is None:
            canonical = item.get('model_probability')
        if canonical is None or not math.isfinite(float(canonical)) or abs(float(canonical) - p) > 1e-12:
            raise ValueError('CANONICAL_OU_PROBABILITY_MISMATCH')
    except (ValueError, TypeError, KeyError):
        block_execution(result, 'INVALID_CANONICAL_OU_PROBABILITY')
        return 'INVALID_CANONICAL_OU_PROBABILITY'
    quote = _exact_totals_quote(market_odds, line, direction)
    status = entry_status(match.match_date, (quote or {}).get('snapshot_at'), captured_at or datetime.utcnow(), (quote or {}).get('market_state')) if quote else 'MISSING_EXACT_QUOTE'
    if status != 'VALID':
        block_execution(result, status)
    return status
