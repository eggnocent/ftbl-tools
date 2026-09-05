# Rerun O/U 15 Agustus–4 September 2026

**Rekonstruksi retrospektif, bukan replay input historis identik.** Database backup read-only; production tidak ditimpa.

Selesai 286/286 fixture; output model 286; error 0.
Kualitas input: `{"DEFAULT_LAMBDA_INPUT": 112, "RECONSTRUCTED_INPUTS_AVAILABLE": 174}`. Provenance: `{"PIT_PROVENANCE_UNKNOWN": 286}`.

Legacy rekonstruksi dan terbaru memakai input/model/config yang sama. Legacy hanya mengembalikan koreksi smile dan logit O/U; hasil lama tersimpan berasal dari run asli.

## Akurasi seluruh pertandingan yang berhasil direkonstruksi

| Versi | N | Benar | Akurasi | Gated |
|---|---:|---:|---:|---:|
| Hasil lama tersimpan | 286 | 184 | 64.34% | 123 |
| Rekonstruksi + smile/logit lama | 286 | 171 | 59.79% | 125 |
| Rekonstruksi + probabilitas canonical | 286 | 167 | 58.39% | 130 |

Angka mencakup semua pick, termasuk gated. Perbandingan terhadap hasil lama tersimpan juga dipengaruhi perubahan input.

## Interpretasi

Rerun ini belum memberikan bukti peningkatan kualitas probabilitas dari perubahan canonical.
Brier Over 2.5: smile/logit 0.2543 → canonical 0.2558; delta 0.0015, interval 95% [-0.0003, 0.0033]. Lebih kecil lebih baik.
Selisih terhadap hasil lama tersimpan tidak dapat diatribusikan seluruhnya ke logic probabilitas karena input asli tidak tersedia lengkap. Hasil ini juga tidak mengidentifikasi DCI atau satu gate sebagai penyebab tunggal hasil historis. Validasi periode berikutnya tetap diperlukan; threshold tidak diubah.

## all_reconstructed

Matched exact quote: 261/286 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 261 | 163 | 62.45 | 122 | -7.54 | -2.89 |
| Rekonstruksi + smile/logit lama | 261 | 154 | 59.00 | 125 | -35.82 | -13.72 |
| Rekonstruksi + probabilitas canonical | 261 | 150 | 57.47 | 130 | -42.84 | -16.42 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 10 pick dan 15 gate. Perubahan pick vs hasil lama tersimpan: 99.

## both_lambda_inputs_available

Matched exact quote: 162/174 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 162 | 105 | 64.81 | 83 | 2.43 | 1.50 |
| Rekonstruksi + smile/logit lama | 162 | 94 | 58.02 | 81 | -21.20 | -13.08 |
| Rekonstruksi + probabilitas canonical | 162 | 91 | 56.17 | 86 | -26.23 | -16.19 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 9 pick dan 15 gate. Perubahan pick vs hasil lama tersimpan: 40.

## default_lambda_input

Matched exact quote: 99/112 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 99 | 58 | 58.59 | 39 | -9.97 | -10.07 |
| Rekonstruksi + smile/logit lama | 99 | 60 | 60.61 | 44 | -14.62 | -14.77 |
| Rekonstruksi + probabilitas canonical | 99 | 59 | 59.60 | 44 | -16.61 | -16.78 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 1 pick dan 0 gate. Perubahan pick vs hasil lama tersimpan: 59.

## stored_under_35

Matched exact quote: 74/80 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 74 | 50 | 67.57 | 46 | -9.63 | -13.02 |
| Rekonstruksi + smile/logit lama | 74 | 44 | 59.46 | 42 | -16.11 | -21.77 |
| Rekonstruksi + probabilitas canonical | 74 | 43 | 58.11 | 40 | -17.27 | -23.34 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 2 pick dan 2 gate. Perubahan pick vs hasil lama tersimpan: 14.

## cup

Matched exact quote: 23/27 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 23 | 11 | 47.83 | 10 | -5.96 | -25.91 |
| Rekonstruksi + smile/logit lama | 23 | 11 | 47.83 | 10 | -6.12 | -26.61 |
| Rekonstruksi + probabilitas canonical | 23 | 11 | 47.83 | 10 | -6.12 | -26.61 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 0 pick dan 0 gate. Perubahan pick vs hasil lama tersimpan: 5.

## week_1

Matched exact quote: 102/116 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 102 | 64 | 62.75 | 49 | -1.62 | -1.59 |
| Rekonstruksi + smile/logit lama | 102 | 65 | 63.73 | 49 | -6.64 | -6.51 |
| Rekonstruksi + probabilitas canonical | 102 | 64 | 62.75 | 49 | -8.63 | -8.46 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 1 pick dan 2 gate. Perubahan pick vs hasil lama tersimpan: 51.

## week_2

Matched exact quote: 36/39 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 36 | 18 | 50.00 | 12 | -8.81 | -24.46 |
| Rekonstruksi + smile/logit lama | 36 | 18 | 50.00 | 15 | -10.24 | -28.43 |
| Rekonstruksi + probabilitas canonical | 36 | 18 | 50.00 | 17 | -10.24 | -28.43 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 2 pick dan 2 gate. Perubahan pick vs hasil lama tersimpan: 9.

