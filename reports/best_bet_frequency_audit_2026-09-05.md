# Mengapa best bet jarang muncul

Audit read-only, 5 September 2026. Periode generate **16 Agustus–5 September WIB**. Satu prediksi terkini per pertandingan; ledger memakai observasi non-legacy terakhir di periode tersebut, sehingga arm pembanding dan regenerasi tidak dihitung dua kali.

Ada **315 pertandingan dengan prediksi tersimpan**, tetapi hanya **45 best bet (14,3%)**. Dari 280 pertandingan yang masuk ledger ekonomi, coverage-nya **16,1%**. Semua hasil ini berasal dari generate sebelum perbaikan terakhir; belum ada batch setelah perbaikan untuk menilai coverage logic terbaru.

| Hasil akhir tahap penyaringan | Pertandingan |
|---|---:|
| Analysis-only: melewati batas waktu prematch | 35 |
| Tidak ada kandidat setelah policy, gate, dan validasi quote | 124 |
| Ada kandidat, tetapi seluruh EV mentah tidak positif | 26 |
| Ada EV mentah positif, tetapi tidak lolos robust EV | 57 |
| Ada kandidat ekonomi layak, tetapi selector LLM gagal karena waktu | 28 |
| Best bet dipublikasikan | 45 |
| Total | 315 |

Tiga dari 35 analysis-only juga mencatat odds 1xBet tidak tersedia; alasan tumpang tindih itu tidak dihitung ulang. Cohort melintasi beberapa versi kebijakan; tabel ini menjelaskan frekuensi operasional yang tercatat, bukan eksperimen membandingkan mutu versi model.

## 1. Kandidat disaring berlapis sebelum DeepSeek

Policy saat ini mengecualikan `1x2`, `eu_handicap`, dan `double_chance` dari best bet, meski prediksi/value bet market tersebut masih dapat tampil. `double_chance` masih muncul dalam sebagian snapshot awal periode sebelum pengecualian berlaku.

Pada 280 pertandingan ledger:

- BTTS ditolak oleh exclusion per-match sebanyak 238 kali dan gate sekali. BTTS Yes memerlukan confidence **sebelum kalibrasi >=0,65**; BTTS No memerlukan edge >=3 pp, model probability >=58%, serta sinyal xGA atau histori BTTS. Confidence yang terlihat di UI setelah kalibrasi/haircut tidak identik dengan angka gate.
- AH ditolak exclusion per-match 165 kali dan gate 56 kali.
- O/U ditolak gate 122 kali, policy/exclusion 27 kali, dan quote tepat tidak tersedia 22 kali.

Hitungan tersebut per-market dan saling tumpang tindih pada pertandingan yang sama. Gate awal memutus kandidat sebelum robust EV dihitung. Karena itu, `edge` positif di log market tidak menjamin ada best bet; edge terhadap probabilitas pasar yang sudah di-de-vig juga berbeda dari EV pada odds yang benar-benar dibayar.

Sumber: `backend/core/betting_economics.py:97`, `backend/services/market_service.py:4996`, `backend/services/best_bet_economics_service.py:229`.

## 2. Robust EV menuntut margin yang cukup besar

Seluruh **225 kontrak kandidat** di cohort memakai `STATIC_FALLBACK` dengan radius L1 **0,10**. Rumus implementasi:

`robust_EV = EV_mentah - radius/2 × rentang_payoff - 0,005`

Syarat lolos: `robust_EV >= 0,02`. Untuk kontrak menang/kalah pada odds 1,80, ini berarti EV mentah minimal **11,5%**, bukan cukup lebih besar dari nol. Radius 0,10 adalah jarak L1 distribusi, bukan pengurangan probabilitas langsung sebesar 10 pp.

Contoh Jeju–Ulsan, Over 2.5 @1,79: EV mentah **+6,96%** menjadi robust EV **−2,49%**, sehingga ditolak. FC Seoul AH Home −0.25: EV mentah hanya **+0,67%**, meski edge log +4,3 pp; robust EV **−7,74%**.

225 kontrak direkonstruksi dari settlement vector, odds, dan radius yang disimpan, kemudian dievaluasi dengan fungsi produksi. Seluruh EV, robust EV, dan eligibility cocok dengan snapshot.

Untuk mengisolasi dampak aturan, tanpa menulis produksi atau memilih threshold baru:

- Konfigurasi tersimpan: **73 pertandingan** memiliki kandidat layak.
- Hanya penalty radius dihilangkan, buffer dan minimum EV tetap: **118**.
- Hanya minimum robust EV menjadi nol, radius/buffer tetap: **82**.

