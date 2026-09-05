# Evaluasi model dan seleksi Over/Under — 5 September 2026

## Penilaian

Pada data tiga minggu yang tersedia, sistem belum menunjukkan keunggulan probabilitas O/U terhadap pasar. Kelompok kandidat yang tidak gated justru overestimate peluang menang. Under 3.5 merupakan prioritas investigasi. Best Bet O/U menghasilkan profit positif pada sampel kecil, tetapi belum cukup untuk menyatakan selector berhasil secara konsisten atau untuk mengisolasi kontribusi DeepSeek.

Evaluasi ini hanya menulis artifacts laporan. Tidak mengubah model, gate, konfigurasi, data hasil pertandingan, atau prediksi produksi.

## Cohort dan metode

- Periode kickoff: 15 Agustus–4 September 2026, WIB.
- Cohort utama: **263 entry exact O/U yang dibekukan sebelum kickoff**, satu entry per pertandingan. Semua berodds dan punya hasil selesai; 140 tidak gated dan 123 gated.
- Cohort berbeda dari 286 row Prediction prematch pada laporan sebelumnya: row Prediction adalah hasil terbaru, sedangkan ledger mempertahankan entry pertama. Keduanya tidak dijumlahkan.
- Probabilitas model yang diuji adalah `OuForwardEvaluation.model_probability`, yaitu probabilitas selected line yang direkam dari tabel O/U saat itu. Bukan confidence dan bukan probabilitas canonical settlement milik robust-EV. Evaluasi ini tidak mengklaim menguji ulang seluruh score matrix yang tidak tersedia di ledger tersebut.
- Benchmark pasar: `entry_devig_implied_prob` dari quote arah/line identik pada entry yang sama. Bukan closing dan bukan quote terbaru.
- Aktual berasal dari skor `matches` yang tersimpan. Identitas fixture, skor eksternal, dan pemisahan extra time belum diaudit ulang. Hasil berlaku atas data lokal ini.
- Ukuran: Brier score, log loss, bias rata-rata probabilitas, dan P/L 1 unit per pick pada entry odds. Brier/log loss lebih kecil lebih baik; keduanya menilai kualitas probabilistik, bukan kalibrasi saja.
- Interval deskriptif: percentile bootstrap 10.000 kali, seed 20260905. Selisih model–pasar memakai resampling pasangan pada match yang sama. Sensitivitas memakai blok tanggal kickoff agar korelasi pertandingan pada tanggal sama tidak diabaikan. Cohort mencakup 14 tanggal aktif; Best Bet mencakup 9 tanggal.
- Tidak melakukan fitting, pencarian ambang terbaik, atau memilih policy baru berdasarkan hasil tiga minggu ini. Banyak subgroup dilihat secara eksploratif; intervalnya tidak dikoreksi untuk multiple comparisons dan tidak membuktikan kausalitas.

