# Audit market Over/Under — 4 Oktober 2026

## Metode dan sumber

Audit ini membaca `football.db` **read-only**, tanpa menulis ke database dan tanpa
mengubah kode/konfigurasi produksi. Sumber tunggal: ledger `ou_forward_evaluations`
— snapshot keputusan O/U yang sudah dibekukan saat prediksi, dengan harga entry,
probabilitas model, probabilitas pasar (devig), dan hasil aktual.

Cakupan: **573 kontrak O/U settled** (WIN/LOSS), dua arm selector:
`production_exact_v1` (n=307) dan `production_canonical_v1` (n=266). Reproduksi:
`venv/bin/python reports/diagnostics/ou_audit_20261004.py` → `ou_audit_20261004.json`.

`model_probability` = P(arah terpilih); `entry_devig_implied_prob` = probabilitas
pasar (devig) untuk arah yang sama. `edge` = selisih keduanya (poin persentase).

## Ringkasan

| Metrik | Nilai |
|---|---|
| Semua pick settled | n=573, win 59,5%, **ROI −7,4%** |
| Brier model vs pasar (semua) | **0,2524 vs 0,2343** (pasar lebih baik) |
| Brier `production_exact_v1` | model 0,2441 vs pasar 0,2252 (+0,019) |
| Brier `production_canonical_v1` | model 0,2619 vs pasar 0,2448 (+0,017) |
| Edge ≥10pp | n=123, win **48,0%**, **ROI −12,8%** |
| Edge ≥15pp | n=62, win **37,1%**, **ROI −27,2%** |
| Edge <0 (model di bawah pasar) | n=214, win 67,8%, ROI −2,2% |
| Exact arm, line 2.5 | n=200, win 60,5%, **ROI +1,0%** |
| Exact arm, line 3.5 | n=107, ROI −10,3% |
| Pick terbuka (gated=0) | n=309, win 51,8%, **ROI −12,7%** |
| Pick ter-gate (gated=1) | n=264, win 68,6%, ROI −1,2% |

## 1. Probabilitas model masih kalah dari pasar

Pasar mengungguli distribusi model (Brier lebih rendah) di **kedua** arm, jadi
temuan audit 2 Oktober masih berlaku: `p_shadow = pasar`. Yang membaik: arm
`production_exact_v1` Brier 0,2441 vs `production_canonical_v1` 0,2619 — **exact
arm lebih terkalibrasi ~0,018 Brier**, konsisten dengan klaim "menuju baik", tapi
belum melewati pasar.

## 2. Edge yang diklaim model bersifat ANTI-prediktif (temuan utama)

Ini yang paling bertindak-lanjut. Semakin besar edge model-vs-pasar, semakin buruk
hasilnya — di kedua arm secara terpisah:

| Edge (model − pasar) | n | win | ROI |
|---|---:|---:|---:|
| < 0 | 214 | 67,8% | −2,2% |
| 0–3 pp | 70 | 60,0% | −8,6% |
| 3–6 pp | 85 | 57,6% | −11,8% |
| 6–10 pp | 81 | 56,8% | −7,4% |
| 10–15 pp | 61 | 59,0% | +1,7% |
| **≥ 15 pp** | **62** | **37,1%** | **−27,2%** |

Per arm, membelah pada tanda edge:

| Arm | edge ≥ 0 | edge < 0 |
|---|---|---|
| `production_exact_v1` | n=188, win 55,9%, ROI −8,3% | n=119, win **73,9%**, ROI **+5,6%** |
| `production_canonical_v1` | n=171, win 53,2%, ROI −13,0% | n=95, win 60,0%, ROI −11,9% |

Artinya: memilih kontrak karena model "lebih yakin dari pasar" **justru memilih
kontrak terburuk**. Ini bias seleksi + overconfidence, bukan sekadar miscalibration
acak. Di exact arm, pick yang modelnya **lebih konservatif dari pasar** (edge < 0)
justru satu-satunya kelompok yang positif (+5,6%).

## 3. Kalibrasi: overconfident monoton di ekor atas

| model_prob | n | model | realisasi | gap | ROI |
|---|---:|---:|---:|---:|---:|
| < 50% | 57 | 43,4% | 63,2% | −19,8 pp | **+13,5%** |
| 50–55% | 45 | 52,6% | 60,0% | −7,4 pp | +3,2% |
| 55–60% | 73 | 57,7% | 53,4% | +4,2 pp | −13,0% |
| 60–65% | 122 | 62,4% | 58,2% | +4,2 pp | −2,7% |
| 65–70% | 104 | 67,3% | 60,6% | +6,8 pp | −8,7% |
| 70–75% | 90 | 72,3% | 61,1% | +11,2 pp | −16,1% |
| ≥ 75% | 82 | 78,0% | 61,0% | +17,0 pp | −18,6% |

Di atas ~65%, realisasi **datar ~61%** tak peduli setinggi apa model percaya diri.
Model praktis tak punya informasi di ekor atas — tapi justru di situlah seleksi
mengirim taruhan (lihat §4). Sebaliknya, bucket keyakinan rendah terkalibrasi
terbalik dan paling menguntungkan.

## 4. Gate membuka tepat pada pick terburuk

| Kelompok | n | mean odds | mean model | mean pasar | win | ROI |
|---|---:|---:|---:|---:|---:|---:|
| Terbuka (gated=0) | 309 | 1,74 | 0,664 | 0,562 | 51,8% | **−12,7%** |
| Ter-gate (gated=1) | 264 | 1,46 | 0,608 | 0,662 | 68,6% | −1,2% |

