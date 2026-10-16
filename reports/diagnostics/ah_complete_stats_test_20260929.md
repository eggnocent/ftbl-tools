# Uji AH dengan statistik pertandingan lengkap

Semua analisis dijalankan Python-only dengan `sqlite3` mode read-only dan fungsi settlement AH proyek.
Statistik hasil akhir (xG, shots, possession, corners) hanya dipakai untuk diagnosis setelah pertandingan; tidak menjadi fitur prediksi.

## Cakupan

- Ledger settled yang memiliki baris `match_statistics`: **163**.
- Lengkap untuk possession, shots, shots on target, dan corners: **162**.
- Kedua nilai xG tersedia: **132**.
- Pasangan ledger ke harga fisik 1xBet pada line dan odds persis, dalam 5 menit sebelum snapshot: **153**.
- Rentang tanggal pasangan exact: 2026-08-16 00:30:00.000000 – 2026-09-19 22:00:00.000000.

## Uji berpasangan: pick model vs favorit 1xBet pada quote/line yang sama

Unit adalah satu taruhan per match. Favorit berarti sisi dengan odds lebih pendek pada quote AH fisik yang sama.
Semua settlement memakai odds masing-masing sisi, termasuk half-win/half-loss.

| Strategi | N | ROI | Positive-profit settlements |
|---|---:|---:|---:|
| Pick model | 153 | -12.7% | 85 |
| Favorit bookmaker, quote/line sama | 153 | -2.5% | 95 |
| Selisih favorit − model / match | 153 | +10.2% | bootstrap 95% [-0.04039869281045752, 0.24422549019607842] |

Model memilih sisi underdog menurut harga pada **48 / 153** quote berpasangan. Dalam subset itu ROI pick model -24.8%, sedangkan favorit pada quote yang sama +7.7%; selisih rata-rata +32.5% per match (bootstrap 95% [-0.10911458333333335, 0.7649166666666667]).
Pada 40 kasus underdog yang punya xG, xG sisi pilihan model lebih tinggi hanya pada **9**; rata-rata selisih xG dari perspektif sisi pilihan model **-0.79**.

Perbandingan waktu berurutan:

| Periode | N | ROI model | ROI favorit quote sama | Favorit − model |
|---|---:|---:|---:|---:|
| 70% pertandingan terdahulu | 107 | -11.7% | -1.7% | +10.0% |
| 30% terbaru | 46 | -15.0% | -4.3% | +10.7% |

## Referensi pasar lebih luas

Untuk memberi konteks dengan lebih banyak match, dibentuk satu quote per fixture dari match selesai yang punya statistik inti lengkap. Skrip memilih quote 1xBet pre-kickoff terbaru per line (maksimum 7 hari), lalu memilih line yang peluang Home tanpa margin-nya paling dekat 50% dan mengevaluasi sisi dengan odds lebih pendek. Hasil: **589** match, **544** dengan xG, tanggal 2026-02-28 19:30:00 – 2026-09-19 22:00:00.000000; ROI favorit pasar **-2.5%**.
Rentang umur quote rata-rata 15.9 jam. Ini kontrol pasar kasar; aturan memilih line seimbang tidak identik dengan line prediksi model.

| Odds favorit | N | ROI |
|---|---:|---:|
| <1,70 | 193 | -1.5% |
| 1,70–2,00 | 396 | -3.0% |

## Kesimpulan dan batas bukti

Temuan terkuat: kerugian pick model terkonsentrasi saat model mengambil underdog berlawanan dengan sisi yang dihargai lebih pendek oleh 1xBet; pada match itu, statistik xG akhir juga lebih sering berpihak ke market favorite. Polanya tetap searah pada split kronologis lama/baru. Namun interval bootstrap berpasangan mencakup nol dan subset underdog hanya 48 match, jadi ini hipotesis kuat untuk forward test, bukan dasar mengganti selector secara otomatis.

Keputusan: jangan promosikan kebijakan AH yang memilih high-odds/underdog berdasarkan EV model sekarang. Rekam prediction-vs-market side, exact odds dua sisi, dan closing quote untuk forward sample baru. Market favorite di sini adalah benchmark diagnostik pada bookmaker yang sama; ia bukan strategi yang terbukti profit.

Batas penting: ledger dengan statistik akhir berisi 163 match, tetapi hanya 7 dari 153 pasangan quote exact berada setelah 9 September; kohort same-decision ±0,25 yang juga memiliki statistik bahkan hanya punya 6 match pada holdout terbaru. Jadi metrik xG di sini bersifat penjelasan pascapertandingan, bukan validasi prediksi statistik OOS. Referensi luas 589 match menggunakan pemilihan line netral yang berbeda dari target model.
