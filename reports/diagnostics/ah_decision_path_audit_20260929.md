# Audit jalur keputusan Asian Handicap — 29 September 2026

## Cakupan dan cara hitung

Audit ini membaca `football.db` tanpa mengubah data. Populasi utama adalah 462
baris unik `ah_forward_evaluations` dengan arm `target_matched_exact_v2`,
`entry_status=VALID`, dan `settlement_status=SETTLED` (15 Agustus–26 September
2026). Semua quote masuk berada sebelum kickoff. Nilai profit menggunakan odds
masuk yang dibekukan dan hasil settlement AH, termasuk half-win/half-loss.

Untuk mengaudit EV model pada garis ±0,25, 412 dari 417 baris mempunyai Prediction
AH dan 1X2 dari keputusan yang sama (selisih `created_at` kurang dari satu detik),
serta peluang 1X2 yang dapat dibaca dari reasoning. Kelima baris lain tidak
dipaksakan ke kohort ini. `model_probability` AH adalah *effective cover*,
sedangkan `P(draw)` dari prediksi 1X2 satu keputusan. Identitasnya pada garis
seperempat:

```text
P(effective cover) = P(picked side wins) + 0.25 P(draw)  untuk -0.25
P(effective cover) = P(picked side wins) + 0.75 P(draw)  untuk +0.25
EV taruhan 1 unit = odds × P(effective cover) − 1
                    + (0.5 − 0.25 × odds) × P(draw)
```

Peluang seri pada reasoning dibulatkan ke 0,1 poin persentase. Sebagai pemeriksaan,
effective cover yang dihitung dari 1X2 berbeda rata-rata sekitar 0,08 poin
persentase dari nilai AH yang dibekukan. Pada 17 baris shadow yang memilih kontrak
dan odds identik, EV rekonstruksi berbeda rata-rata 0,0007 unit dari
`price_aware_expected_profit` yang dibekukan (maksimum 0,0026 unit).

## Jejak kontrak dan quote

- Semua 462 baris memiliki perspektif garis Home yang konsisten dengan sisi dan
  garis pilihan (`Home: line`, `Away: -line`).
- 423 baris memiliki quote fisik `match_odds` 1xBet untuk garis dan sisi persis
  dalam lima menit sebelum snapshot. **423/423 harga cocok persis** dengan
  `entry_odds`; usia quote maksimum 0,021 detik. Pada 39 baris lainnya arsip
  fisik tidak ditemukan dalam jendela itu; harga beku ledger tetap tersedia.
- Pada 379 dari 412 baris rekonstruksi EV dengan quote fisik terverifikasi,
  rata-rata EV model +2,4% sedangkan ROI nyata −16,3%. Dengan demikian selisih
  model dan hasil tidak bergantung pada 33 baris tanpa arsip fisik di subkohort.

## Edge kartu versus EV taruhan

Kartu produksi di `market_service.py` menghitung `edge_ah = model_pct -
implied_pct` setelah memilih quote persis. Itu adalah selisih probabilitas
terhadap referensi pasar yang telah dihilangkan marginnya, bukan EV pada harga
taruhan 1xBet. Selector `ah_margin_surface.py` sebenarnya menghitung seluruh
peluang settlement dan `expected_profit` pada odds yang sama, tetapi arm target
memeringkat kandidat berdasarkan jarak garis dari target; EV tersebut tidak
menentukan pilihan kartu atau gate edge produksi. Jalur Best Bet yang lebih baru
membangun kontrak settlement tersendiri dan menilai EV exact quote.

| Kohort ±0,25 | N | Rata-rata EV model | ROI nyata |
|---|---:|---:|---:|
| Semua pasangan satu keputusan | 412 | +2,8% | −14,9% |
| Edge kartu positif | 213 | +23,0% | −18,5% |
| Odds masuk ≥2,00 | 124 | +37,9% | −29,4% |
| Odds masuk ≥2,00, tidak gated | 67 | +39,4% | −31,9% |
| Quote fisik terverifikasi | 379 | +2,4% | −16,3% |
| Quote fisik terverifikasi, odds ≥2,00 | 113 | +37,0% | −33,8% |

Pada 41 dari 213 kartu ber-edge positif, edge melebihi +0,5 poin persentase
tetapi EV model kurang dari −0,5% pada odds masuk. Semua 41 juga punya
`P(effective cover) < 1/odds`: membandingkan model dengan harga tanpa margin
menandai value ketika harga taruhan sendiri belum cukup. Kelompok 41 itu punya
ROI nyata +0,4%, sehingga *mismatch* ukuran edge ini **terbukti sebagai masalah
klasifikasi ekonomi**, tetapi **bukan penjelasan utama kerugian yang teramati**.
Empat mismatch lain muncul tanpa ambang 0,5% ketika `P(effective cover) > 1/odds`
namun EV tetap negatif, akibat settlement seperempat bola pada odds di atas 2.

