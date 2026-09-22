"""Settlement for immutable robust-EV Best Bet decision snapshots."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN, settle_ah
from backend.core.ah_quote import resolve_ah_quote
from backend.core.eu_quote import resolve_eu_quote
from backend.core.totals_quote import resolve_totals_quote
from backend.models.database import BestBetDecisionSnapshot, Match


def _profit(odds: float, outcome: str) -> float:
    return {
        WIN: odds - 1.0,
        HALF_WIN: 0.5 * (odds - 1.0),
        PUSH: 0.0,
        HALF_LOSS: -0.5,
        LOSS: -1.0,
    }[outcome]


def _settle(row: BestBetDecisionSnapshot, home: int, away: int) -> tuple[str, float] | None:
    market = row.active_market
    selection = str(row.active_selection or "")
    odds = float(row.active_odds or 0.0)
    if odds <= 1.0:
        return None
    if market == "asian_handicap":
        try:
            side, raw_line = selection.split(maxsplit=1)
            settled = settle_ah(side, float(raw_line), home, away)
        except (TypeError, ValueError):
            return None
        return (settled.outcome, _profit(odds, settled.outcome)) if settled else None
    if market == "over_under":
        try:
            direction, raw_line = selection.split(maxsplit=1)
            line = float(raw_line)
        except (TypeError, ValueError):
            return None
        total = home + away
        def leg(value: float) -> float:
            delta = total - value if direction == "Over" else value - total
            return 1.0 if delta > 0 else -1.0 if delta < 0 else 0.0
        result = (leg(line - 0.25) + leg(line + 0.25)) / 2 if abs(round(line * 4) % 2) == 1 else leg(line)
        outcome = {1.0: WIN, 0.5: HALF_WIN, 0.0: PUSH, -0.5: HALF_LOSS, -1.0: LOSS}.get(result)
        return (outcome, _profit(odds, outcome)) if outcome else None
    if market == "eu_handicap":
        try:
            side, raw_line = selection.split(maxsplit=1)
            line = float(raw_line)
        except (TypeError, ValueError):
            return None
        margin = home - away if side == "Home" else away - home
        outcome = WIN if margin + line > 0 else LOSS
        return outcome, _profit(odds, outcome)
    if market == "btts":
        yes = home > 0 and away > 0
        outcome = WIN if (yes == (selection == "Yes")) else LOSS
        return outcome, _profit(odds, outcome)
    if market == "double_chance":
        won = {"1X": home >= away, "X2": away >= home, "12": home != away}.get(selection)
        if won is None:
            return None
        outcome = WIN if won else LOSS
        return outcome, _profit(odds, outcome)
    if market == "1x2":
        actual = "Home" if home > away else "Away" if away > home else "Draw"
        outcome = WIN if selection == actual else LOSS
        return outcome, _profit(odds, outcome)
    return None


def settle_finished_best_bet_snapshots(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Settle only frozen shadow picks; no selector or odds writes occur here."""
    query = (
        db.query(BestBetDecisionSnapshot, Match)
        .join(Match, Match.id == BestBetDecisionSnapshot.match_id)
        .filter(
            BestBetDecisionSnapshot.selector_arm.in_(("deepseek", "robust_ev_shadow", "robust_ev_production", "legacy")),
            BestBetDecisionSnapshot.selection_status.in_(("SHADOW_PICK", "PRODUCTION_PICK", "LEGACY_PICK")),
            BestBetDecisionSnapshot.active_odds > 1.0,
            BestBetDecisionSnapshot.settlement_status == "PENDING",
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
        )
        .order_by(BestBetDecisionSnapshot.id)
    )
    if limit:
        query = query.limit(limit)
    stats = {"settled": 0, "unsettleable": 0}
    for row, match in query.all():
        settled = _settle(row, int(match.home_score), int(match.away_score))
        if settled is None:
            row.settlement_status = "UNSETTLEABLE_CONTRACT"
            stats["unsettleable"] += 1
            continue
        row.settlement_status = "SETTLED"
        row.profit_units = settled[1]
        row.evaluated_at = datetime.utcnow()
        stats["settled"] += 1
    if stats["settled"] or stats["unsettleable"]:
        db.commit()
    return stats


def _close_odds(row: BestBetDecisionSnapshot, closing_odds: dict) -> float | None:
    market = row.active_market
    selection = str(row.active_selection or "")
    try:
        if market == "over_under":
            direction, raw_line = selection.split(maxsplit=1)
            quote = resolve_totals_quote(float(raw_line), direction, closing_odds.get("totals"), closing_odds.get("totals_lines"))
            return float(quote["raw_odds"]) if quote.get("executable") else None
        if market == "asian_handicap":
            side, raw_line = selection.split(maxsplit=1)
            quote = resolve_ah_quote(side, raw_line, closing_odds.get("spreads"), closing_odds.get("spreads_lines"))
            return float(quote["raw_odds"]) if quote.get("executable") else None
        if market == "eu_handicap":
            side, raw_line = selection.split(maxsplit=1)
            line = float(raw_line)
            level = -1 if line == 1.0 else 0 if line == 0.0 else int(abs(line))
            quote = resolve_eu_quote(side, level, closing_odds)
            return float(quote["raw_odds"]) if quote.get("executable") else None
        if market == "btts":
            value = (closing_odds.get("btts") or {}).get("home_odds" if selection == "Yes" else "away_odds")
        elif market == "double_chance":
            value = (closing_odds.get("double_chance") or {}).get(selection)
        elif market == "1x2":
            value = (closing_odds.get("h2h") or {}).get({"Home": "home", "Draw": "draw", "Away": "away"}.get(selection, ""))
        else:
            return None
        value = float(value)
        return value if value > 1.0 else None
    except (AttributeError, TypeError, ValueError):
        return None


