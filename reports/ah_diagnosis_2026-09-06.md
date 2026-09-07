# Diagnosis Asian Handicap — generate 6 September 2026 WIB

49 prediksi prapertandingan. Match 46500 yang digenerate ulang setelah kickoff tidak masuk. Data dibaca dari prediksi tersimpan, 49 snapshot selector, dan skor akhir database; tidak ada perubahan model atau generate ulang.

## Hasil

15 menang penuh, 7 menang separuh, 4 kalah separuh, 23 kalah penuh. Persentase 44,9% menghitung 22 hasil positif dari 49 pilihan, bukan 22 kemenangan penuh.

| Kelompok | N | Menang penuh | Menang separuh | Kalah separuh | Kalah penuh | Hasil positif |
|---|---:|---:|---:|---:|---:|---:|
| Margin model <0,5, pilih underdog +line | 32 | 7 | 7 | 1 | 17 | 43,8% |
| Margin model ≥0,5, pilih favorit -line | 17 | 8 | 0 | 3 | 6 | 47,1% |
| Home +0,25 | 17 | 2 | 4 | 0 | 11 | 35,3% |
| Lolos gate | 21 | 9 | 0 | 3 | 9 | 42,9% |
| Terkena gate | 28 | 6 | 7 | 1 | 14 | 46,4% |

## Penjelasan yang didukung bukti

Selector market_service.py memilih tim dengan expected margin lebih lemah apabila |margin|<0,50, dengan line positif untuk perlindungan seri. Seluruh 32 pilihan positif kemarin berasal dari cabang tersebut. Perlindungan +0,25 hanya memberi menang separuh saat seri; tim kalah satu gol tetap kalah penuh. Di 27 hasil negatif, 23 tim pilihan kalah dan empat seri. Sebanyak 44/49 line adalah ±0,25; tidak ada tim pilihan yang menang di lapangan tetapi kontraknya merugi.

Contoh: Hertha–Magdeburg margin model +0,271 (Home lebih kuat) menghasilkan Away +0,25; skor 2–1, kalah. Kawasaki–Shimizu margin +0,256 menghasilkan Away +0,25; skor 3–1, kalah. Osnabruck–Braunschweig margin +0,181 menghasilkan Away +0,25; skor 3–1, kalah.

Cabang favorit juga salah: JEF–Gamba λ=1,34/1,99 memilih Away -0,25, skor 2–0. Arsenal–Chelsea λ=1,16/2,34 memilih Away -0,25, skor 2–1. Karena itu kegagalan tidak dapat ditimpakan hanya pada aturan underdog; kekuatan relatif yang diestimasi model perlu diaudit juga.

Tidak ada input arah LLM-AH pada 49 snapshot (turn1_ah_side kosong). Pemilihan AH ditentukan Python. Hasil ini tidak membuktikan perubahan thinking LLM penyebab penurunan.

Gate tidak menghasilkan subset lebih akurat pada hari ini. Namun membandingkan kelompok observasional satu hari tidak membuktikan gate merusak performa. Tidak dilakukan tuning threshold atau penghapusan gate.

Policy Best Bet enam kartu memilih nol kontrak AH pada cohort hari ini. Angka AH keseluruhan bukan tingkat keberhasilan Best Bet.

## Audit berikut yang relevan

Bandingkan aturan pemilihan sisi pada input historis yang sama, evaluasi line dari kuotasi asli memakai net EV/settlement separuh, dan uji kalibrasi margin per sumber data. Bekukan hipotesis sebelum periode validasi berikutnya; jangan memilih threshold baru berdasarkan satu hari ini. Analisis ini hanya diagnosis deskriptif, bukan hasil ablation atau bukti kausal.
