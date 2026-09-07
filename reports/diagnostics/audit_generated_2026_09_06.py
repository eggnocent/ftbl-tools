"""Read-only daily audit. Current saved market predictions; frozen Best Bet decisions."""
import csv
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from backend.services.best_bet_forward_evaluation_service import _settle

START='2026-09-05 17:00:00'
END='2026-09-06 17:00:00'
MARKETS=['1x2','asian_handicap','over_under','btts','eu_handicap','double_chance']
LABELS={'1x2':'1X2','asian_handicap':'Asian Handicap','over_under':'Over/Under','btts':'BTTS','eu_handicap':'EU Handicap','double_chance':'Double Chance'}
OUT={'win':'W','half_win':'HW','push':'P','half_loss':'HL','loss':'L','pending':'Pending','invalid':'Invalid'}

def parsed(x):
    return json.loads(x) if isinstance(x,str) and x else x or {}

def is_prematch(stamp,kickoff):
    return bool(kickoff and datetime.fromisoformat(stamp)+timedelta(hours=7)<datetime.fromisoformat(kickoff)-timedelta(minutes=3))

def verdict(market,pick,home,away,status,odds=None):
    if status!='finished' or home is None or away is None:return 'pending',None
    # Odds 2 is a placeholder ONLY to obtain categorical settlement when quote is missing.
    # It never enters ROI: profit is returned only with an actual recorded entry quote.
    row=SimpleNamespace(active_market=market,active_selection=pick,active_odds=odds if odds and odds>1 else 2.)
    settled=_settle(row,home,away)
    return (settled[0],settled[1] if odds and odds>1 else None) if settled else ('invalid',None)

def summary(rows):
    counts=Counter(r['outcome'] for r in rows)
    decided=sum(counts[k] for k in ('win','half_win','half_loss','loss'))
    priced=[r['profit_units'] for r in rows if r['profit_units'] is not None]
    return {'n':len(rows),'outcomes':dict(counts),'positive_result_rate':(counts['win']+counts['half_win'])/decided if decided else None,
        'priced_settled':len(priced),'profit_units':sum(priced) if priced else None,'roi':sum(priced)/len(priced) if priced else None}

