# Temuan akar masalah Asian Handicap — 29 September 2026

## Keputusan saat ini

**Jangan promosikan EV/calibration baru atau sinyal AH berodds tinggi ke produksi.**
Backtest kronologis belum menunjukkan bahwa model menambah nilai atas baseline
pasar, dan besar EV model tidak berurutan dengan hasil aktual. Pertahankan hasil
kalibrasi sebagai shadow diagnostic sambil mengumpulkan quote masuk dan quote
penutupan yang benar-benar berpasangan.

Ini keputusan untuk tidak melakukan cutover, bukan kesimpulan bahwa semua taruhan
AH harus selalu dimatikan. Data historis yang tersedia belum membenarkan aturan
taruhan pengganti.

## Populasi yang harus dibedakan

- Ledger `target_matched_exact_v2` mempunyai **462** quote valid dan settlement
  selesai. Ini mencakup kandidat yang lolos dan yang ditandai gated; bukan 462
  taruhan Best Bet yang diterbitkan.
- Hanya **12** baris ledger itu yang memiliki `best_bet_selected=true`.
  Keduabelasnya berstatus tidak gated dan hard-eligible, tetapi ini tetap sampel
  kecil yang mencakup pick historis, bukan ukuran performa kebijakan yang stabil.
- Kohort kalibrasi ±0,25 mempunyai **412** prediksi AH/1x2 yang berasal dari
  keputusan sama. Holdout kronologisnya **163** baris, semuanya pada line pilihan
  −0,25. Holdout ini menguji prediksi dan quote ledger; ia bukan daftar seluruh
  kesempatan pasar.

## Temuan terukur

### 1. EV terlalu optimistis saat harga panjang

Pada 163 holdout, raw model memperoleh log loss **1,062** dan ROI **−12,9%**;
anchor pasar 1x2 memperoleh log loss **1,023**. Pembagian menurut odds memperlihatkan
gap yang memburuk:

| Odds quote | N | Raw EV model | ROI aktual |
|---|---:|---:|---:|
| <1,80 | 82 | −17,0% | −7,9% |
| 1,80–2,20 | 44 | +1,0% | −4,8% |
| 2,20–3,00 | 23 | +24,3% | −24,8% |
| ≥3,00 | 14 | +75,4% | −47,6% |

Untuk semua 55 quote berodds ≥2, EV mentah rata-rata **+31,3%**, tetapi ROI
**−22,6%**. Ini bukti kuat bahwa probabilitas effective-cover/EV model terlalu
agresif di ekor odds tinggi pada sampel ini. Ini belum mengidentifikasi fitur
penyebabnya.

Uji transformasi log-probabilitas yang dilatih di periode lama juga tidak
menyelesaikannya: campuran terbaik (bobot model 0,30; temperature 0,70) mendapat
holdout log loss **1,033**, masih lebih buruk daripada anchor pasar **1,023**.
Campuran dengan EV ≥0 menghasilkan ROI **−15,5%** pada 84 baris.

### 2. EV tidak mengurutkan kualitas taruhan dengan baik

Pada holdout, bucket raw EV 0–10% berisi 13 taruhan dengan ROI +28%, tetapi bucket
10–25% berisi 17 taruhan dengan ROI −41,4%; bucket 25–50% berisi 18 taruhan dengan
ROI −18,6%; dan bucket >50% berisi 9 taruhan dengan ROI −40,8%. Sampel per bucket
kecil, tetapi polanya menolak penggunaan ranking EV saat ini sebagai ranking
kepercayaan.

### 3. Pick Best Bet bertanda terpilih sangat sedikit dan hasilnya buruk

Dari 12 baris `best_bet_selected=true`, hanya **2** settlement yang memberi profit
positif. Total profit **−6,697 unit** atau ROI **−55,8%**. Delapan dari 12 memakai
fallback quote line. Kerugian juga terjadi pada empat baris tanpa fallback, jadi
data ini tidak cukup untuk menyalahkan fallback sendiri. **N=12 terlalu kecil**
untuk menilai kebijakan dengan presisi, tetapi cukup untuk tidak mengiklankan
hasilnya sebagai validasi keberhasilan.

Kesebelas dari 12 baris tidak memiliki implied-probability penutupan yang dapat
dipakai menghitung CLV; satu baris hanya memiliki closing odds tanpa closing
probability. Jadi kita belum dapat membedakan seberapa banyak kerugian berasal
dari estimasi model dan seberapa banyak dari pergerakan harga setelah entry.

### 4. Hasil seri ikut menekan line −0,25, tetapi bukan penjelasan utama

Pada holdout, **47/163 (28,8%)** match berakhir seri. Model memperkirakan peluang
seri rata-rata 25,2%, sedangkan anchor pasar 25,0%; keduanya sedikit di bawah
frekuensi aktual dan Brier untuk kejadian seri hampir sama (0,2064 vs 0,2066).
Setiap seri pada line −0,25 menghasilkan half-loss. Kelebihan sekitar 5,9 seri
dibanding rata-rata prediksi berarti kira-kira 2,9 unit kerugian tambahan dari
settlement seri. Ini faktor sekunder; ia tidak menjelaskan seluruh gap ROI.

### 5. Data kandidat dan data pick publikasi pernah tercampur

Audit keputusan sebelumnya menemukan bahwa pada 171 baris yang tertaut ke kebijakan
arah `model_margin_direction_v1`, tidak ada satupun yang ditandai sebagai final
Best Bet terpilih. Dengan demikian angka ledger 462 atau 412 tidak boleh disebut
“win rate Best Bet” tanpa filter publikasi. Dua belas baris terpilih di atas
berasal dari cakupan historis yang berbeda dan tidak membuktikan performa kebijakan
arah yang lebih baru.

## Implikasi operasional

1. Pisahkan metrik dashboard/report menjadi `selected & ungated`, kandidat
   `ungated`, serta kandidat `gated`/shadow. Jangan gabungkan ROI mereka.
2. Jangan meloloskan taruhan hanya karena edge probabilitas positif atau EV sangat
   tinggi. Revalidasi distribusi margin untuk odds ≥2, khususnya ≥3, secara
   kronologis dan pada quote persis.
3. Pastikan quote penutupan tersimpan untuk pick terpilih agar CLV dapat
   membedakan kesalahan harga dari kesalahan probabilitas.
4. Jangan mengubah arah atau ambang berdasarkan bucket holdout yang kecil. Kumpulkan
   forward sample baru dengan definisi pick/quote/settlement yang konsisten.

## Batas bukti

Sumber harga dominan adalah 1xBet; holdout berupa sampel ledger yang diseleksi oleh
pipeline, bukan universe semua AH market. Subset odds tinggi dan 12 pick final
berukuran kecil. ROI adalah hasil historis, bukan jaminan performa ke depan.

## Artefak terkait

- [Kalibrasi exact-quote EV](ah_exact_ev_calibration_20260929.md)
- [Stress test adversarial](ah_ev_adversarial_stress_20260929.md)
- [Audit decision path](ah_decision_path_audit_20260929.md)
- [Perbandingan sisi mirror](ah_forward_mirror_comparison_20260929.md)
