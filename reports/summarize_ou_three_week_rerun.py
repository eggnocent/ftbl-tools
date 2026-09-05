"""Summarise reconstructed reruns with matched denominators and explicit data-quality strata."""
import csv
from collections import Counter,defaultdict
import json
from pathlib import Path
import numpy as np

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'reports/ou_rerun_2026-08-15_to_2026-09-04'


def mean(values):
    values=[float(v) for v in values if v is not None]
    return float(np.mean(values)) if values else None


def ci(values):
    if not values:return None
    a=np.array(values,float)
    rng=np.random.default_rng(20260905)
    means=np.mean(a[rng.integers(0,len(a),(10000,len(a)))],axis=1)
    return [float(v) for v in np.quantile(means,[.025,.975])]


def old_pick(row):
    old=row['old']
    p=float(old['model_probability']) if old.get('model_probability') is not None else None
    actual=int(old['outcome']=='WIN')
    return {'selection':old['selection'],'actual':actual,'gated':str(old.get('is_gated'))=='1',
            'pnl':float(old['pnl']) if old.get('pnl') not in (None,'') else None,
            'entry_odds':float(old['entry_odds']) if old.get('entry_odds') not in (None,'') else None,
            'confidence':float(old['confidence']) if old.get('confidence') not in (None,'') else None,
            'validated_exact_quote':old.get('validated_exact_quote',False),
            'model_probability':p,'brier':(p-actual)**2 if p is not None else None}


def validate_old_quote(row, quotes):
    """Only pair stored PNL when its original odds equal a validated exact quote."""
    old=row['old']
    direction, line=old['selection'].rsplit(' ',1)
    odds=old.get('entry_odds')
    old['validated_exact_quote']=any(
        float(q['line'])==float(line) and odds not in (None,'')
        and abs(float(q.get(direction.lower(),0))-float(odds))<1e-8
        for q in quotes.get('totals_lines',[]))


def stats(rows,arm,ungated=False):
    picks=[old_pick(r) if arm=='old' else r[arm] for r in rows]
    if ungated:picks=[p for p in picks if not p['gated']]
    pnls=[p['pnl'] for p in picks if p.get('pnl') is not None]
    return {'n':len(picks),'wins':sum(p['actual'] for p in picks),'hit_pct':100*mean([p['actual'] for p in picks]) if picks else None,
            'gated':sum(p['gated'] for p in picks),'quoted_n':len(pnls),'pnl_units':sum(pnls) if pnls else None,
            'roi_pct':100*mean(pnls) if pnls else None,'roi_ci95_pct':[100*x for x in ci(pnls)] if pnls else None,
            'brier_selected_contract':mean([p.get('brier') for p in picks]),
            'probability_n':sum(p.get('model_probability') is not None for p in picks),
            'picks':dict(Counter(p['selection'] for p in picks))}


