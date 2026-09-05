"""Build a standalone, offline comparison preview from completed rerun reports."""
import csv
import json
from pathlib import Path

OUT=Path(__file__).resolve().parent/'ou_rerun_2026-08-15_to_2026-09-04'

TEMPLATE=r'''<!doctype html>
<html lang="id"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Perbandingan O/U · 15 Agustus–4 September 2026</title>
<style>
:root{font-family:system-ui,sans-serif;color:#17283c;background:#f3f6fa}body{max-width:1450px;margin:auto;padding:30px}h1{font-size:28px;margin-bottom:8px}p{line-height:1.6}a{color:#175ca5}.note{background:#fff4d8;border-left:4px solid #b97a00;padding:14px 18px;border-radius:5px}.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin:24px 0}.card{background:white;padding:20px;border:1px solid #dce4ed;border-radius:10px}.big{font-size:30px;font-weight:700;display:block}.small{font-size:13px;color:#526579}label{display:inline-flex;gap:8px;align-items:center;margin:5px 12px 5px 0}input,select{font:inherit;padding:9px;border:1px solid #b8c8d8;border-radius:5px}input[type=checkbox]{width:17px;height:17px}.table{overflow:auto;background:white;border:1px solid #dce4ed;border-radius:8px}table{border-collapse:collapse;width:100%;white-space:nowrap;font-size:13px}th,td{text-align:left;padding:11px;border-bottom:1px solid #e4eaf1}th{background:#eaf0f7;position:sticky;top:0}td small{display:block;color:#526579}tr.changed{background:#fff8e8}.loss{color:#aa2535}.win{color:#166949}footer{margin:25px 0;color:#526579}@media(max-width:700px){body{padding:16px}.cards{grid-template-columns:1fr}h1{font-size:23px}}
</style>
<h1>Perbandingan prediksi Over/Under</h1>
<p>15 Agustus–4 September 2026 · <span id="total"></span> pertandingan · Rerun Python offline</p>
<div class="note"><b>Rekonstruksi retrospektif.</b> Input historis lengkap tidak tersedia. Dua versi rerun memakai input yang sama; versi smile/logit hanya mengembalikan koreksi probabilitas lama. Seluruh input memiliki provenance waktu yang belum lengkap. Hasil ini belum membuktikan performa pada periode baru. Prediksi production tidak ditimpa.</div>
<div class="cards" id="cards"></div>
<p class="small" id="quality"></p>
<p><a href="comparison.md">Laporan dan batas interpretasi</a> · <a href="comparison.csv" download>Unduh CSV</a> · <a href="verification.json">Verifikasi</a></p>
<label>Cari <input id="search" type="search" placeholder="Tim atau liga"></label>
<label>Input <select id="qualityFilter"><option value="">Semua</option><option value="RECONSTRUCTED_INPUTS_AVAILABLE">Lambda kedua tim tersedia</option><option value="DEFAULT_LAMBDA_INPUT">Ada input lambda default</option></select></label>
<label>Periode <select id="week"><option value="">Semua minggu</option><option value="1">15–21 Agustus</option><option value="2">22–28 Agustus</option><option value="3">29 Agustus–4 September</option></select></label>
<label><input id="changed" type="checkbox">Hanya pick/gate berubah pada input sama</label>
<p id="count" class="small" aria-live="polite"></p>
<div class="table"><table><thead><tr><th>Tanggal / pertandingan</th><th>Input</th><th>Pick lama tersimpan</th><th>Rerun smile/logit</th><th>Rerun canonical terbaru</th><th>Odds terbaru</th><th>Hasil terbaru</th><th>P/L terbaru</th></tr></thead><tbody id="rows"></tbody></table></div>
<footer>Probabilitas ditampilkan terpisah dari confidence. Semua pick, termasuk gated, ditampilkan. P/L = simulasi 1 unit per pick pada odds exact-line valid; bukan ROI Best Bet. Filter hanya mengubah daftar pertandingan, bukan kartu ringkasan. Tidak ada threshold yang disetel dari hasil ini.</footer>
<script>
const data=__DATA__;
const summary=data.summary, all=summary.groups.all_reconstructed;
const fmt=(v,d=2)=>v==null||v===''?'—':Number(v).toFixed(d);
const pct=v=>v==null||v===''?'—':fmt(Number(v)*100)+'%';
document.getElementById('total').textContent=summary.completed;
const labels={old:'Hasil lama tersimpan',legacy_reconstructed:'Rerun smile/logit lama',latest:'Rerun canonical terbaru'};
for(const arm of Object.keys(labels)){
 const s=all.all_available[arm],m=all.matched_quotes[arm];
 const c=document.createElement('div');c.className='card';
 const label=document.createElement('div');label.textContent=labels[arm];
 const n=document.createElement('span');n.className='big';n.textContent=fmt(s.hit_pct)+'%';
 const detail=document.createElement('div');detail.className='small';detail.textContent=`${s.wins}/${s.n} benar, termasuk gated. ROI pada ${m.n} fixture berodds yang sama: ${fmt(m.roi_pct)}%.`;
 c.append(label,n,detail);document.getElementById('cards').append(c);
}
document.getElementById('quality').textContent=`Input lambda kedua tim tersedia: ${summary.quality.RECONSTRUCTED_INPUTS_AVAILABLE||0}; ada input default: ${summary.quality.DEFAULT_LAMBDA_INPUT||0}. Pada input sama: ${all.new_pick_changed_vs_legacy_same_input} pick dan ${all.new_gate_changed_vs_legacy_same_input} gate berubah.`;
function render(){
 const search=document.getElementById('search').value.toLocaleLowerCase(), quality=document.getElementById('qualityFilter').value,week=document.getElementById('week').value,changed=document.getElementById('changed').checked;
 const selected=data.rows.filter(r=>{
  const date=r.match_date.slice(0,10),w=date<='2026-08-21'?'1':date<='2026-08-28'?'2':'3';
  const difference=r.latest_selection!==r.legacy_reconstructed_selection||r.latest_gated!==r.legacy_reconstructed_gated;
  return (!search||(r.fixture+' '+r.league).toLocaleLowerCase().includes(search))&&(!quality||r.quality===quality)&&(!week||w===week)&&(!changed||difference);
 }).sort((a,b)=>a.match_date.localeCompare(b.match_date)||a.fixture.localeCompare(b.fixture));
 const target=document.getElementById('rows');target.replaceChildren();
 for(const r of selected){
  const tr=document.createElement('tr');
  if(r.latest_selection!==r.legacy_reconstructed_selection||r.latest_gated!==r.legacy_reconstructed_gated)tr.className='changed';
  const cell=(main,sub)=>{const td=document.createElement('td');td.textContent=main;if(sub){const sm=document.createElement('small');sm.textContent=sub;td.append(sm);}tr.append(td);return td;};
  cell(r.fixture,r.match_date.slice(0,16)+' · '+r.league);
  cell(r.quality==='RECONSTRUCTED_INPUTS_AVAILABLE'?'Lambda tersedia':'Ada default');
  for(const arm of ['old','legacy_reconstructed','latest']){
   const td=cell(r[arm+'_selection']||'—',`p=${pct(r[arm+'_model_probability'])} · ${r[arm+'_gated']==='True'?'GATED':'tidak gated'}`);
   td.title=r[arm+'_gate_reason']||r[arm+'_economics_status']||'';
  }
  cell(fmt(r.latest_entry_odds,3));
  const actual=r.latest_actual==='1',outcome=cell(r.latest_actual===''?'—':actual?'WIN':'LOSS');outcome.className=actual?'win':'loss';
  cell(fmt(r.latest_pnl,3));target.append(tr);
 }
 document.getElementById('count').textContent=`Menampilkan ${selected.length} dari ${data.rows.length} pertandingan.`;
}
for(const id of ['search','qualityFilter','week','changed'])document.getElementById(id).addEventListener('input',render);
render();
</script></html>'''


def main():
    data={'summary':json.loads((OUT/'comparison.json').read_text()),'rows':list(csv.DictReader((OUT/'comparison.csv').open()))}
    encoded=json.dumps(data,ensure_ascii=False).replace('<','\\u003c')
    (OUT/'preview.html').write_text(TEMPLATE.replace('__DATA__',encoded))
    print(OUT/'preview.html')


if __name__=='__main__':main()
