"""Versioned positive-net-EV selection from exact frozen bookmaker contracts.

Only displayed, ungated selections can be eligible. Data, quote and settlement
validity stay mandatory. Coverage is a reporting target, never an input to eligibility.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os

from backend.core.betting_economics import (
    POLICY_EXCLUDED_MARKETS,
    BettingContract,
    evaluate_contract,
)
from backend.core.ou_evidence import entry_status
from backend.core.ou_probability import settlement, probability
from backend.core.prediction.ah_margin_surface import settlement_probabilities
from backend.core.timeframes import utc_naive, wib_naive_to_utc_naive

POLICY_VERSION = 'displayed_markets_net_ev_v3'
AH_CANDIDATE_CONTRACT_VERSION = 'side_line_v1'
TARGET_COVERAGE = .80
EXECUTION_COST_BUFFER = .005
UNCERTAINTY_RADIUS = .10  # ranking diagnostic only; no retrospective fitting
MIN_ODDS = 1.30  # existing production minimum price
FINAL_SELECTION_RESERVE_S = 30
OUTCOMES = ('win', 'half_win', 'push', 'half_loss', 'loss')


def enabled():
    return os.getenv('BEST_BET_PRODUCTION_POLICY', POLICY_VERSION) == POLICY_VERSION


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _distribution(raw):
    try:
        if any(float(k) != int(k) for k in raw):
            return {}
        values = {int(k): float(v) for k, v in raw.items()}
        if not values or any(not math.isfinite(p) or p < 0 for p in values.values()):
            return {}
        total = sum(values.values())
        if abs(total - 1) > .001:
            return {}
        return {k: p / total for k, p in values.items()}
    except (AttributeError, ValueError, TypeError, OverflowError):
        return {}


def matches_displayed_contract(result, candidate):
    """Compare contract identity, including signed handicap and total line."""
    market = candidate.get('market')
    if market not in ('1x2', 'btts', 'over_under', 'asian_handicap', 'eu_handicap', 'double_chance'):
        return False
    item = result.get(market) or {}
    pick = str(item.get('prediction') or '').strip()
    selection = str(candidate.get('selection') or '').strip()
    if not selection:
        return False
    if market == 'asian_handicap':
        # Live AH cards expose `side` + `line`, not `prediction`. The latter
        # remains supported for persisted Prediction rows and older callers.
        parts = selection.split()
        selected_line = _number(parts[1]) if len(parts) == 2 else None
        candidate_line = _number(candidate.get('line'))
        if (len(parts) != 2 or parts[0] not in ('Home', 'Away')
                or selected_line is None
                or (candidate.get('line') is not None and candidate_line != selected_line)):
            return False
        if 'side' in item:
            displayed_side = item.get('side')
            displayed_line = _number(item.get('line'))
            if displayed_side not in ('Home', 'Away') or displayed_line is None:
                return False
            if pick:
                displayed_parts = pick.split()
                if (len(displayed_parts) != 2 or displayed_parts[0] != displayed_side
                        or _number(displayed_parts[1]) != displayed_line):
                    return False
        else:
            displayed_parts = pick.split()
            if len(displayed_parts) != 2:
                return False
            displayed_side = displayed_parts[0]
            displayed_line = _number(displayed_parts[1])
            if (item.get('line') is not None and _number(item.get('line')) != displayed_line):
                return False
        return displayed_side == parts[0] and displayed_line == selected_line
    if not pick:
        return False
    if market in ('over_under', 'eu_handicap'):
        def contract(value, line):
            parts = value.split()
            return (parts[0], _number(parts[1]) if len(parts) == 2 else _number(line)) if parts else (None, None)
        displayed = contract(pick, item.get('line'))
        selected = contract(selection, candidate.get('line'))
        return displayed[1] is not None and displayed == selected
    return pick == selection


def displayed_contract_allowed(result, candidate):
    item = result.get(candidate.get('market')) or {}
    return matches_displayed_contract(result, candidate) and not (item.get('gated') or item.get('is_gated'))


def build_candidates(result, market_odds, context):
    """Pure evaluation of a frozen input and quote set, including rejected EVs."""
    market_odds = market_odds or {}
    captured = utc_naive(context.get('captured_at'))
    try:
        kickoff = datetime.fromisoformat(context['kickoff_wib'])
    except (ValueError, TypeError, KeyError):
        kickoff = None
    input_ok = bool(context.get('input_eligible')) and not context.get('analysis_only')
    input_ok = input_ok and kickoff is not None and captured is not None
    if input_ok:
        input_ok = captured < wib_naive_to_utc_naive(kickoff) - timedelta(minutes=3)
    counts = Counter()
    candidates = {}
    excluded_markets = set(result.get('bb_excluded_markets') or ())
    # Kebijakan tingkat-market dicatat dari pool `result`, bukan dari kontrak yang
    # kebetulan dibangun arm ini: `eu_handicap` memang tak pernah dibangun di sini,
    # tapi pembaca diagnostik harus melihat alasan yang SAMA dengan jalur
    # robust-EV (`POLICY_EXCLUDED_MARKET`), bukan alasan lokal yang berbeda.
    unsupported = {
        market: ['POLICY_EXCLUDED_MARKET']
        for market in POLICY_EXCLUDED_MARKETS
        if result.get(market)
    }
    pd = result.get('poisson_probs') or {}
    totals = _distribution(pd.get('total_distribution'))
    margins = _distribution(pd.get('margin_distribution'))
    p1 = pd.get('p1x2') or {}
    p1 = {k: _number(p1.get(k)) for k in ('home', 'draw', 'away')}
    if all(v is not None and 0 <= v <= 100 for v in p1.values()) and abs(sum(p1.values()) - 100) < .2:
        total = sum(p1.values())
        p1 = {k: v/total for k,v in p1.items()}
    else:
        p1 = {}
    btts = result.get('btts') or {}
    btts_p = _number(btts.get('model_probability'))
    if btts_p is None:
        pct = _number(btts.get('model_pct'))
        btts_p = pct/100 if pct is not None else None
    yes_p = (btts_p if btts.get('prediction') == 'Yes' else 1-btts_p) if (
        btts_p is not None and 0 <= btts_p <= 1 and btts.get('prediction') in ('Yes','No')) else None

    def add(market, selection, side, line, price, probs, observed, source, model_p=None):
        if market in POLICY_EXCLUDED_MARKETS:
            # Kebijakan tingkat-market ditegakkan SEBELUM kontrak dievaluasi, bukan
            # setelah ranking — market ini tak boleh jadi kandidat Best Bet berapa
            # pun EV-nya (`POLICY_EXCLUDED_MARKETS` memuat bukti terukurnya: DC
            # ROI −22,4% di harga nyata, dan "edge tinggi" pada 1x2 praktis label
            # untuk pick kontrarian yang hit-nya 45,7%).
            #
            # Sebelum 2026-09-20 blok ini tidak ada: arm ini membangun keenam
            # market dan hanya menyaring `gated`, sehingga `1x2`/`double_chance`
            # bisa menang Best Bet — terukur 71 best bet `1x2` terbit di Sep 2026
            # (mis. match 49008) padahal kedua lapisan lain di request yang SAMA
            # melaporkannya `economics=POLICY_EXCLUDED best_bet_eligible=false`.
            #
            # Diletakkan di `add()` karena ia satu-satunya tempat SEMUA market
            # masuk, jadi market baru tak bisa lolos hanya karena lupa disaring.
            # Match-level exclusions are checked below for supported markets.
            counts['POLICY_EXCLUDED_MARKET'] += 1
            unsupported.setdefault(market, ['POLICY_EXCLUDED_MARKET'])
            return
        identity = {'market':market, 'selection':selection, 'line':line}
        if not matches_displayed_contract(result, identity):
            counts['OUTSIDE_DISPLAYED_MARKETS'] += 1
            return
        card_gated = not displayed_contract_allowed(result, identity)
        odds = _number(price)
        if odds is None or odds <= 1 or not probs:
            counts['INVALID_QUOTE_OR_PROBABILITY'] += 1
            return
        # Denominator is decided before price preference and EV selection.
        counts['valid_contracts'] += 1
        if odds < MIN_ODDS:
            counts['MIN_ODDS'] += 1
            return
        key = f'{market}:{side}:{line}'
        payouts = (odds-1, -1.) if len(probs)==2 else (odds-1, .5*(odds-1), 0., -.5, -1.)
        contract = BettingContract(market,selection,key,odds,tuple(probs),payouts,source,line)
        score = evaluate_contract(contract, uncertainty_radius=UNCERTAINTY_RADIUS)
        invalid = [reason for reason in score.reasons if reason != 'ROBUST_EV_BELOW_THRESHOLD']
        if invalid:
            counts['INVALID_CONTRACT'] += 1
            counts['valid_contracts'] -= 1
            return
        net = score.expected_value - EXECUTION_COST_BUFFER
        item = result.get(market) or {}
        match_excluded = market in excluded_markets
        if match_excluded:
            counts['BEST_BET_EXCLUDED_FOR_MATCH'] += 1
        analysis_side = str(item.get('prediction') or '')
        if market == 'over_under':
            matches_analysis = analysis_side == side and _number(item.get('line')) == line
        elif market == 'asian_handicap':
            matches_analysis = matches_displayed_contract(result, identity)
        else:
            matches_analysis = analysis_side == selection
        advisories = [item['gate_reason']] if matches_analysis and item.get('gate_reason') else []
        if score.robust_expected_value < .02:
            advisories.append('UNCERTAINTY_MARGIN_THIN')
        reasons = (
            (['DISPLAYED_MARKET_GATED'] if card_gated else [])
            + (['BEST_BET_EXCLUDED_FOR_MATCH'] if match_excluded else [])
            + ([] if net > 0 else ['NON_POSITIVE_NET_EV'])
        )
        identifier = hashlib.sha256(json.dumps([POLICY_VERSION,key,odds,observed],separators=(',',':')).encode()).hexdigest()
        candidates[key] = {
            'market':market, 'selection':selection, 'side':side, 'line':line,
            'contract_key':key,'market_candidate_id':identifier,'odds':odds,'entry_odds':odds,
            'quote_source':source,'quote_observed_at':observed,'economics_status':'AVAILABLE',
            'model_probability':float(model_p if model_p is not None else probs[0]),
            'confidence':item.get('confidence'), 'confidence_source':'DISPLAYED_MARKET',
            'implied_probability':1/odds,'expected_value':score.expected_value,'net_expected_value':net,
            # Card edge is in percentage points against its analysis reference.
            # EV is unit-stake return against this exact 1xBet execution quote.
            'reference_edge_pp':item.get('edge'),
            'reference_edge_source':item.get('implied_source') or 'analysis_card',
            'execution_quote_odds':odds,
            'execution_expected_value':score.expected_value,
            'execution_net_expected_value':net,
            'robust_expected_value':score.robust_expected_value,'ranking_score':score.robust_expected_value,
            'uncertainty_radius':UNCERTAINTY_RADIUS,'uncertainty_source':'FIXED_RANKING_DIAGNOSTIC',
            'uncertainty_sample_size':0,'fair_odds':None,'price_edge':None,
            'eligible':net > 0 and not card_gated and not match_excluded,'reasons':reasons,
            'preference_advisories':advisories, 'policy_version':POLICY_VERSION,
            'settlement_contract':{'probabilities':list(probs),'profit_by_outcome':list(payouts)},
        }
        from backend.services.best_bet_economics_service import _fair_odds
        fair_odds = _fair_odds(contract)
        candidates[key]['fair_odds'] = fair_odds
        candidates[key]['price_edge'] = odds / fair_odds - 1 if fair_odds else None

    if input_ok and not market_odds.get('quote_stale'):
        # Never revive an older quote when the newest observation is invalid.
        latest = {}
        for quote in market_odds.get('exact_best_bet_quotes') or []:
            if str(quote.get('bookmaker') or '').lower() != '1xbet':
                counts['WRONG_BOOKMAKER'] += 1
                continue
            key = (quote.get('market'), quote.get('line'))
            observed = utc_naive(quote.get('observed_at'))
            if observed is None:
                counts['MISSING_EXACT_TIMESTAMP'] += 1
                continue
            if key not in latest or observed >= utc_naive(latest[key]['observed_at']):
                latest[key] = quote
        for quote in latest.values():
            observed = utc_naive(quote.get('observed_at'))
            status = entry_status(kickoff, observed, captured, str(quote.get('market_state') or 'UNKNOWN').upper())
            from backend.services.odds_service import ODDS_STALE_AFTER_HOURS
            if status != 'VALID' or captured-observed > timedelta(hours=ODDS_STALE_AFTER_HOURS):
                counts[status if status != 'VALID' else 'STALE_QUOTE'] += 1
                continue
            stamp = observed.isoformat()
            market, line = quote.get('market'), _number(quote.get('line'))
            if market in ('totals','spreads'):
                if line is None or abs(line*4-round(line*4))>1e-8:
                    counts['INVALID_LINE'] += 1
                    continue
                dist = totals if market=='totals' else margins
                if not dist:
                    counts['INVALID_DISTRIBUTION'] += 1
                    continue
                for side,price in (('Home',quote.get('home')),('Away',quote.get('away'))):
                    chosen_line = line if market=='totals' or side=='Home' else -line
                    if market=='totals':
                        direction = 'Over' if side=='Home' else 'Under'
                        try:
                            vector=settlement(dist,direction,line)
                            model_p=probability(dist,direction,line)
                        except (ValueError,TypeError):
                            counts['INVALID_DISTRIBUTION'] += 1
                            continue
                        add('over_under',f'{direction} {line:g}',direction,line,price,
                            [vector[k] for k in OUTCOMES],stamp,'exact_ladder',model_p)
                    else:
                        vector=settlement_probabilities(dist,side,chosen_line)
                        add('asian_handicap',f'{side} {chosen_line:+g}',side,chosen_line,price,
                            [vector[k] for k in OUTCOMES],stamp,'exact_ladder')
            elif market=='h2h' and p1:
                for side in ('Home','Draw','Away'):
                    p=p1[side.lower()]
                    add('1x2',side,side,None,quote.get(side.lower()),[p,1-p],stamp,'exact_h2h')
            elif market=='double_chance' and p1:
                for selection,field,p in (('1X','home',p1['home']+p1['draw']),('X2','away',p1['away']+p1['draw']),('12','draw',p1['home']+p1['away'])):
                    add('double_chance',selection,selection,None,quote.get(field),[p,1-p],stamp,'exact_double_chance')
            elif market=='btts' and yes_p is not None:
                for selection,field,p in (('Yes','home',yes_p),('No','away',1-yes_p)):
                    add('btts',selection,selection,None,quote.get(field),[p,1-p],stamp,'exact_btts')
    payload = sorted(candidates.values(),key=lambda c:(c['ranking_score'],c['net_expected_value']),reverse=True)
    best = next((c for c in payload if c['eligible']),None)
    return {'selector_arm':'deepseek','policy_version':POLICY_VERSION,
        'ah_candidate_contract_version':AH_CANDIDATE_CONTRACT_VERSION,
        'selection_status':'CANDIDATE_READY' if best else 'NO_BET',
        'best':best,'candidates':payload,'unsupported_markets':unsupported,
        'coverage':{'target':TARGET_COVERAGE,'input_eligible':bool(input_ok and counts['valid_contracts']),
                    'valid_contracts':counts['valid_contracts'],'eligible_contracts':sum(c['eligible'] for c in payload)},
        'observability':dict(counts),'input_context':dict(context)}


def validate_published(result, market_odds, *, now=None):
    """Revalidate the displayed selection and its quote at the publication boundary."""
    best = result.get('best_bet') or {}
    if best.get('policy_version') != POLICY_VERSION:
        return
    context = dict(result.get('_best_bet_context') or {})
    context['captured_at'] = (now or datetime.now(timezone.utc)).isoformat()
    diagnostic = build_candidates(result,market_odds,context)
    if not any(c['market_candidate_id']==best.get('market_candidate_id') and c['eligible']
               for c in diagnostic['candidates']):
        result['best_bet_suppressed']={'candidate':dict(best),'blocking_reason_codes':['FINAL_CONTRACT_NOT_EXECUTABLE']}
        result['best_bet']=None
        result['best_bet_selection_status']='NO_BET'
        result['deepseek_best_bet']={'validated':False,'reason':'FINAL_CONTRACT_NOT_EXECUTABLE'}