def compare(rows):
    same_input=[r for r in rows if r['latest'].get('pnl') is not None and r['legacy_reconstructed'].get('pnl') is not None]
    matched=[r for r in rows if r['latest'].get('pnl') is not None and r['legacy_reconstructed'].get('pnl') is not None and old_pick(r)['pnl'] is not None and old_pick(r)['validated_exact_quote']]
    result={'fixtures':len(rows),'matched_exact_quote_n':len(matched),
            'same_input_matched_quote_n':len(same_input),
            'new_pick_changed_vs_stored':sum(r['latest']['selection']!=r['old']['selection'] for r in rows),
            'new_pick_changed_vs_legacy_same_input':sum(r['latest']['selection']!=r['legacy_reconstructed']['selection'] for r in rows),
            'new_gate_changed_vs_legacy_same_input':sum(r['latest']['gated']!=r['legacy_reconstructed']['gated'] for r in rows),
            'new_gate_changed_vs_stored':sum(r['latest']['gated']!=old_pick(r)['gated'] for r in rows),
            'all_available':{},'matched_quotes':{},'matched_quotes_ungated_each_arm':{},
            'same_input_matched_quotes':{arm:stats(same_input,arm) for arm in ('legacy_reconstructed','latest')}}
    for arm in ('old','legacy_reconstructed','latest'):
        result['all_available'][arm]=stats(rows,arm)
        result['matched_quotes'][arm]=stats(matched,arm)
        result['matched_quotes_ungated_each_arm'][arm]=stats(matched,arm,True)
    for reference in ('old','legacy_reconstructed'):
        diffs=[]
        for row in (matched if reference=='old' else same_input):
            old=old_pick(row) if reference=='old' else row[reference]
            new=row['latest']
            diffs.append((new['pnl'] if not new['gated'] else 0)-(old['pnl'] if not old['gated'] else 0))
        result[f'paired_ungated_policy_delta_vs_{reference}']={'n':len(diffs),'pnl_units':sum(diffs),
                'per_fixture_delta':mean(diffs),'ci95':ci(diffs),'definition':'1u only when ungated; gated=0; same fixture denominator; not actual Best Bet'}
    result['fixed_contracts']={}
    for line in ('2.5','3.5'):
        items=[r['fixed_contracts'][line] for r in rows if r['fixed_contracts'][line].get('market') is not None and r['fixed_contracts'][line].get('legacy') is not None]
        if not items:continue
        metrics={}
        for arm in ('canonical','legacy','market'):
            losses=[(r[arm]-r['actual'])**2 for r in items]
            metrics[arm]={'n':len(items),'brier':mean(losses),'bias_pp':100*mean([r[arm]-r['actual'] for r in items]),
              'logloss':mean([-np.log(np.clip(r[arm] if r['actual'] else 1-r[arm],1e-12,1)) for r in items])}
        for reference in ('legacy','market'):
            delta=[(r['canonical']-r['actual'])**2-(r[reference]-r['actual'])**2 for r in items]
            metrics['canonical_minus_'+reference]={'mean':mean(delta),'ci95':ci(delta)}
        result['fixed_contracts'][line]=metrics
    return result


def display(value,places=2):
    return '—' if value is None else f'{value:.{places}f}'


