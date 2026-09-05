"""Read-only O/U result audit; kickoff is WIB-naive, ORM creation times UTC-naive."""
import csv
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
START, END = '2026-08-15 00:00:00', '2026-09-05 00:00:00'
STEM = ROOT / 'reports' / 'ou_results_2026-08-15_to_2026-09-04'


def dt(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).replace(tzinfo=None) if value else None


def utc_to_wib(value):
    return dt(value) + timedelta(hours=7) if value else None


def settle(selection, home, away, odds=None):
    direction, line = selection.split()
    line = float(line)
    assert direction in ('Over', 'Under') and abs(line * 4 - round(line * 4)) < 1e-8
    total = home + away
    def leg(boundary):
        signed = total - boundary if direction == 'Over' else boundary - total
        return (signed > 0) - (signed < 0)
    multiplier = (leg(line - .25) + leg(line + .25)) / 2 if round(line * 4) % 2 else leg(line)
    outcome = {1: 'WIN', .5: 'HALF_WIN', 0: 'PUSH', -.5: 'HALF_LOSS', -1: 'LOSS'}[multiplier]
    pnl = (multiplier * (odds - 1) if multiplier > 0 else multiplier) if odds and math.isfinite(odds) and odds > 1 else None
    return outcome, pnl


def stats(rows):
    counts = Counter(r['outcome'] for r in rows)
    binary = counts['WIN'] + counts['LOSS']
    priced = [r for r in rows if r.get('pnl') is not None]
    confidences = [r['confidence'] for r in rows if r.get('confidence') is not None]
    return {'n': len(rows), 'wins': counts['WIN'], 'losses': counts['LOSS'],
            'other': len(rows) - binary, 'hit_pct': round(100 * counts['WIN'] / binary, 2) if binary else None,
            'priced_n': len(priced), 'pnl_units': round(sum(r['pnl'] for r in priced), 4) if priced else None,
            'roi_pct': round(100 * sum(r['pnl'] for r in priced) / len(priced), 2) if priced else None,
            'mean_confidence_pct': round(100 * sum(confidences) / len(confidences), 2) if confidences else None}


def group(rows, key):
    buckets = defaultdict(list)
    for r in rows:
        buckets[str(r[key])].append(r)
    return {key: stats(val) for key, val in sorted(buckets.items())}