def main():
    db=sqlite3.connect('file:football.db?mode=ro',uri=True);db.row_factory=sqlite3.Row
    # One SQLite read snapshot for consistent scores and predictions across all queries.
    db.execute('BEGIN')
    preds=[dict(r) for r in db.execute('''SELECT p.*,m.home_team,m.away_team,m.league,m.match_date,m.status,m.home_score,m.away_score
     FROM predictions p JOIN matches m ON m.id=p.match_id WHERE p.created_at>=? AND p.created_at<? ORDER BY p.created_at,p.id''',(START,END))]
    ledger=[dict(r) for r in db.execute('''SELECT s.*,m.home_team,m.away_team,m.league,m.match_date,m.status,m.home_score,m.away_score
     FROM best_bet_decision_snapshots s JOIN matches m ON m.id=s.match_id WHERE s.computed_at>=? AND s.computed_at<?
     AND s.policy_version!='legacy_point_in_time_v1' ORDER BY s.computed_at,s.id''',(START,END))]
    market_rows=[];fixtures={}
    for p in preds:
        feature=parsed(p['feature_snapshot']);readiness=feature.get('prediction_readiness') or {}
        pre=is_prematch(p['created_at'],p['match_date']) and not readiness.get('analysis_only')
        outcome,profit=verdict(p['prediction_type'],p['prediction_value'],p['home_score'],p['away_score'],p['status'],p['entry_odds'])
        d={'match_id':p['match_id'],'fixture':p['home_team']+' vs '+p['away_team'],'league':p['league'],'score':f"{p['home_score']}-{p['away_score']}",
           'market':p['prediction_type'],'selection':p['prediction_value'],'generated_at_utc':p['created_at'],
           'prematch':pre,'gated':bool(p['is_gated']),'confidence':p['confidence'],'entry_odds':p['entry_odds'],
           'outcome':outcome,'profit_units':profit,'policy_version':feature.get('best_bet_policy_version')}
        market_rows.append(d);fixtures.setdefault(p['match_id'],{'fixture':d['fixture'],'score':d['score'],'markets':{}})['markets'][d['market']]=d
    first={};first_policy={}
    for r in ledger:
        first.setdefault(r['match_id'],r);first_policy.setdefault((r['policy_version'],r['match_id']),r)
    def decision(r):
        active=r['selection_status']=='PRODUCTION_PICK' and bool(r['active_market'])
        outcome,profit=verdict(r['active_market'],r['active_selection'],r['home_score'],r['away_score'],r['status'],r['active_odds']) if active else ('no_bet',None)
        p=parsed(r['candidate_payload']); cov=p.get('coverage') or {};sel=p.get('final_selection') or {}
        return {'snapshot_id':r['id'],'match_id':r['match_id'],'fixture':r['home_team']+' vs '+r['away_team'],'score':f"{r['home_score']}-{r['away_score']}",
         'policy_version':r['policy_version'],'computed_at_utc':r['computed_at'],'prematch':is_prematch(r['computed_at'],r['match_date']),
         'market':r['active_market'],'selection':r['active_selection'],'entry_odds':r['active_odds'],'active':active,
         'input_eligible':cov.get('input_eligible'),'outcome':outcome,'profit_units':profit,
         'no_bet_reason':(sel.get('reason') or ('INPUT_INELIGIBLE' if cov.get('input_eligible') is False else 'UNKNOWN')) if not active else None}
    decisions=[decision(r) for r in first.values()]
    by_policy={}
    for policy in sorted({r['policy_version'] for r in ledger}):
        ds=[decision(r) for (pol,mid),r in first_policy.items() if pol==policy]
        picks=[r for r in ds if r['active'] and r['prematch']]
        by_policy[policy]={'fixtures':len(ds),'input_eligible':sum(bool(r['input_eligible']) for r in ds),'picks':len(picks),
          'coverage_all':len(picks)/len(ds),'coverage_input_eligible':len(picks)/sum(bool(r['input_eligible']) for r in ds) if any(r['input_eligible'] for r in ds) else None,
          'results':summary(picks),'no_bet_reasons':dict(Counter(r['no_bet_reason'] for r in ds if not r['active'])),'decisions':ds}
    pre=[r for r in market_rows if r['prematch']]
    totals={m:{'all_saved':summary([r for r in market_rows if r['market']==m]),'prematch':summary([r for r in pre if r['market']==m]),
      'prematch_ungated':summary([r for r in pre if r['market']==m and not r['gated']])} for m in MARKETS}
    report={'window_wib':['2026-09-06T00:00:00+07:00','2026-09-07T00:00:00+07:00'],'generated_at_utc':datetime.now(timezone.utc).isoformat(),
      'source':'Local database scores, no external result refresh','market_cohort':'Current saved predictions created in window; overwritten earlier generations unavailable in Prediction table',
      'best_bet_cohort':'First non-legacy decision per fixture within window; policy breakdown deduplicates per fixture per policy and MUST NOT be summed across policies',
      'fixtures':len(fixtures),'prematch_fixtures':len({r['match_id'] for r in pre}),'analysis_only_fixtures':sorted({r['match_id'] for r in market_rows if not r['prematch']}),
      'market_summary':totals,'best_bet_first_observation':summary([r for r in decisions if r['active'] and r['prematch']]),
      'best_bet_by_policy':by_policy,'market_rows':market_rows,'first_decisions':decisions}
    latest_policy=by_policy.get('displayed_markets_net_ev_v3') or {}
    latest_picks=[r for r in latest_policy.get('decisions',[]) if r['active'] and r['prematch']]
    report['best_bet_latest_by_market']={m:summary([r for r in latest_picks if r['market']==m]) for m in MARKETS}
    lookup={(r['match_id'],r['market']):r for r in market_rows}
    report['latest_best_bet_card_mismatches']=[r['match_id'] for r in latest_picks
        if (r['match_id'],r['market']) not in lookup or lookup[(r['match_id'],r['market'])]['selection']!=r['selection'] or lookup[(r['match_id'],r['market'])]['gated']]
    base=Path('reports/generated_2026-09-06_audit')
    base.with_suffix('.json').write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n')
    with base.with_suffix('.csv').open('w',newline='') as f:
      writer=csv.DictWriter(f,fieldnames=list(market_rows[0]));writer.writeheader();writer.writerows(market_rows)
    lines=['# Generate 6 September 2026 WIB','',f"{len(fixtures)} pertandingan, {len(pre)//6} prapertandingan. Data skor dari database lokal.",
      '','Hasil per market memakai prediksi terakhir yang masih tersimpan. Match 46500 analysis-only setelah kickoff dikeluarkan dari ringkasan prapertandingan.',
      '','W=menang penuh; HW=menang separuh; P=refund; HL=kalah separuh; L=kalah penuh. Rate=(W+HW)/(W+HW+HL+L). Gate tidak mengubah benar/salah prediksi; subset tanpa gate ditampilkan terpisah.',
      '','| Market | N prematch | W | HW | P | HL | L | Rate | Tanpa gate (W/HW/P/HL/L) |','|---|---:|---:|---:|---:|---:|---:|---:|---|']
    for m in MARKETS:
      s=totals[m]['prematch'];c=s['outcomes'];u=totals[m]['prematch_ungated']['outcomes']
      lines.append(f"| {LABELS[m]} | {s['n']} | "+' | '.join(str(c.get(k,0)) for k in ('win','half_win','push','half_loss','loss'))+f" | {s['positive_result_rate']:.1%} | "+'/'.join(str(u.get(k,0)) for k in ('win','half_win','push','half_loss','loss'))+' |')
    lines+=['','## Best Bet per policy','', 'Policy tidak dijumlahkan karena dua pertandingan MLS digenerate beberapa kali. ROI memakai entry odds tersimpan dan stake 1 unit per pick; bukan EV model.', '']
    for policy,d in by_policy.items():
      lines += [f"- {policy}: {d['picks']}/{d['fixtures']} picks; {d['results']['outcomes']}; profit {d['results']['profit_units']}; ROI {d['results']['roi']}"]
    lines+=['','## Best Bet aturan enam kartu (v3)','', '| Market | Picks | W | L | Profit unit | ROI |','|---|---:|---:|---:|---:|---:|']
    for m,d in report['best_bet_latest_by_market'].items():
      if d['n']:
        lines.append(f"| {LABELS[m]} | {d['n']} | {d['outcomes'].get('win',0)} | {d['outcomes'].get('loss',0)} | {d['profit_units']:+.3f} | {d['roi']:+.1%} |")
    lines+=['',f"Konflik dengan kartu market: {len(report['latest_best_bet_card_mismatches'])}.",
      '', 'Angka keuntungan adalah settlement teoritis pada odds entry tercatat, bukan transaksi taruhan yang diverifikasi. ROI EU/market umum perlu kehati-hatian: tersedianya angka entry tidak membuktikan semua provenance kontrak; EU tetap dikecualikan dari selector baru karena quote belum terverifikasi. Sampel satu hari tidak membuktikan performa berkelanjutan.']
    lines+=['','## Detail semua pertandingan','', '| ID | Pertandingan | Skor | 1X2 | AH | OU | BTTS | EU | DC | Best Bet (observasi pertama) |','|---|---|---|---|---|---|---|---|---|---|']
    ds={r['match_id']:r for r in decisions}
    for mid,f in fixtures.items():
      cells=[]
      for m in MARKETS:
        r=f['markets'][m];cells.append(r['selection']+' '+OUT[r['outcome']]+(' [gate]' if r['gated'] else '')+(' [post]' if not r['prematch'] else ''))
      b=ds.get(mid);bb=(f"{b['market']} {b['selection']} @ {b['entry_odds']} {OUT[b['outcome']]}" if b and b['active'] else 'NO_BET / no ledger')
      lines.append(f"| {mid} | {f['fixture']} | {f['score']} | "+' | '.join(cells)+f' | {bb} |')
    base.with_suffix('.md').write_text('\n'.join(lines)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k not in ('market_rows','first_decisions','best_bet_by_policy')},indent=2))
    print('BEST_BET',json.dumps({k:{a:b for a,b in v.items() if a!='decisions'} for k,v in by_policy.items()},indent=2))

if __name__=='__main__':main()
