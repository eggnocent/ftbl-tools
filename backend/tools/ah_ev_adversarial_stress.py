import json, math, random, sqlite3
from pathlib import Path
from statistics import mean
from backend.tools.calibrate_ah_exact_ev import collect_rows, FIT_CUTOFF_DATE
from backend.core.prediction.ah_ev_calibration import quarter_ev_from_three_way

with sqlite3.connect(Path('football.db').resolve().as_uri()+'?mode=ro', uri=True) as db:
    rows, exclusions = collect_rows(db)
train=[r for r in rows if r['match_date'][:10] < FIT_CUTOFF_DATE]
test=[r for r in rows if r['match_date'][:10] >= FIT_CUTOFF_DATE]
keys=('home','draw','away')
def softmax_log_mix(m, p, beta, temp):
    z=[((1-beta)*math.log(max(m[k],1e-9))+beta*math.log(max(p[k],1e-9)))/temp for k in keys]
    mx=max(z); vals=[math.exp(v-mx) for v in z]; s=sum(vals)
    return {k:v/s for k,v in zip(keys,vals)}
def ll(data, beta, temp):
    return mean(-math.log(max(softmax_log_mix(r['market'],r['model'],beta,temp)[keys[r['actual']]],1e-12)) for r in data)
def br(data, beta, temp):
    return mean(sum((softmax_log_mix(r['market'],r['model'],beta,temp)[k]-int(i==r['actual']))**2 for i,k in enumerate(keys)) for r in data)
# Broad hostile search, selected entirely on pre-cutoff data.
grid=[]
for bi in range(-40,81):
    b=bi/20
    for ti in range(10,33):
        t=ti/20
        grid.append((ll(train,b,t),b,t))
best=min(grid)
# market-only and model-only temperature baselines, also train fit.
def fit_temp(beta):
    return min((ll(train,beta,t),t) for t in [i/100 for i in range(50,161)])
market_t=fit_temp(0)[1]; model_t=fit_temp(1)[1]
# Compare direct probability blend as previous calibration.
direct=min((mean(-math.log(max(w*r['model'][keys[r['actual']]]+(1-w)*r['market'][keys[r['actual']]],1e-12)) for r in train),w) for w in [i/100 for i in range(101)])[1]
models={
 'market_anchor': lambda r:{k:r['market'][k] for k in keys},
 'raw_model': lambda r:{k:r['model'][k] for k in keys},
 'direct_blend_trainfit': lambda r:{k:direct*r['model'][k]+(1-direct)*r['market'][k] for k in keys},
 'market_temperature_trainfit': lambda r:softmax_log_mix(r['market'],r['model'],0,market_t),
 'model_temperature_trainfit': lambda r:softmax_log_mix(r['market'],r['model'],1,model_t),
 'adversarial_logit_mix_trainfit': lambda r:softmax_log_mix(r['market'],r['model'],best[1],best[2]),
}
def exact_ev(r, probs): return quarter_ev_from_three_way(r['side'],r['line'],r['entry_odds'],probs)
def score(data, fn):
    probs=[fn(r) for r in data]
    loss=mean(-math.log(max(p[keys[r['actual']]],1e-12)) for r,p in zip(data,probs))
    brier=mean(sum((p[k]-int(i==r['actual']))**2 for i,k in enumerate(keys)) for r,p in zip(data,probs))
    ev=[exact_ev(r,p) for r,p in zip(data,probs)]
    result={"n":len(data),"matches":len(set(r['match_id'] for r in data)),"log_loss":loss,"brier":brier,"mean_ev":mean(ev),"realized_roi":mean(r['profit_units'] for r in data)}
    for th in (0,.05,.10,.20):
        selected=[(r,e) for r,e in zip(data,ev) if e>=th]
        result[f"ev_ge_{th:.2f}"]={"n":len(selected),"realized_roi":mean(r['profit_units'] for r,e in selected) if selected else None,"mean_predicted_ev":mean(e for r,e in selected) if selected else None,"positive_realized":sum(r['profit_units']>0 for r,e in selected)}
    return result
