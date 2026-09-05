"""Freeze and evaluate a 21-day O/U experiment; fixed thresholds, no retrospective tuning."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
import hashlib
from pathlib import Path
import random

from backend.core.timeframes import WIB, utc_naive
from backend.core.ou_evidence import entry_status, close_status, TIME_POLICY_VERSION
from backend.core.ou_probability import PROBABILITY_POLICY_VERSION, probability
from backend.models.database import Match, OuReplaySnapshot, OuForwardEvaluation, SessionLocal
from backend.services.ou_replay_service import identity, digest
from backend.services.ou_forward_evaluation_service import _exact_totals_quote, _asian_total_result
from backend.tools.audit_ou_replay import write_report

SEED = 20260905
ROUNDS = 10000
STRATA = ('Over 2.5', 'Under 2.5', 'Over 3.5', 'Under 3.5')


def evaluation_code_hash():
    files = (Path(__file__), Path(__file__).with_name("audit_ou_replay.py"))
    return digest({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files})


def start(path, now=None):
    if path.exists():
        return json.loads(path.read_text())
    released = (now or datetime.now(timezone.utc)).astimezone(WIB)
    begin = (released + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    manifest = {'experiment': 'ou_canonical_21d_v1', 'release_completed_at': released.isoformat(),
                'start_wib': begin.isoformat(), 'end_exclusive_wib': (begin + timedelta(days=21)).isoformat(),
                'time_policy_version': TIME_POLICY_VERSION, 'probability_policy_version': PROBABILITY_POLICY_VERSION,
                'versions': identity(), 'evaluation_code_hash': evaluation_code_hash(), 'bootstrap_seed': SEED, 'bootstrap_rounds': ROUNDS,
                'primary': 'paired Brier Over 2.5 (canonical minus legacy; canonical minus market)',
                'min_unique_fixtures': 300, 'min_per_stratum': 50, 'strata': list(STRATA),
                'inclusion': 'earliest snapshot captured in window; kickoff in window; exact prematch quote; pending scores remain pending',
                'threshold_policy': 'frozen; no tuning or automatic extension', 'cohort_rule': 'all fixtures with a production selector snapshot; one earliest snapshot per fixture'}
    manifest['manifest_hash'] = digest(manifest)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x') as handle:
        json.dump(manifest, handle, indent=2)
    return manifest


def paired_ci(rows, key, *, day_blocks=False):
    rows = [r for r in rows if r.get(key) is not None]
    if not rows:
        return None
    rng = random.Random(SEED)
    groups = defaultdict(list)
    for row in rows:
        groups[row['day'] if day_blocks else row['match_id']].append(row[key])
    blocks = list(groups.values())
    means = []
    for _ in range(ROUNDS):
        sample = [x for _ in blocks for x in rng.choice(blocks)]
        means.append(sum(sample)/len(sample))
    means.sort()
    return {'mean': sum(r[key] for r in rows)/len(rows), 'ci95': [means[249], means[9749]], 'n': len(rows), 'blocks': len(blocks)}


def score(prob, actual):
    p = max(1e-12, min(1-1e-12, prob))
    return {'brier': (prob-actual)**2, 'logloss': -math.log(p if actual else 1-p), 'bias': prob-actual}


def run(path, output, now=None):
    manifest = json.loads(path.read_text())
    claimed = manifest.pop('manifest_hash')
    if digest(manifest) != claimed:
        raise ValueError('EXPERIMENT_MANIFEST_CHANGED')
    manifest['manifest_hash'] = claimed
    if manifest.get('evaluation_code_hash') != evaluation_code_hash():
        raise ValueError('EXPERIMENT_EVALUATOR_CHANGED')
    begin, end = utc_naive(manifest['start_wib']), utc_naive(manifest['end_exclusive_wib'])
    now = utc_naive(now or datetime.now(timezone.utc))
    begin_wib = datetime.fromisoformat(manifest['start_wib']).replace(tzinfo=None)
    end_wib = datetime.fromisoformat(manifest['end_exclusive_wib']).replace(tzinfo=None)
    rows, coverage, deviations = [], Counter(), []
    with SessionLocal() as db:
        snapshots = (db.query(OuReplaySnapshot, Match).join(Match, Match.id == OuReplaySnapshot.match_id)
            .filter(OuReplaySnapshot.captured_at >= begin, OuReplaySnapshot.captured_at < end,
                    Match.match_date >= begin_wib, Match.match_date < end_wib)
            .order_by(OuReplaySnapshot.captured_at, OuReplaySnapshot.id).all())
        seen = set()
        for snapshot, match in snapshots:
            if match.id in seen:
                coverage['later_snapshots_excluded'] += 1
                continue
            seen.add(match.id)
            coverage['unique_snapshots'] += 1
            payload = snapshot.payload
            versions = payload.get('versions') or {}
            if any(versions.get(k) != manifest['versions'][k] for k in ('code_hash', 'config_hash', 'artifact_hash')):
                coverage['version_deviation'] += 1
                deviations.append({'match_id': match.id, 'snapshot_id': snapshot.id, 'versions': {k: versions.get(k) for k in ('code_hash', 'config_hash', 'artifact_hash')}})
                continue
            selected = (payload.get('published') or payload.get('control') or {}).get('over_under') or {}
            selected_bet = (payload.get('published') or {}).get('best_bet') or {}
            no_bet = selected_bet.get('market') != 'over_under'
            coverage['no_ou_best_bet' if no_bet else 'actual_ou_best_bet'] += 1
            inp = payload['selector_inputs']
            pd = inp['poisson_data']
            total = (int(match.home_score)+int(match.away_score)) if match.status == 'finished' and match.home_score is not None and match.away_score is not None else None
            if total is None:
                coverage['pending_score'] += 1
            evidence = db.query(OuForwardEvaluation).filter_by(replay_snapshot_id=snapshot.id).first()
            cup = bool(inp.get('cup_context')) or bool(inp.get('uefa_phase_policy'))
            for line in (2.5, 3.5):
                quote = _exact_totals_quote(inp.get('market_odds'), line, 'Over')
                valid = entry_status(match.match_date, (quote or {}).get('snapshot_at'), snapshot.captured_at, (quote or {}).get('market_state')) if quote else 'MISSING_EXACT_QUOTE'
                if valid != 'VALID':
                    coverage[f'{line}/{valid}'] += 1
                    continue
                try:
                    canonical = probability(pd.get('total_distribution'), 'Over', line)
                except (ValueError, TypeError):
                    coverage[f'{line}/INVALID_CANONICAL_DISTRIBUTION'] += 1
                    continue
                legacy = (payload.get('legacy_over_probabilities') or {}).get(str(line))
                if legacy is None:
                    coverage[f'{line}/MISSING_LEGACY_PROBABILITY'] += 1
                    continue
                market = quote['devig_implied']
                row = {'match_id': match.id, 'snapshot_id': snapshot.id, 'line': line, 'day': str(match.match_date.date()),
                       'league': match.league, 'cup': cup, 'gated': bool(selected.get('gated')), 'actual_best_bet': not no_bet,
                       'selection': f"{selected.get('prediction')} {selected.get('line')}",
                       'canonical': canonical, 'legacy': legacy, 'market': market, 'status': 'PENDING' if total is None else 'SETTLED'}
                if total is not None:
                    for name, p in (('canonical', canonical), ('legacy', legacy), ('market', market)):
                        for metric, value in score(p, int(total > line)).items():
                            row[f'{name}_{metric}'] = value
                    row['brier_delta_legacy'] = row['canonical_brier']-row['legacy_brier']
                    row['brier_delta_market'] = row['canonical_brier']-row['market_brier']
                # PNL and CLV follow the selected contract, once only on its line.
                if evidence and float(evidence.line) == line:
                    ed = evidence.entry_debug_json or {}
                    valid_entry = evidence.evidence_status == 'ELIGIBLE' and evidence.entry_status == 'VALID' and entry_status(match.match_date, evidence.entry_snapshot_at, ed.get('captured_at'), ed.get('market_state')) == 'VALID'
                    if valid_entry:
                        row['pnl'] = evidence.profit_units if evidence.settlement_status == 'SETTLED' else None
                        cd = evidence.closing_debug_json or {}
                        if evidence.closing_status == 'VALID' and close_status(match.match_date, evidence.closing_snapshot_at, cd.get('captured_at'), cd.get('market_state', 'UNKNOWN')) == 'VALID':
                            row['clv_pp'] = 100*(evidence.closing_devig_implied_prob-evidence.entry_devig_implied_prob)
                rows.append(row)
    metrics = {}
    for name, group in (('all', rows), ('ungated', [r for r in rows if not r['gated']]), ('actual_best_bet', [r for r in rows if r['actual_best_bet']])):
        for line in (2.5, 3.5):
            paired = [r for r in group if r['line'] == line and r['status'] == 'SETTLED']
            metrics[f'{name}/{line}'] = {'n': len(paired),
                'brier_delta_legacy': paired_ci(paired, 'brier_delta_legacy'), 'brier_delta_market': paired_ci(paired, 'brier_delta_market'),
                'day_block_delta_legacy': paired_ci(paired, 'brier_delta_legacy', day_blocks=True),
                'day_block_delta_market': paired_ci(paired, 'brier_delta_market', day_blocks=True),
                **{key: sum(r[key] for r in paired if r.get(key) is not None)/sum(r.get(key) is not None for r in paired)
                   if any(r.get(key) is not None for r in paired) else None
                   for key in ('canonical_brier', 'legacy_brier', 'market_brier', 'canonical_logloss', 'legacy_logloss', 'market_logloss', 'canonical_bias', 'pnl', 'clv_pp')}}
    settled = {r['match_id']: r for r in rows if r['status'] == 'SETTLED' and not r['gated']}
    strata = Counter(r['selection'] for r in settled.values())
    enough = len(settled) >= manifest['min_unique_fixtures'] and all(strata[k] >= manifest['min_per_stratum'] for k in STRATA)
    status = 'COLLECTING' if begin <= now < end else 'SCHEDULED' if now < begin else 'READY_FOR_REVIEW' if enough else 'INCONCLUSIVE'
    breakdown = {}
    for dimension in ('league', 'cup', 'selection', 'gated'):
        values = sorted({str(r[dimension]) for r in rows})
        for value in values:
            group = [r for r in rows if str(r[dimension]) == value]
            pnl = [r['pnl'] for r in group if r.get('pnl') is not None]
            clv = [r['clv_pp'] for r in group if r.get('clv_pp') is not None]
            breakdown[f'{dimension}/{value}'] = {'fixtures': len({r['match_id'] for r in group}),
                'pnl_n': len(pnl), 'roi': sum(pnl)/len(pnl) if pnl else None,
                'clv_n': len(clv), 'clv_pp': sum(clv)/len(clv) if clv else None}
    report = {'breakdown': breakdown, 'experiment': manifest['experiment'], 'manifest_hash': claimed, 'window': [manifest['start_wib'], manifest['end_exclusive_wib']],
              'status': status, 'coverage': dict(coverage), 'settled_unique_ungated': len(settled), 'strata': dict(strata),
              'metrics': metrics, 'version_deviations': deviations, 'no_threshold_tuning': True, 'strategy_ready': False,
              'interpretation': '21-day evidence only; readiness/profitability is not established by sample size alone', 'rows': rows}
    write_report(output, report, rows)
    return {k: v for k, v in report.items() if k not in ('rows', 'metrics')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, default=Path('reports/experiments/ou_canonical_21d_v1.json'))
    parser.add_argument('--start', action='store_true', help='freeze next midnight WIB after completed release')
    parser.add_argument('--output', type=Path, default=Path('reports/ou_forward_21d'))
    args = parser.parse_args()
    if args.start:
        manifest = start(args.manifest)
        print(json.dumps({k: v for k, v in manifest.items() if k != 'versions'}, indent=2))
    else:
        print(json.dumps(run(args.manifest, args.output), indent=2))


if __name__ == '__main__':
    main()