Ini menunjukkan kontribusi filter terhadap jumlah kandidat. Angka tersebut bukan estimasi profitabilitas dan bukan rekomendasi menurunkan threshold.

Sumber: `backend/core/betting_economics.py:157`, `backend/services/best_bet_uncertainty_service.py:16`.

## 3. Masalah pembagian waktu menghilangkan 28 kandidat yang sudah layak

Dari **73** pertandingan dengan kandidat lolos ekonomi, hanya **45** dipublikasikan. Seluruh **28** sisanya dicocokkan ke log selector pada timestamp keputusan (UTC dikonversi ke WIB):

- **21:** `LLM_DEADLINE_EXCEEDED`.
- **7:** `INSUFFICIENT_REMAINING_BUDGET`.

Tidak ada dari 28 kasus tersebut yang tercatat sebagai abstain sukarela DeepSeek karena kualitas kandidat. Contoh Al Hilal–Al Ahli (48595): preprocessing 11,429 detik; evidence LLM 79,365 detik; budget total 90 detik. Ketika selector best bet dipanggil, waktunya sudah habis. Log: `logs/backend.log:4402`.

Alur berjalan evidence LLM dahulu, ekonomi kemudian, lalu DeepSeek selector. Selector bertanda P0, tetapi reservasi di budget melindungi jumlah call/slot, **belum melindungi sisa waktu untuk tahap akhir**. Perbaikan hard deadline terakhir menghentikan tunggu berkepanjangan; ia belum mengubah urutan atau mencadangkan waktu selector. Dengan demikian akar masalah alokasi waktu masih perlu ditangani. Mengatasi transport tidak berarti pasti semua 28 akan menjadi pick: DeepSeek tetap dapat abstain secara sah.

Log pendukung tiap kasus ada di JSON audit, field `downstream_log`. Sumber alur: `backend/services/prediction_service.py:2474`, `backend/services/deepseek_best_bet_service.py:184`, `backend/core/prediction_llm_budget.py:128`.

## 4. Jalur evaluasi hasil belum memberi data ke estimator

Seluruh **716 row ledger** lintas waktu masih PENDING, termasuk no-bet yang memang tidak punya kontrak untuk diselesaikan. Yang bermasalah: **59 pick non-legacy** dan **166 pick legacy** masih pending padahal pertandingan sudah finished dan skor lengkap.

Fungsi settlement tersedia, tetapi satu-satunya pemanggil aplikasi yang ditemukan adalah CLI manual `backend.tools.settle_best_bet_economic_shadow`; tidak ditemukan pemanggil otomatis pada jalur hasil pertandingan atau cron aktif. Karena estimator hanya membaca SETTLED, sampel yang dipakainya tetap nol.

Menyelesaikan backlog saja **belum cukup** menghilangkan fallback: syarat estimator adalah 30 contoh per kontrak, atau 100 per market, atau 200 global. Backlog non-legacy baru 59, kontrak terbesar 13. Estimator q90 juga memakai error payoff satu pertandingan; kelayakannya sebagai ukuran ketidakpastian model perlu diaudit terpisah sebelum dijadikan alasan melonggarkan atau memperketat policy.

## Prioritas tindak lanjut

1. Lindungi waktu selector P0: sisihkan budget waktu untuk keputusan akhir, batasi evidence dengan deadline tahap yang lebih awal. Pertahankan validasi ekonomi dan hak abstain DeepSeek.
2. Hubungkan settlement ledger ke proses hasil pertandingan yang idempoten, lalu verifikasi backlog dan kualitas estimator sebelum mengaktifkan penyesuaian dari data.
3. Audit gate awal satu per satu pada input yang sama: fokus BTTS confidence gate, AH exclusion, dan O/U quote/edge gate. Perubahan policy perlu evaluasi periode berikutnya, bukan memilih threshold dari cohort ini.
4. Tampilkan alasan `NO_BET` secara jelas: data/temporal, gate, robust EV, atau kegagalan LLM. Alasan saat ini tersebar di snapshot/log; 28 kegagalan selector di atas bahkan tidak memiliki `Match.best_bet_suppressed` pada cache UI.

Tidak ada perubahan kode produksi, threshold, cron, ataupun database pada audit ini.

Reproduksi (sekitar satu detik, tanpa jaringan/provider):

```bash
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B -m reports.diagnostics.audit_best_bet_frequency
```

Output terperinci: [best_bet_frequency_audit_2026-09-05.json](best_bet_frequency_audit_2026-09-05.json).