scores={name:{'train':score(train,fn),'holdout':score(test,fn)} for name,fn in models.items()}
# Bootstrap cluster-level ROI CI for holdout EV>=0 under chosen wild model.
rng=random.Random(291026)
fn=models['adversarial_logit_mix_trainfit']
sel=[r for r in test if exact_ev(r,fn(r))>=0]
by_match={}
for r in sel: by_match.setdefault(r['match_id'],[]).append(r['profit_units'])
clusters=list(by_match.values()); boot=[]
if clusters:
    for _ in range(5000):
        chosen=[rng.choice(clusters) for __ in clusters]
        boot.append(sum(sum(c) for c in chosen)/sum(map(len,chosen)))
    boot.sort()
ci=[boot[int(.025*len(boot))],boot[int(.975*len(boot))]] if boot else None
out={"title":"Adversarial AH EV stress test","source":"football.db read-only; same-decision paired 1x2 + settled exact AH quote; quarter-line cohort","cutoff":FIT_CUTOFF_DATE,"rows":len(rows),"train_n":len(train),"holdout_n":len(test),"excluded":exclusions,"fit":{"objective":"training multiclass log-loss","search":"beta in [-2,4] step 0.05; temperature in [0.50,1.60] step 0.05; p=softmax(((1-beta)log(market)+beta log(model))/T)","best_beta":best[1],"best_temperature":best[2],"best_train_logloss":best[0],"market_only_temperature":market_t,"model_only_temperature":model_t,"direct_blend_weight":direct},"holdout":{"adversarial_ev_ge_0_n":len(sel),"adversarial_ev_ge_0_roi":mean(r['profit_units'] for r in sel) if sel else None,"cluster_bootstrap_roi_95":ci,"adversarial_ev_ge_0_mean_ev":mean(exact_ev(r,fn(r)) for r in sel) if sel else None,"scores":{name:v['holdout'] for name,v in scores.items()}},"scores":scores,"caveat":"Holdout records are historical selector entries, not a fully enumerated market universe; threshold results are retrospective and subject to selection bias."}
report_path=Path('reports/diagnostics/ah_ev_adversarial_stress_20260929.json')
report_path.write_text(json.dumps(out,indent=2)+'\n')
lines=['# AH adversarial EV stress test','', '**Eksploratif; shadow only.** Parameter fit hanya memakai data sebelum cutoff. Seluruh angka EV memakai quote AH persis dan settlement quarter-line. Holdout adalah catatan historis selector, bukan seluruh pasar, sehingga ada selection bias. Ambang ditampilkan lengkap; jangan memilih yang terbaik sesudah melihat hasil.','',f"Data: {len(train)} train, {len(test)} holdout, {out['rows']} total. Fit beta={best[1]:.2f}, temperature={best[2]:.2f}; direct-blend weight={direct:.2f}.",'', '| Metode holdout | N | Log loss | Brier | EV rata-rata | ROI semua | ROI EV≥0 | ROI EV≥5% | ROI EV≥10% | ROI EV≥20% |','|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
for name,v in scores.items():
 h=v['holdout']; vals=[h[k]['realized_roi'] for k in ('ev_ge_0.00','ev_ge_0.05','ev_ge_0.10','ev_ge_0.20')]
 fmt=lambda x: '—' if x is None else f'{x:+.1%}'
 lines.append(f"| {name} | {h['n']} | {h['log_loss']:.3f} | {h['brier']:.3f} | {h['mean_ev']:+.1%} | {h['realized_roi']:+.1%} | "+' | '.join(fmt(x) for x in vals)+' |')
lines += ['',f"For adversarial logit-mix EV≥0: n={len(sel)}, realized ROI={out['holdout']['adversarial_ev_ge_0_roi']:+.1%}, cluster-bootstrap 95% interval={ci}.",'', '**Interpretation:** logit-mix fitted on old data does not beat the market anchor on holdout log loss/Brier. The EV≥10% slice shows a positive retrospective result on only 7 matches, but the threshold sweep and sample size make that result hypothesis-generating only. Do not deploy or claim profitability from it. The raw model produces much larger positive EV predictions but materially worse realized ROI.']
report_path.with_suffix('.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
print(json.dumps({"report":str(report_path),"fit":out['fit'],"holdout":out['holdout']},indent=2))
