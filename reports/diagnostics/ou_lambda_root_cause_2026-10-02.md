# Lanjutan audit O/U: sumber error distribusi gol

## Metode

Audit ini melanjutkan [diagnosis EV O/U](ou_ev_root_cause_and_shadow_2026-10-02.md). Sumbernya snapshot replay **pertama sebelum kickoff** pada tiap fixture, distribusi gol dan intensitas `lambda_home/away` yang dibekukan, quote exact 1xBet yang tersedia sebelum kickoff, dan skor akhir. Semua pembacaan database read-only. Script [dekomposisi λ](audit_ou_lambda_decomposition_20261002.py) dan [audit tahap λ](audit_ou_lambda_stages_20261002.py) dapat dijalankan ulang; [hasil dekomposisi](ou_lambda_decomposition_20261002.json) serta [hasil tahap](ou_lambda_stages_20261002.json) menyimpan angka dan baris yang dipakai.

Pembanding bentuk distribusi adalah Poisson murni dengan `λ = lambda_home + lambda_away` yang **sama** dengan produksi. Ia menghilangkan pengaruh campuran Negative Binomial, tanpa mengubah input intensitas. Dixon–Coles memodifikasi hanya sel skor 0–0, 1–0, 0–1, dan 1–1; untuk ambang total 2.5/3.5, massa Over tidak berubah secara material. Pembanding intensitas pasar adalah inversi Poisson dari probabilitas market Over 2.5 yang sudah dikurangi margin; ini hanya **proxy satu angka**, bukan estimasi pasti mean gol pasar.

## Hasil utama

| Kontrak | n | Brier produksi | Brier Poisson λ sama | Brier pasar | Selisih produksi−pasar |
|---|---:|---:|---:|---:|---:|
| Over 2.5 | 244 | 0,2690 | 0,2693 | 0,2475 | +0,0215; CI pertandingan 95% [+0,0081; +0,0355] |
| Over 3.5 | 244 | 0,2380 | 0,2379 | 0,2226 | +0,0154 |

Pada Over 2.5, selisih Brier **produksi−Poisson murni hanya −0,00028**; CI [−0,00088; +0,00015]. Mengganti bentuk distribusi tetapi mempertahankan λ yang sama hampir tidak mengubah masalah. Dari 249 pertandingan selesai dalam cohort, 242 memakai `Poisson+DixonColes` dan hanya 7 memakai `NegBinomial+DixonColes`. Penyebab fallback: 141 kehilangan salah satu varians, 95 tidak punya kedua varians di atas λ, dan 6 punya kurang dari 10 pertandingan setelah syarat varians terpenuhi. Memaksa Negative Binomial bukan perbaikan yang didukung data ini.

Rata-rata λ produksi 2,930 gol dan rata-rata gol aktual 2,922: bias agregat hanya +0,008 gol. Namun λ berbeda dari proxy pasar rata-rata **0,358 gol secara absolut per pertandingan**. Untuk memprediksi jumlah gol aktual, MSE λ produksi 3,428 dan MSE proxy λ pasar 3,076; selisih berpasangan +0,353 dengan CI bootstrap pertandingan [+0,132; +0,580]. Error paling jelas ketika model dan pasar berbeda jauh: pada 111 kontrak dengan λ model ≥0,3 gol di atas proxy pasar, probabilitas Over rata-rata model 0,573 vs pasar 0,459, sedangkan kejadian Over 0,396. Pada 134 kontrak dengan λ model ≥0,3 di bawah proxy pasar, model 0,349 vs pasar 0,479, sedangkan kejadian Over 0,500. Dua kelompok ini ditentukan oleh selisih forecast, sehingga perbandingannya bersifat diagnostik dan tidak menjadi aturan taruhan.

Kesimpulan paling kuat: error datang dari **intensitas yang diberikan pada fixture tertentu**, meski rata-rata liga/kohort terlihat tepat. Distribusi akhir tidak memperbaiki intensitas yang keliru.

## Jejak perubahan intensitas

Audit tahap memakai pasangan λ yang memang dibekukan di `offeff_pit_v1`, `l5_def`, dan `pre_match_state_lambda`. Ia menghitung Brier Poisson Over 2.5 segera sebelum dan sesudah tiap tahap pada fixture yang λ totalnya berubah >0,005. Tahap selanjutnya **tidak** dijalankan ulang, sehingga angka ini bukan efek kausal terhadap hasil keputusan akhir. Ada banyak perbandingan eksploratif tanpa koreksi multipel.

| Tahap lokal | Fixture berubah | Δ Brier sesudah−sebelum | CI 95% | Bacaan |
|---|---:|---:|---:|---|
| OffEff | 151 | −0,00950 | [−0,02031; +0,00136] | Cenderung membantu pada cohort ini; 37 O/U Best Bet yang berubah tidak menunjukkan perbaikan jelas. |
| L5 serangan | 54 | +0,00538 | [+0,00089; +0,01003] | Sinyal kelemahan kecil; holdout yang berubah hanya 11 dan CI mencakup nol. |
| L5 pertahanan | 44 | +0,00146 | [−0,00013; +0,00321] | Tidak terpisah jelas dari noise. |
| Ratings/NT | 73 | +0,00247 | [−0,01967; +0,02286] | Perubahan λ besar, tetapi dampak Brier belum pasti. |
| Pembulatan λ saat publikasi | 54 | +0,00016 | [−0,00026; +0,00058] | Selisih paling besar hanya 0,009 gol; tidak material. |

Sumber awal λ yang dominan dalam 249 fixture ialah `xg_home_pm/xg_away_pm` (162) dan `adj_lambda/adj_lambda` (72). Pembagian berdasarkan sumber ini berbaur dengan liga dan versi kode; cohort belum cukup untuk menyatakan salah satu sumber sebagai akar tunggal. Kasus Ligue 2 dengan λ total sekitar 1,2–1,5 versus proxy pasar sekitar 2,5–3,0 menunjukkan mengapa provenance xG venue dan kualitas input perlu diaudit pada fixture ekstrem, tetapi beberapa contoh tidak membuktikan cacat sistemik provider.

## Keputusan lanjutan

1. Pertahankan shadow probabilitas dengan bobot model **0** yang sudah dibekukan dari train. Pantau Brier/log loss produksi vs pasar dan error λ per versi produksi saat skor baru masuk; jangan refit di holdout.
2. Prioritaskan pemeriksaan provenance `adj_lambda` dan xG venue pada fixture dengan selisih λ terhadap proxy pasar besar. Lakukan replay penuh satu perubahan hulu pada runtime yang **cocok hash kode/config/artifact-nya** sebelum mengubah produksi. Pemeriksaan terhadap 279 snapshot menunjukkan **0 cocok hash kode, 0 cocok hash konfigurasi, dan 279 cocok hash artifact** dengan runtime sekarang; replay service memang menolak baseline historis yang versinya berbeda. Karena itu audit tahap di atas adalah evaluasi pasangan λ yang tersimpan, bukan replay produksi penuh.
3. L5 serangan layak ablation prospektif tersendiri; hasil lokal 54 fixture belum cukup untuk mematikannya. OffEff juga tidak layak dicabut berdasarkan audit ini.

Tidak ada perubahan kode prediksi, konfigurasi produksi, atau database dalam lanjutan audit ini.