Pick yang **terbuka** adalah pick di mana model mengklaim edge besar (model 0,664
vs pasar 0,562 = +10 pp) — dan itu yang kalah. Pick yang **ter-gate** adalah pick di
mana model justru di bawah pasar (0,608 vs 0,662) dan menang lebih sering. Gate
edge saat ini efektifnya membuka pintu ke kontrak yang paling over-priced oleh model.
(Catatan: `is_gated` juga berkorelasi dengan odds — lihat §5 — jadi ini bukan efek
kausal murni gate, tapi arahnya konsisten dengan §2.)

## 5. Line dan harga

- **Line 2.5** di arm terbaru: n=200, ROI **+1,0%** (≈ impas). **Line 3.5**:
  n=107, ROI **−10,3%** di arm yang sama (dan −10,2% di canonical). Beban terbesar
  ada di 3.5.
- **Entry odds < 1,5**: n=253, ROI **−11,6%** (favorit berat di O/U rugi).
  Odds 1,5–1,8 paling sehat (−1,7%); odds ≥ 2,1 positif tapi n sangat kecil.

## 6. Interpretasi dan batas

- Temuan §2–§3 saling menguatkan dan muncul di dua arm: **masalah utama O/U adalah
  kepercayaan diri probabilitas model di ekor atas**, yang menggeser seleksi ke
  kontrak mahal yang salah. Ini sejalan dengan audit 2 Oktober (EV publikasi −>
  hasil selisih −44,8 pp) tetapi kini terlihat langsung sebagai bentuk dosis-respons
  pada edge.
- Semua angka ini **historis lintas beberapa versi kode/kebijakan**; belum satu
  eksperimen tetap. Sampel ekor (edge ≥15, n=62) dan per-liga (n<15) tetap lemah.
- Tidak ada bukti kausal: seleksi berdasarkan edge menciptakan bias seleksi. Angka
  "edge <0 profitable" adalah korelasi, bukan jaminan aturan baru.

## 7. Rekomendasi (semua forward-measurable, tanpa ubah produksi)

1. **Shadow "shrink-to-market"** dengan `p_shadow = pasar + w·(model − pasar)`,
   `w ∈ {0; 0,25; 0,5}`, dipilih hanya dari train; evaluasi Brier + ROI forward.
   Arm exact saat ini sudah lebih baik; ukur apakah `w<1` menutup selisih Brier ke pasar.
2. **Kandidat gate berbasis edge**: pertimbangkan menahan kontrak **edge ≥ ~10–15 pp**
   (n=123, ROI −12,8%) sebagai shadow arm — diukur, bukan dipromosikan. Ini kebalikan
   dari intuisi "kejar edge besar" dan layak diuji eksplisit.
3. **Audit line 3.5 terpisah**: jika 3.5 tetap −10% pada korpus exact yang lebih besar,
   ini kandidat kuat untuk arm `SUPPRESS 3.5` (sudah ada `OU_SUPPRESS_LINES=3.5` aktif).
4. **Pisahkan evaluasi per arm** di monitor agar `production_exact_v1` (yang lebih
   terkalibrasi) tidak tercampur `production_canonical_v1` lama.
5. **Jangan buka coverage / longgarkan gate** atas dasar EV mentah — konsisten dengan
   keputusan 2 Oktober.

## 8. Eksekusi shadow arm `ou_edge_ceiling_v1` — hasil **negatif** (koreksi §2)

Rekomendasi §2 dieksekusi sebagai **shadow arm terukur** (bukan produksi):
ambil kontrak O/U hanya jika `edge ≤ C`; `C` dipilih dari train (ROI train
terbesar), dibekukan, dievaluasi di holdout kronologis `2026-09-20`.

| | train (n=503) | holdout (n=70) |
|---|---:|---:|
| Take-all | ROI −5,6% | ROI −20,1% (win 48,6%) |
| Frozen `C=3pp` | ROI **−1,6%** (n=254) | ROI **−22,0%** (n=30) |

Ceiling **tidak generalisasi**: di train ia tampak memperbaiki (−5,6% → −1,6%),
tapi di holdout justru sedikit lebih buruk dari take-all. Pengecekan per-arm
menjelaskan kenapa: efek edge terkonsentrasi di `production_exact_v1` (arm lama,
**0 baris holdout**), sedangkan di `production_canonical_v1` (seluruh holdout)
layar nyaris netral (ROI −20,1% → −20,1%). Jadi efek "edge anti-prediktif" yang
tajam di §2 adalah **confound arm↔waktu**, bukan sinyal yang dapat dipasang.

**Keputusan:** tolak promosi `ou_edge_ceiling_v1`. Simpan sebagai shadow yang
dijalankan ulang tiap ada baris baru; angka holdout bertambah tanpa refit.
Rekomendasi §2 di §7 direvisi: hipotesis edge **belum** terverifikasi forward.

Dihasilkan: `backend/tools/ou_edge_ceiling_shadow.py` (read-only, importable),
`tests/test_ou_edge_ceiling_shadow.py` (4 test), `ou_edge_ceiling_shadow_20261004.json`,
dan didaftarkan ke `run_ou_forward_monitor.sh`.

## Batas artefak

Audit ini tidak mengubah kode prediksi, konfigurasi, gate, maupun tabel apa pun.
Artefak baru: `ou_audit_20261004.py` (skrip read-only), `ou_audit_20261004.json`
(angka lengkap), `backend/tools/ou_edge_ceiling_shadow.py` + test + JSON-nya, dan
dokumen ini.