Landasan metode: [scikit-learn: probability calibration dan proper scoring rules](https://scikit-learn.org/stable/modules/calibration.html), [SciPy: bootstrap confidence intervals](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.bootstrap.html). Script lokal mengimplementasikan percentile bootstrap dengan NumPy; tidak memakai default BCa SciPy.

## 1. Probabilitas model kalah dari benchmark pasar

| Cohort | N | Brier model | Brier pasar | Log loss model | Log loss pasar |
|---|---:|---:|---:|---:|---:|
| Semua entry frozen | 263 | 0.246607 | **0.226085** | 0.687128 | **0.642209** |
| Tidak gated | 140 | 0.268092 | **0.243027** | 0.733725 | **0.678539** |
| Gated | 123 | 0.222151 | **0.206800** | 0.634091 | **0.600857** |

Selisih Brier model−pasar seluruh entry = +0.020522. CI 95% paired bootstrap [0.00711, 0.03442]; sensitivitas blok tanggal [0.005658, 0.044584]. Pada cohort yang dipilih sistem ini, evidence mengarah pada probabilitas pasar yang lebih baik. Ini belum mengukur semua pertandingan/line yang tidak dipilih, dan model GAP sendiri dapat sudah memakai input odds pasar.

Bias agregat model hanya +1.98pp, tetapi menutupi dua kelompok yang berlawanan:

| Cohort | Mean P(model) | Mean P(pasar) | Aktual menang | Bias model |
|---|---:|---:|---:|---:|
| Tidak gated | 67.26% | 56.06% | 52.86% | **+14.41pp** |
| Gated | 60.20% | 65.82% | 72.36% | −12.16pp |

Kelompok tidak gated dipilih ketika model lebih optimistis daripada pasar. Pada sampel ini, optimisme tersebut tidak terealisasi. Kalibrasi global atau satu angka akurasi dapat menyamarkan masalah bersyarat pada aturan seleksi ini.

## 2. Under 3.5 paling bermasalah di kandidat tidak gated

| Pick tidak gated | N | Mean P(model) | Mean P(pasar) | Aktual menang | P/L | ROI |
|---|---:|---:|---:|---:|---:|---:|
| Over 2.5 | 66 | 65.06% | 56.12% | 57.58% | −2.735u | −4.14% |
| Over 3.5 | 12 | 68.61% | 47.58% | 41.67% | −1.791u | −14.93% |
| Under 2.5 | 34 | 66.07% | 53.62% | 55.88% | −1.406u | −4.14% |
| Under 3.5 | 28 | **73.34%** | 62.50% | **42.86%** | **−10.439u** | **−37.28%** |

Under 3.5: bias model +30.48pp. Pasar juga overestimate kelompok ini (+19.64pp), sehingga hasil buruk tidak semata-mata kesalahan model relatif pasar. Namun model lebih jauh lagi dari aktual.

CI ROI U3.5 deskriptif: bootstrap match [−63.82%, −9.96%]; blok tanggal [−60.90%, −20.59%]. Kelompok ini diprioritaskan setelah melihat data; jangan memperlakukan interval subgroup sebagai uji konfirmatori yang telah ditentukan sebelumnya.

Dua kasus ekstrem di DFB-Pokal:

- SC St. Tönis–Eintracht Frankfurt: model Under 3.5 =69.3%, pasar =5.04%, entry odds 11.0; skor DB 0–11.
- VSG Altglienicke–Wolfsburg: model Under 3.5 =77.2%, pasar =44.57%, entry odds 2.1; skor DB 3–3.

Keduanya menunjukkan ketidakcocokan model dan pasar pada matchup cup. Identitas/kualitas input tetap perlu diaudit; report tidak menyimpulkan odds tersebut salah.

**Sensitivitas:** tanpa dua kasus itu, U3.5 masih 12/26 menang (46.15%), mean P(model)=73.34%, ROI −32.46%. Selisih Brier model−pasar mengecil menjadi +0.022005 dan CI blok tanggal mencakup nol. Jadi kerugian subgroup tetap terlihat, sementara kekuatan bukti keunggulan pasar khusus subgroup berkurang. Selisih Brier semua entry tanpa dua kasus tetap positif (+0.017327), CI blok tanggal [0.003262, 0.038917].

Ini bukan bukti bahwa market Under 3.5 secara umum buruk. Yang diuji adalah pertandingan yang dipilih sistem dan lolos gate pada periode tersebut.

## 3. Gate tidak bisa dinilai dari hit rate mentah

Gated memiliki rata-rata implied pasar 65.82%, sedangkan tidak gated 56.06%: komposisinya memang berbeda. Sebagai contoh U3.5 gated berodds <1.30 terdiri dari 37 pick dan 33 kemenangan (89.19%); harga rata-rata hanya 1.2003. Kelompok ini secara struktural lebih mudah menang.

Pada rentang odds U3.5 1.30–1.59:

- Tidak gated: 11/24 menang, ROI −34.08%.
- Gated: 5/9 menang, ROI −21.02%.

Keduanya buruk dan sampel gated kecil. Membalik gate atau melonggarkan MinOdds berdasarkan hit rate agregat tidak didukung evaluasi ini. Guard integritas quote tetap dibutuhkan meskipun gate berbasis estimasi edge perlu dikaji.

Reasoning asli masih tersedia untuk 259/263 row, dengan join yang memeriksa match dan waktu pembuatan. Di antara seluruh U3.5 hanya tiga reasoning yang mencatat DCI flip eksplisit; hasilnya satu kalah dan dua menang. Tidak ada dasar menyalahkan DCI sebagai satu-satunya penyebab. Ketiadaan tag juga tidak membuktikan fitur tidak pernah berpengaruh; atribusi memerlukan replay snapshot input identik.

## 4. Edge besar belum terbukti berarti value

Bucket berdasarkan P(model)−P(pasar) yang dihitung ulang dari angka frozen, bukan edge yang sudah dimodifikasi gate:

| Edge | N | Mean P(model) | Mean P(pasar) | Aktual menang | ROI |
|---|---:|---:|---:|---:|---:|
| <0pp | 98 | 58.90% | 66.38% | 72.45% | +4.10% |
| 0–5pp | 59 | 64.67% | 62.02% | 59.32% | −6.91% |
| 5–10pp | 41 | 67.05% | 60.01% | 51.22% | −20.79% |
| 10–20pp | 47 | 68.09% | 54.12% | 59.57% | +2.10% |
| ≥20pp | 18 | 71.36% | 43.07% | 44.44% | −10.82% |

Tidak tampak hubungan yang dapat dipakai untuk menyatakan “semakin besar edge semakin bagus”. Pada bucket ≥20pp, aktual hampir sama dengan probabilitas pasar; model jauh lebih optimistis. Tidak dilakukan tuning floor/ceiling karena akan memilih ambang dari data evaluasi yang sama.

## 5. Best Bet positif, kontribusi selector belum terisolasi

20 keputusan produksi O/U prematch terakhir per match: 12 menang, 8 kalah, +2.281u, ROI +11.405%.

- CI 95% ROI bootstrap match: **[−28.87%, +50.88%]**.
- Sensitivitas blok tanggal: **[−47.54%, +59.15%]**, hanya 9 tanggal aktif.
- Hasil positif banyak berasal dari O2.5: 7/9 menang. Belum cukup untuk menganggapnya edge yang stabil.
- Belum membandingkan DeepSeek dengan pilihan robust-EV murni pada daftar kandidat frozen yang identik. Jadi hasil ini tidak membuktikan DeepSeek menambah value.

ROI seluruh 263 entry =−3.63%, CI match [−13.30%, +6.11%]. ROI 140 entry tidak gated =−11.69%, CI [−26.04%, +2.87%]. Angka negatif ini adalah deskripsi sampel, bukan kepastian kerugian jangka panjang.

## 6. Masalah kontrak dan evidence yang sudah ditemukan

**Dua basis probabilitas.** `ensemble.py` menambah intensity smile ke `ou_table`; `total_distribution` tidak berubah. Pemilihan line, reasoning/value badge, dan forward model probability menggunakan jalur tabel, sedangkan robust-EV O/U menggunakan distribusi canonical. Ini perbedaan source yang terkonfirmasi, tetapi kontribusinya terhadap kerugian belum diisolasi secara historis.

**Seleksi line belum mengoptimalkan semua kontrak executable.** `market_service.py` memilih arah lebih dahulu dan membatasi line 2.5/3.5, termasuk PL redirect. Tahap ekonomi menerima satu kandidat O/U itu. Mengganti ranking Best Bet saja tidak bisa memulihkan kandidat O/U lain yang tidak pernah diajukan.

**Closing UTC/WIB.** `_parse_iso()` menyimpan kickoff WIB-naive; runner closing membandingkannya dengan `datetime.utcnow()` tanpa normalisasi (`backend/tools/capture_ou_closing_odds.py:18`). Evaluator closing juga membandingkan timestamp quote UTC-naive dan kickoff WIB-naive (`backend/services/ou_forward_evaluation_service.py:185`). Ini dapat menggeser window operasi tujuh jam. Pada 263 entry cohort, enam close berlabel VALID tidak lolos window sebenarnya setelah normalisasi; tidak memakai CLV tersebut untuk menilai keunggulan.

P/L pada report memakai hasil dan odds entry yang lolos pemeriksaan prematch; tidak membutuhkan closing quote. Namun kualitas quote/fixture provider masih merupakan asumsi data yang perlu audit tersendiri.

## 7. Urutan perbaikan yang disarankan

| Prioritas | Pekerjaan | Bukti keberhasilan yang harus diperiksa |
|---|---|---|
| 1 | Benahi normalisasi timezone pada capture/validasi evidence; pertahankan raw timestamps dan alasan invalid. | Contoh kickoff WIB versus quote UTC yang mewakili instant sama lolos; quote sesudah window ditolak; rerun idempotent; closing historis tidak dilabel valid ulang tanpa bukti. |
| 2 | Jadikan probabilitas untuk selection, economics, value, dan forward evaluation mempunyai source/version yang jelas dan konsisten. | P(pick), fair odds, dan EV merepresentasikan kontrak yang sama; no-smile versus smile diuji sebagai arm terpisah, bukan otomatis diasumsikan salah satunya lebih baik. |
| 3 | Evaluasi ulang kandidat U3.5 dan mismatch cup dengan snapshot input identik. | Ablation satu perubahan per arm: GAP/H2H/xGA/DCI/PL redirect; pisahkan kualitas input dari policy. Guard quote/identitas tetap berlaku. |
| 4 | Bandingkan selector sekarang dengan selector yang menilai seluruh kandidat exact yang diperbolehkan. | Settlement benar untuk whole/quarter-line, no synthetic executable quote; nilai ROI dan abstention pada periodenya sendiri. Ruang line diperluas hanya jika kontrak dan validasinya siap. |
| 5 | Uji kalibrasi dan nilai tambah LLM secara temporal. | Fit hanya pada periode sebelumnya; validasi pada waktu sesudahnya; simpan data tiga minggu ini sebagai diagnosis, bukan test set baru setelah dipakai tuning. Bandingkan market baseline, Python, serta Python+DeepSeek pada candidate set yang sama. |

Saya tidak menyarankan mencabut gate, mengganti edge floor, atau menaikkan prior U3.5 berdasarkan hasil ini. Yang lebih mendesak adalah memperbaiki evidence dan menjelaskan ketidakcocokan probabilitas pada kelompok yang dipromosikan menjadi kandidat. U3.5 belum layak dipromosikan sebagai strategi yang terbukti.

## Artifacts dan reproduksi

- `reports/evaluate_ou_2026_09_05.py`: analisis read-only, menggunakan cohort frozen yang sudah diperiksa timezone pada laporan hasil sebelumnya.
- `reports/ou_evaluation_2026-09-05.json`: seluruh metrik, interval, subgroup, dan sensitivity.
- Jalankan `venv/bin/python -B reports/evaluate_ou_2026_09_05.py` dari root repo setelah artifacts laporan hasil tersedia.
- Tidak menjalankan full historical replay karena itu membutuhkan snapshot input/as-of yang lengkap; tidak menggantinya dengan stats/odds hari ini.