def capture_closing_snapshots(db: Session, *, match: Match, closing_odds: dict | None) -> dict[str, int]:
    """Attach exact same-contract closing odds to pending robust-EV shadows.

    ``clv`` is raw implied-probability movement here.  It is deliberately
    labelled and stored separately from market-specific de-vig CLV until every
    contract has a full opposite-side quote at both timestamps.
    """
    rows = db.query(BestBetDecisionSnapshot).filter(
        BestBetDecisionSnapshot.match_id == match.id,
        BestBetDecisionSnapshot.selector_arm.in_(("deepseek", "robust_ev_shadow", "robust_ev_production", "legacy")),
        BestBetDecisionSnapshot.selection_status.in_(("SHADOW_PICK", "PRODUCTION_PICK", "LEGACY_PICK")),
        BestBetDecisionSnapshot.active_odds > 1.0,
        BestBetDecisionSnapshot.closing_odds.is_(None),
    ).all()
    stats = {"updated": 0, "missing_exact_quote": 0}
    for row in rows:
        close = _close_odds(row, closing_odds or {})
        if close is None:
            stats["missing_exact_quote"] += 1
            continue
        row.closing_odds = close
        row.clv = round((1.0 / close) - (1.0 / float(row.active_odds)), 6)
        stats["updated"] += 1
    if stats["updated"]:
        db.commit()
    return stats


def _binary_brier(profit, odds, model_probability) -> float | None:
    """(p − y)² untuk hasil biner: win → y=1, loss → y=0.

    `None` bila hasilnya push atau half-win/half-loss (label binernya tak sah),
    atau bila harga/probabilitasnya tak tersedia. Sengaja memakai probabilitas
    MODEL mentah (`model_probability`), bukan turunan ter-kalibrasi, supaya angka
    ini mengukur kalibrasi model apa adanya.
    """
    if profit is None or odds is None or model_probability is None:
        return None
    o, p, pr = float(odds), float(model_probability), float(profit)
    if not o > 1.0 or not 0.0 <= p <= 1.0:
        return None
    if abs(pr) < 1e-9:
        return None
    if abs(pr - (o - 1.0)) < 1e-9:
        return (p - 1.0) ** 2
    if abs(pr + 1.0) < 1e-9:
        return p ** 2
    return None


def evaluate_promotion_evidence(db) -> dict:
    """Return the frozen paired evidence and current promotion-gate outcome."""
    from backend.core.best_bet_forward_metrics import promotion_gate, summarize

    rows = db.query(BestBetDecisionSnapshot).filter(
        BestBetDecisionSnapshot.selector_arm.in_(("deepseek", "robust_ev_shadow", "robust_ev_production", "legacy")),
    ).all()
    groups = {"robust_ev": [], "legacy": []}
    legacy_unexecutable_count = 0
    for row in rows:
        # Historical rows are immutable.  If an old snapshot says it picked a
        # Best Bet but lacks executable odds, leave it legacy—not evidence for
        # either selector's ROI/effectiveness denominator.
        if row.active_odds is None or float(row.active_odds) <= 1.0:
            legacy_unexecutable_count += 1
            continue
        arm = "legacy" if row.selector_arm == "legacy" else "robust_ev"
        groups[arm].append({
            "profit_units": row.profit_units,
            "active_odds": row.active_odds,
            "clv": row.clv,
            # Bukti kalibrasi dihitung dari probabilitas MODEL mentah + hasil biner;
            # push/half tak punya label biner sehingga dikeluarkan (bukan diisi 0),
            # dan jumlah pasangan yang sah diteruskan sebagai `calibration_picks`
            # supaya gate bisa menolak Brier dari sampel yang terlalu tipis.
            "brier": _binary_brier(row.profit_units, row.active_odds, row.model_probability),
            # Pembanding yang sebenarnya: Brier PASAR dari `implied_probability`, di
            # pick yang sama. Gate mensyaratkan model mengalahkan harga, bukan hanya
            # mengalahkan arm lama.
            "market_brier": _binary_brier(row.profit_units, row.active_odds, row.implied_probability),
        })
    robust = summarize(groups["robust_ev"])
    legacy = summarize(groups["legacy"])
    decision = promotion_gate(robust, legacy)
    def as_dict(summary):
        return {
            "eligible_matches": summary.eligible_matches,
            "settled_picks": summary.settled_picks,
            "coverage": summary.coverage,
            "roi": summary.roi,
            "mean_clv": summary.mean_clv,
            "brier": summary.brier,
            "market_brier": summary.market_brier,
            "brier_delta_ci_low": summary.brier_delta_ci_low,
            "calibration_picks": summary.calibration_picks,
            "execution_rate": summary.execution_rate,
        }
    return {
        "robust_ev": as_dict(robust),
        "legacy": as_dict(legacy),
        "promotion_eligible": decision.eligible,
        "promotion_blockers": list(decision.reasons),
        "legacy_unexecutable_excluded_count": legacy_unexecutable_count,
        "note": "CLV is raw implied-price movement until universal de-vig coverage exists.",
    }