def main():
    rows=[json.loads(p.read_text()) for p in sorted((OUT/'fixtures').glob('*.json'))]
    good=[r for r in rows if r['status']=='RECONSTRUCTED']
    for row in good:
        snapshot=json.loads((OUT/'inputs'/f"{row['match_id']}.json").read_text())
        validate_old_quote(row,snapshot['prediction_pipeline_inputs']['market_odds'])
    groups={'all_reconstructed':good,
            'both_lambda_inputs_available':[r for r in good if r['quality']['status']=='RECONSTRUCTED_INPUTS_AVAILABLE'],
            'default_lambda_input':[r for r in good if r['quality']['status']=='DEFAULT_LAMBDA_INPUT'],
            'stored_under_35':[r for r in good if r['old']['selection']=='Under 3.5'],
            'cup':[r for r in good if r['cup']]}
    groups.update({'week_'+name:[r for r in good if lo<=r['match_date'][:10]<=hi] for name,lo,hi in (
        ('1','2026-08-15','2026-08-21'),('2','2026-08-22','2026-08-28'),('3','2026-08-29','2026-09-04'))})
    result={'evidence_mode':'RECONSTRUCTED_NOT_HISTORICAL_REPLAY','fixtures_requested':len(list(csv.DictReader((ROOT/'reports/ou_results_2026-08-15_to_2026-09-04.csv').open()))),
            'completed':len(rows),'statuses':dict(Counter(r['status'] for r in rows)),
            'quality':dict(Counter(r['quality']['status'] for r in good)),
            'provenance':dict(Counter((r.get('historical_pit_provenance') or {}).get('teamstats_status','UNKNOWN') for r in good)),
            'groups':{name:compare(items) for name,items in groups.items()},
            'errors':[{'match_id':r['match_id'],'fixture':r['fixture'],'error':r.get('error')} for r in rows if r['status']!='RECONSTRUCTED'],
            'limitations':['Snapshot selector historis lengkap tidak tersedia. Ini rekonstruksi retrospektif, bukan replay identik atas prediksi yang dahulu dipublikasikan.',
             'Kedua versi rekonstruksi memakai engine/config terbaru yang sama; versi smile/logit hanya mengembalikan koreksi probabilitas lama, bukan seluruh kode historis.',
             'Input lambda tersedia tidak berarti seluruh input historis lengkap. Provenance waktu yang tidak diketahui tetap dilaporkan.',
             'Riwayat pertandingan difilter sebelum kickoff. Rekonstruksi ini tidak menjamin seluruh informasi sudah tersedia tepat pada jam prediksi lama dibuat. Persiapan upstream berjalan dalam mode backtest tanpa odds; odds arsip diinjeksi pada batas input model.',
             'Exact quote hanya dipakai bila waktunya mendahului kickoff dan tidak melewati waktu prediksi. Perbandingan tiga versi juga mensyaratkan odds lama tersimpan sama dengan quote valid untuk line aslinya.',
             'Yang dibandingkan adalah output selector Python. LLM, readiness dan keputusan final Best Bet tidak diregenerasi. Ungated tidak otomatis eligible Best Bet; P/L adalah simulasi stake 1 unit.',
             'Skor memakai database lokal seperti analisis awal; pemisahan extra time dan skor provider tidak diverifikasi ulang secara eksternal.',
             'Interval 95% memakai bootstrap per fixture, 10.000 pengulangan dengan seed tetap; bukan bukti validasi di periode baru.',
             'Tidak ada tuning threshold, penulisan ke production, permintaan odds live, atau penggantian data historis dengan statistik tim terkini.']}
    (OUT/'comparison.json').write_text(json.dumps(result,indent=2,ensure_ascii=False))
    flattened=[]
    for r in rows:
        item={k:r.get(k) for k in ('match_id','prediction_id','fixture','league','match_date','status','cup','lambda_home','lambda_away','error')}
        item['quality']=(r.get('quality') or {}).get('status')
        for arm in ('old','legacy_reconstructed','latest'):
            pick=(old_pick(r) if arm=='old' else r.get(arm) or {})
            for k in ('selection','gated','model_probability','confidence','entry_odds','actual','pnl','gate_reason','economics_status','best_bet_eligible','validated_exact_quote'):
                item[f'{arm}_{k}']=pick.get(k)
        flattened.append(item)
    with (OUT/'comparison.csv').open('w') as f:
        writer=csv.DictWriter(f,fieldnames=list(flattened[0]) if flattened else ['status']);writer.writeheader();writer.writerows(flattened)
    md=['# Rerun O/U 15 Agustus–4 September 2026','',
        '**Rekonstruksi retrospektif, bukan replay input historis identik.** Database backup read-only; production tidak ditimpa.','',
        f"Selesai {len(rows)}/{result['fixtures_requested']} fixture; output model {len(good)}; error {len(result['errors'])}.",
        f"Kualitas input: `{json.dumps(result['quality'])}`. Provenance: `{json.dumps(result['provenance'])}`.",'',
        'Legacy rekonstruksi dan terbaru memakai input/model/config yang sama. Legacy hanya mengembalikan koreksi smile dan logit O/U; hasil lama tersimpan berasal dari run asli.','']
    overall=result['groups']['all_reconstructed']
    labels={'old':'Hasil lama tersimpan','legacy_reconstructed':'Rekonstruksi + smile/logit lama','latest':'Rekonstruksi + probabilitas canonical'}
    md.extend(['## Akurasi seluruh pertandingan yang berhasil direkonstruksi','',
        '| Versi | N | Benar | Akurasi | Gated |','|---|---:|---:|---:|---:|'])
    for arm,s in overall['all_available'].items():
        md.append(f"| {labels[arm]} | {s['n']} | {s['wins']} | {display(s['hit_pct'])}% | {s['gated']} |")
    md.extend(['','Angka mencakup semua pick, termasuk gated. Perbandingan terhadap hasil lama tersimpan juga dipengaruhi perubahan input.',''])
    primary=overall['fixed_contracts'].get('2.5')
    if primary:
        d=primary['canonical_minus_legacy']
        significant=d['ci95'][1]<0
        md.extend(['## Interpretasi','',
            ('Ada penurunan galat Brier Over 2.5 dalam rekonstruksi ini.' if significant else 'Rerun ini belum memberikan bukti peningkatan kualitas probabilitas dari perubahan canonical.'),
            f"Brier Over 2.5: smile/logit {display(primary['legacy']['brier'],4)} → canonical {display(primary['canonical']['brier'],4)}; delta {display(d['mean'],4)}, interval 95% [{display(d['ci95'][0],4)}, {display(d['ci95'][1],4)}]. Lebih kecil lebih baik.",
            'Selisih terhadap hasil lama tersimpan tidak dapat diatribusikan seluruhnya ke logic probabilitas karena input asli tidak tersedia lengkap. Hasil ini juga tidak mengidentifikasi DCI atau satu gate sebagai penyebab tunggal hasil historis. Validasi periode berikutnya tetap diperlukan; threshold tidak diubah.',''])
    for name in ('all_reconstructed','both_lambda_inputs_available','default_lambda_input','stored_under_35','cup','week_1','week_2','week_3'):
        g=result['groups'][name]
        md.extend([f'## {name}', '', f"Matched exact quote: {g['matched_exact_quote_n']}/{g['fixtures']} fixture.",'',
          '| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |', '|---|---:|---:|---:|---:|---:|---:|'])
        for arm,s in g['matched_quotes'].items():
            md.append(f"| {labels[arm]} | {s['n']} | {s['wins']} | {display(s['hit_pct'])} | {s['gated']} | {display(s['pnl_units'])} | {display(s['roi_pct'])} |")
        md.extend(['', 'Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.', '',
            f"Perubahan logic pada input sama: {g['new_pick_changed_vs_legacy_same_input']} pick dan {g['new_gate_changed_vs_legacy_same_input']} gate. Perubahan pick vs hasil lama tersimpan: {g['new_pick_changed_vs_stored']}.",''])
    md.extend(['## Dampak probabilitas dengan input dan kontrak yang sama','',
        'Brier lebih kecil berarti galat probabilitas lebih kecil. Kontrak tetap menghindari bias dari membandingkan probabilitas untuk pilihan line yang berbeda.','',
        '| Input | Kontrak | N | Smile/logit lama | Canonical | Market | Delta canonical−lama (95% CI) |',
        '|---|---|---:|---:|---:|---:|---|'])
    for name in ('all_reconstructed','both_lambda_inputs_available','default_lambda_input'):
        for line,m in result['groups'][name]['fixed_contracts'].items():
            d=m['canonical_minus_legacy']
            md.append(f"| {name} | Over {line} | {m['canonical']['n']} | {display(m['legacy']['brier'],4)} | {display(m['canonical']['brier'],4)} | {display(m['market']['brier'],4)} | {display(d['mean'],4)} [{display(d['ci95'][0],4)}, {display(d['ci95'][1],4)}] |")
    d=overall['paired_ungated_policy_delta_vs_legacy_reconstructed']
    md.extend(['',f"Simulasi kebijakan gate pada input sama: {d['n']} fixture berodds berpasangan; perubahan P/L canonical−lama = {display(d['pnl_units'])}u. Gated diberi stake 0. Ini bukan rekonstruksi Best Bet produksi.",''])
    md.extend(['## Batas interpretasi','']+['- '+s for s in result['limitations']])
    (OUT/'comparison.md').write_text('\n'.join(md)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k not in ('groups','errors','limitations')},indent=2))


if __name__=='__main__':main()