def main():
    db = sqlite3.connect(f'file:{ROOT / "football.db"}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    rows = [dict(r) for r in db.execute('''
      SELECT p.id prediction_id,p.match_id,p.prediction_value selection,p.confidence,p.is_gated,
             p.entry_odds,p.execution_status,p.created_at,p.is_value_bet,p.reasoning,
             m.match_date,m.home_team,m.away_team,m.league,m.status,m.home_score,m.away_score,m.best_bet
      FROM predictions p JOIN matches m ON m.id=p.match_id
      WHERE p.prediction_type='over_under' AND m.match_date>=? AND m.match_date<?
      ORDER BY m.match_date,p.id''', (START, END))]
    assert len({r['match_id'] for r in rows}) == len(rows), 'duplicate O/U prediction per match'
    scored, exclusions, current_bb = [], [], []
    for r in rows:
        r['prediction_time_wib'] = utc_to_wib(r['created_at']).isoformat(' ') if r['created_at'] else None
        r['prematch'] = bool(r['created_at'] and utc_to_wib(r['created_at']) < dt(r['match_date']))
        if r['status'] != 'finished' or r['home_score'] is None or r['away_score'] is None:
            exclusions.append({**r, 'excluded_reason': 'NO_FINISHED_SCORE'})
            continue
        r['outcome'], r['pnl'] = settle(r['selection'], r['home_score'], r['away_score'], r['entry_odds'])
        if not r['prematch']:
            exclusions.append({**r, 'excluded_reason': 'NOT_PRE_KICKOFF_UTC_NORMALIZED'})
            continue
        r['week'] = ['15–21 Agustus', '22–28 Agustus', '29 Agustus–4 September'][(dt(r['match_date']) - dt(START)).days // 7]
        r['confidence_bucket'] = '<55%' if (r['confidence'] or 0) < .55 else '55–59%' if r['confidence'] < .60 else '60–64%' if r['confidence'] < .65 else '65–69%' if r['confidence'] < .70 else '≥70%'
        scored.append(r)
        best = json.loads(r['best_bet'] or '{}') or {}
        if best.get('market') == 'over_under':
            bb = {**r, 'selection': best['selection'], 'entry_odds': best.get('entry_odds'), 'selector_arm': best.get('selector_arm')}
            bb['outcome'], bb['pnl'] = settle(bb['selection'], r['home_score'], r['away_score'], bb['entry_odds'])
            current_bb.append(bb)
    evidence = [dict(r) for r in db.execute('''SELECT e.*,m.match_date,m.home_team,m.away_team,m.league,m.status,m.home_score,m.away_score
       FROM ou_forward_evaluations e JOIN matches m ON m.id=e.match_id
       WHERE m.match_date>=? AND m.match_date<? ORDER BY e.id''', (START, END))]
    forward, forward_excluded, mismatches = [], [], []
    for r in evidence:
        debug = json.loads(r['entry_debug_json'] or '{}')
        captured = debug.get('captured_at') or r['created_at']
        if not (r['evidence_status'] == 'ELIGIBLE' and r['entry_status'] == 'VALID'
                and r['status'] == 'finished' and r['home_score'] is not None and r['away_score'] is not None):
            continue
        if not (r['entry_snapshot_at'] and captured and utc_to_wib(r['entry_snapshot_at']) < dt(r['match_date']) and utc_to_wib(captured) < dt(r['match_date'])):
            forward_excluded.append(r['id'])
            continue
        r['selection'] = f"{r['direction']} {r['line']:g}"
        r['outcome'], r['pnl'] = settle(r['selection'],r['home_score'],r['away_score'],r['entry_odds'])
        if r['profit_units'] is not None and abs(r['pnl'] - r['profit_units']) > 1e-6:
            mismatches.append(r['id'])
        r['close_window_utc_normalized_valid'] = bool(r['closing_snapshot_at'] and dt(r['match_date']) - timedelta(minutes=15) <= utc_to_wib(r['closing_snapshot_at']) <= dt(r['match_date']) + timedelta(minutes=5))
        forward.append(r)
    assert len({(r['match_id'],r['selector_arm']) for r in forward}) == len(forward)
    snapshots = [dict(r) for r in db.execute('''SELECT s.*,m.match_date,m.status,m.home_team,m.away_team,m.league,m.home_score,m.away_score
       FROM best_bet_decision_snapshots s JOIN matches m ON m.id=s.match_id
       WHERE m.match_date>=? AND m.match_date<? AND s.selector_arm IN ('deepseek','robust_ev_production')
       ORDER BY s.computed_at,s.id''', (START, END))]
    latest = {}
    for r in snapshots:
        if utc_to_wib(r['computed_at']) < dt(r['match_date']):
            latest[r['match_id']] = r
    frozen_bb = []
    for r in latest.values():
        if r['selection_status'] != 'PRODUCTION_PICK' or r['active_market'] != 'over_under' or r['status'] != 'finished' or r['home_score'] is None or r['away_score'] is None:
            continue
        r['selection'] = r['active_selection']
        r['outcome'],r['pnl'] = settle(r['selection'],r['home_score'],r['away_score'],r['active_odds'])
        frozen_bb.append(r)
    db.close()
    ungated = [r for r in scored if not r['is_gated']]
    report = {'period_wib': [START,END], 'prediction_rows_in_period':len(rows),
      'exclusions':dict(Counter(r['excluded_reason'] for r in exclusions)),
      'prematch_all':stats(scored), 'prematch_ungated':stats(ungated),
      'prematch_gated':stats([r for r in scored if r['is_gated']]),
      'by_line_all':group(scored,'selection'), 'by_line_ungated':group(ungated,'selection'),
      'by_week_all':group(scored,'week'), 'by_week_ungated':group(ungated,'week'),
      'by_league':group(scored,'league'), 'confidence_ungated':group(ungated,'confidence_bucket'),
      'value_badge':stats([r for r in scored if r['is_value_bet']]),
      'current_best_bet_cache':stats(current_bb), 'current_best_bet_by_line':group(current_bb,'selection'),
      'frozen_best_bet_latest_prematch':stats(frozen_bb), 'frozen_best_bet_by_line':group(frozen_bb,'selection'),
      'forward_valid_utc_normalized':stats(forward),
      'forward_ungated_utc_normalized':stats([r for r in forward if not r['is_gated']]),
      'forward_ungated_by_line':group([r for r in forward if not r['is_gated']],'selection'),
      'forward_entry_ids_excluded_after_timezone_check':forward_excluded,
      'forward_pnl_mismatch_ids':mismatches,
      'forward_db_valid_closes':sum(r['closing_status']=='VALID' for r in forward),
      'forward_utc_valid_closes':sum(r['closing_status']=='VALID' and r['close_window_utc_normalized_valid'] for r in forward),
      'frozen_best_bet_matches':frozen_bb,
      'top_confidence_losses':[r for r in sorted(ungated,key=lambda r:r['confidence'] or 0,reverse=True) if r['outcome']=='LOSS'][:12]}
    STEM.with_suffix('.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    fields=['prediction_id','match_id','match_date','home_team','away_team','league','selection','home_score','away_score','outcome','confidence','is_gated','entry_odds','pnl','execution_status','prediction_time_wib','prematch','is_value_bet']
    with STEM.with_suffix('.csv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore'); writer.writeheader(); writer.writerows(scored)
    with Path(str(STEM)+'_excluded.csv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields+['excluded_reason'],extrasaction='ignore'); writer.writeheader(); writer.writerows(exclusions)
    with Path(str(STEM)+'_forward.csv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=['id','match_id','match_date','home_team','away_team','league','selection','home_score','away_score','outcome','is_gated','entry_odds','pnl','entry_snapshot_at','closing_status','close_window_utc_normalized_valid'],extrasaction='ignore'); writer.writeheader(); writer.writerows(forward)
    summary={k:v for k,v in report.items() if k not in ('frozen_best_bet_matches','top_confidence_losses')}
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
