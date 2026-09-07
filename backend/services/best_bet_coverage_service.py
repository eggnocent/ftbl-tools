"""Coverage and settlement metrics with a denominator fixed before EV ranking."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from sqlalchemy import func, select

from backend.models.database import BestBetDecisionSnapshot, Prediction
from backend.services.best_bet_aggressive_service import POLICY_VERSION, TARGET_COVERAGE, enabled


def coverage_report(db, *, days=21, now=None):
    end = now or datetime.now(timezone.utc).replace(tzinfo=None)
    begin = end-timedelta(days=days)
    first_observations = db.query(
        BestBetDecisionSnapshot.id,
        func.row_number().over(
            partition_by=BestBetDecisionSnapshot.match_id,
            order_by=(BestBetDecisionSnapshot.computed_at, BestBetDecisionSnapshot.id),
        ).label('observation_number'),
    ).filter(BestBetDecisionSnapshot.policy_version == POLICY_VERSION).subquery()
    rows = db.query(BestBetDecisionSnapshot).filter(
        BestBetDecisionSnapshot.policy_version == POLICY_VERSION,
        BestBetDecisionSnapshot.id.in_(select(first_observations.c.id).where(
            first_observations.c.observation_number == 1)),
        BestBetDecisionSnapshot.computed_at >= begin,
        BestBetDecisionSnapshot.computed_at <= end,
    ).order_by(BestBetDecisionSnapshot.computed_at,BestBetDecisionSnapshot.id).all()
    # Repeating a generation until it yields a pick cannot improve this metric.
    cohort = {}
    for row in rows:
        cohort.setdefault(row.match_id,row)
    generated = set(cohort)
    for prediction in db.query(Prediction.match_id,Prediction.feature_snapshot).filter(
        Prediction.prediction_type == '1x2', Prediction.created_at >= begin, Prediction.created_at <= end,
    ):
        try:
            feature = json.loads(prediction.feature_snapshot or '{}')
        except (ValueError,TypeError):
            continue
        if feature.get('best_bet_policy_version') == POLICY_VERSION:
            generated.add(prediction.match_id)
    eligible = [r for r in cohort.values() if ((r.candidate_payload or {}).get('coverage') or {}).get('input_eligible')]
    picked = [r for r in eligible if r.active_market and r.selection_status == 'PRODUCTION_PICK']
    reasons = Counter()
    for row in eligible:
        if row in picked:
            continue
        payload=row.candidate_payload or {}
        final=payload.get('final_selection') or {}
        reason=final.get('reason') or ('NO_POSITIVE_NET_EV_CONTRACT' if not any(c.get('eligible') for c in payload.get('candidates',[])) else 'SELECTOR_UNAVAILABLE')
        reasons[reason]+=1
    settled=[r for r in picked if r.settlement_status=='SETTLED' and r.profit_units is not None]
    return {'policy_version':POLICY_VERSION,'policy_enabled':enabled(),'window_utc':[begin.isoformat(),end.isoformat()],
        'target_coverage':TARGET_COVERAGE,'generated_fixtures':len(generated),
        'input_eligible_fixtures':len(eligible),'excluded_input_fixtures':len(generated)-len(eligible),
        'best_bet_fixtures':len(picked),'coverage':len(picked)/len(eligible) if eligible else None,
        'overall_coverage':len(picked)/len(generated) if generated else None,
        'target_met':len(picked)/len(eligible)>=TARGET_COVERAGE if eligible else None,
        'no_bet_reasons':dict(reasons),'settled_picks':len(settled),
        'profit_units':sum(r.profit_units for r in settled),
        'roi':sum(r.profit_units for r in settled)/len(settled) if settled else None,
        'cohort_rule':'first policy observation per fixture; input eligibility precedes price preference and EV',
        'interpretation':'Coverage is not accuracy or profitability; no forced picks or automatic threshold tuning.'}