Selisih terbesar berasal dari kalibrasi peluang saat model sangat menyimpang
dari harga 1xBet. Pada 124 kontrak odds ≥2,00, rata-rata effective cover model
51,4%, sedangkan skor effective cover aktual 30,6%. Ke-124 kontrak ini hanya
30,1% dari pasangan audit tetapi menyumbang 59,4% kerugian unit bersihnya.
Keuntungan nyata rata-rata
lebih rendah 17,7 poin persentase daripada EV yang diharapkan model pada seluruh
412 pasangan; bootstrap berpasangan per pertandingan memberi interval 95%
sekitar −26,8 sampai −9,2 poin. Ini selisih prediksi-versus-hasil, bukan uji
kausal bahwa satu fitur tertentu salah. Contoh ekstrem: ledger #493, Away +0,25
@8,80 pada Fulham–AFC Wimbledon, model memperkirakan Away 31,4% dan seri 26,0%,
sementara odds 1X2 untuk Home memberi implied 80,4%; kartu AH itu *gated* dan
akhirnya kalah 3–0. Contoh ini memperlihatkan besarnya ketidaksepakatan model
dengan pasar, bukan bukti bahwa quote berasal dari garis lain.

Sebanyak 35 dari 462 `entry_devig_implied_prob` kosong karena guard di
`ah_forward_evaluation_service.py` menolak referensi AH yang melebihi
`1/entry_odds`. **Guard itu memakai asumsi yang keliru untuk probabilitas
effective cover pada kontrak dengan refund.** Semua 35 odds-nya di atas 2,00;
34 berada di ±0,25 dan satu di +0,75. Pada odds di atas 2,00, bahkan batas
*fair* effective cover untuk ±0,25 dapat lebih besar dari `1/odds` karena
setengah stake pada hasil seri dikembalikan. Contoh matematis: odds 3,00 dan
peluang seri 25% mempunyai batas fair effective cover 35,42%, di atas
`1/3 = 33,33%`. Jadi 35 nilai kosong ini **bukan bukti bahwa quote odds salah**;
validitas referensi pasar harus dinilai dari distribusi hasil atau pasangan
harga yang sesuai, bukan dari perbandingan biner tersebut. Seluruh 35 kartu
tetap melaporkan edge positif, odds rata-rata 3,99, dan ROI −48,1%, tetapi
angka ini tidak membuktikan guard sebagai penyebab kerugian. `model_edge`
historis juga memiliki ketidakjelasan satuan, sehingga audit EV di atas tidak
menggunakannya.

## Gate dan publikasi Best Bet

Pada 171 baris valid settled yang masih terhubung ke Prediction berlabel
`model_margin_direction_v1`, 62 gated dan 139 hard-excluded dari Best Bet
(alasan dapat tumpang tindih; yang terbanyak `NEGATIVE_REAL_EDGE` 87 dan
`AWAY_MINUS_QUARTER` 69). Masih ada 32 baris yang lolos hard gate. Masing-masing
171 pertandingan mempunyai snapshot keputusan Best Bet produksi: 117 memilih
market lain, 54 `NO_BET`, dan **nol** payload kandidat berisi AH. Jadi nol
publikasi AH di kohort ini tidak dapat diartikan sebagai AH kalah peringkat
ekonomi dari market lain.

Penyebab historisnya adalah kartu AH memakai `{side, line}`, sementara pemeriksa
kontrak Best Bet lama lebih dahulu meminta `prediction`; seluruh AH ditolak sebagai
`OUTSIDE_DISPLAYED_MARKETS`. Perbaikan `side`/`line` sudah ada di working tree
dan diuji, tetapi database saat audit belum mempunyai baris baru dengan marker
`ah_candidate_contract_version=side_line_v1` maupun
`model_edge_capture_version=explicit_units_v1`. Hasil publikasi setelah perbaikan
belum dapat dinilai. Atribusi versi kebijakan pada 171 baris lama memakai link
Prediction yang dapat diganti; label itu bukan field beku di ledger lama.

## Kesimpulan tindakan

1. **Masalah terukur paling besar:** probabilitas model pada quote AH berodds
   tinggi terlalu optimistis dibanding hasil. Gate mengurangi eksposur, tetapi
   67 kontrak odds ≥2,00 yang tidak gated masih memiliki ROI −31,9% pada kohort
   ±0,25. Ini memerlukan validasi forward sebelum threshold baru dipasang.
2. **Masalah ukuran keputusan:** edge kartu terhadap referensi tanpa margin
   tidak identik dengan EV pada odds masuk. Simpan dan tampilkan EV settlement
   exact quote sebagai ukuran ekonomi, dengan unit dan sumber referensi eksplisit.
   Koreksi juga guard `implied <= 1/odds` pada ledger agar effective cover yang
   sah tidak dibuang hanya karena kontraknya memiliki refund.
3. **Masalah publikasi historis:** AH absen dari daftar kandidat karena mismatch
   format kontrak, bukan karena ranking. Perbaikan kode saat ini perlu dinilai
   melalui ledger forward baru; jangan mengubah keputusan lama secara retroaktif.

Audit ini tidak mengubah selector, gate, odds, atau database. Data hanya berasal
dari 1xBet dan periode yang pendek; tidak ada distribusi margin penuh yang
dibekukan untuk seluruh baris historis. Rumus ±0,25 di atas adalah rekonstruksi
yang dibatasi pada pasangan prediksi satu keputusan dan telah dicek terhadap
shadow yang menyimpan EV.