## week_3

Matched exact quote: 123/131 fixture.

| Arm | N | Menang | Hit % | Gated | PNL 1u semua pick | ROI % |
|---|---:|---:|---:|---:|---:|---:|
| Hasil lama tersimpan | 123 | 81 | 65.85 | 61 | 2.89 | 2.35 |
| Rekonstruksi + smile/logit lama | 123 | 71 | 57.72 | 61 | -18.94 | -15.40 |
| Rekonstruksi + probabilitas canonical | 123 | 68 | 55.28 | 64 | -23.98 | -19.50 |

Tabel di atas menghitung semua pick, termasuk gated, untuk membandingkan kontrak. Ini bukan ROI Best Bet.

Perubahan logic pada input sama: 7 pick dan 11 gate. Perubahan pick vs hasil lama tersimpan: 39.

## Dampak probabilitas dengan input dan kontrak yang sama

Brier lebih kecil berarti galat probabilitas lebih kecil. Kontrak tetap menghindari bias dari membandingkan probabilitas untuk pilihan line yang berbeda.

| Input | Kontrak | N | Smile/logit lama | Canonical | Market | Delta canonical−lama (95% CI) |
|---|---|---:|---:|---:|---:|---|
| all_reconstructed | Over 2.5 | 261 | 0.2543 | 0.2558 | 0.2343 | 0.0015 [-0.0003, 0.0033] |
| all_reconstructed | Over 3.5 | 261 | 0.2325 | 0.2333 | 0.2220 | 0.0008 [-0.0013, 0.0030] |
| both_lambda_inputs_available | Over 2.5 | 162 | 0.2548 | 0.2566 | 0.2351 | 0.0018 [-0.0007, 0.0043] |
| both_lambda_inputs_available | Over 3.5 | 162 | 0.2424 | 0.2435 | 0.2309 | 0.0011 [-0.0019, 0.0042] |
| default_lambda_input | Over 2.5 | 99 | 0.2536 | 0.2546 | 0.2331 | 0.0010 [-0.0018, 0.0038] |
| default_lambda_input | Over 3.5 | 99 | 0.2164 | 0.2167 | 0.2075 | 0.0003 [-0.0027, 0.0033] |

Simulasi kebijakan gate pada input sama: 261 fixture berodds berpasangan; perubahan P/L canonical−lama = -0.78u. Gated diberi stake 0. Ini bukan rekonstruksi Best Bet produksi.

## Batas interpretasi

- Snapshot selector historis lengkap tidak tersedia. Ini rekonstruksi retrospektif, bukan replay identik atas prediksi yang dahulu dipublikasikan.
- Kedua versi rekonstruksi memakai engine/config terbaru yang sama; versi smile/logit hanya mengembalikan koreksi probabilitas lama, bukan seluruh kode historis.
- Input lambda tersedia tidak berarti seluruh input historis lengkap. Provenance waktu yang tidak diketahui tetap dilaporkan.
- Riwayat pertandingan difilter sebelum kickoff. Rekonstruksi ini tidak menjamin seluruh informasi sudah tersedia tepat pada jam prediksi lama dibuat. Persiapan upstream berjalan dalam mode backtest tanpa odds; odds arsip diinjeksi pada batas input model.
- Exact quote hanya dipakai bila waktunya mendahului kickoff dan tidak melewati waktu prediksi. Perbandingan tiga versi juga mensyaratkan odds lama tersimpan sama dengan quote valid untuk line aslinya.
- Yang dibandingkan adalah output selector Python. LLM, readiness dan keputusan final Best Bet tidak diregenerasi. Ungated tidak otomatis eligible Best Bet; P/L adalah simulasi stake 1 unit.
- Skor memakai database lokal seperti analisis awal; pemisahan extra time dan skor provider tidak diverifikasi ulang secara eksternal.
- Interval 95% memakai bootstrap per fixture, 10.000 pengulangan dengan seed tetap; bukan bukti validasi di periode baru.
- Tidak ada tuning threshold, penulisan ke production, permintaan odds live, atau penggantian data historis dengan statistik tim terkini.

## Verifikasi akhir

- Cohort lengkap: 286/286 pertandingan; seluruh baseline berhasil direproduksi.
- Probabilitas canonical konsisten pada 286/286 output; EV konsisten pada 261/261 pick dengan odds valid.
- Hash kode, konfigurasi, dan artefak model sama dengan rilis yang dibekukan.
- Empat tes harness lolos; preview diuji pada browser, termasuk 286 baris, filter input, minggu, pencarian, dan perubahan pick/gate.
- Setiap pertandingan dihitung dengan service dan session database tersendiri. Hasil awal yang terkena risiko cache lintas session telah diganti seluruhnya dan ditandai superseded.

[Preview interaktif](preview.html) · [CSV per pertandingan](comparison.csv) · [Hasil verifikasi](verification.json)
