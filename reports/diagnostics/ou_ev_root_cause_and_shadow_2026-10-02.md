# Diagnosis EV O/U dan shadow probabilitas — 2 Oktober 2026

## Pertanyaan dan sumber

Apakah selisih antara EV O/U Best Bet yang dipublikasikan dan hasil aktual berasal dari salah kontrak, salah harga/settlement, atau probabilitas yang terlalu optimistis? Audit ini membaca `football.db` secara read-only. Unitnya satu snapshot replay **pertama sebelum kickoff** per pertandingan, quote totals 1xBet pada line dan arah yang sama, serta skor akhir yang telah tersimpan. Kickoff `matches.match_date` ditafsirkan sebagai WIB dan waktu capture/quote sebagai UTC. Seluruh probabilitas dan harga diambil dari snapshot yang dibekukan saat keputusan; skor akhir hanya dipakai untuk evaluasi. Reproduksi: `python3 reports/diagnostics/audit_ou_ev_shadow_20261002.py`. Angka lengkap serta 17 keputusan shadow yang hasilnya belum tersedia terdapat di [`ou_ev_shadow_20261002.json`](ou_ev_shadow_20261002.json).

Ini kelanjutan dari [`ou_transition_audit_2026-10-02.md`](../ou_transition_audit_2026-10-02.md). Ada 244 pertandingan selesai dengan quote O/U terpilih yang valid, 72 di antaranya mempublikasikan O/U sebagai Best Bet. Train kronologis: capture sebelum 20 September (196 pilihan selesai, 52 Best Bet). Holdout: capture 20 September dan setelahnya (48 pilihan selesai, 20 Best Bet). Holdout saat ini hanya mencakup dua hari capture yang memiliki hasil selesai, 20 dan 26 September.

## Pemeriksaan identitas kontrak

Pada 244 entry O/U yang selesai, arah, line, harga entry, dan P/L di ledger sama dengan rekonstruksi dari quote dan skor. Pada 72 O/U Best Bet, penjumlahan `probabilities × profit_by_outcome` sama dengan EV yang dipublikasikan. Distribusi gol dalam `selector_inputs` dibulatkan; akibatnya EV yang dihitung ulang berbeda paling besar **3,38 × 10⁻⁸ unit** dan probabilitas berbeda paling besar **1,46 × 10⁻⁸**. Selisih ini bukan sumber gap puluhan poin persentase.

## Diagnosis probabilitas dan EV

| Kohort | n | Brier model | Brier pasar | Log loss model | Log loss pasar | EV bruto model | ROI aktual |
|---|---:|---:|---:|---:|---:|---:|---:|
| Semua pilihan O/U valid selesai | 244 | 0,2619 | 0,2433 | 0,7231 | 0,6814 | −0,56% | −12,97% jika semua diambil |
| O/U Best Bet | 72 | 0,3175 | 0,2514 | 0,8449 | 0,6960 | +18,01% | −26,81% |
| O/U Best Bet train | 52 | 0,3248 | 0,2518 | 0,8634 | 0,6966 | +18,64% | −26,08% |
| O/U Best Bet holdout | 20 | 0,2986 | 0,2505 | 0,7969 | 0,6945 | +16,39% | −28,72% |
| O/U Best Bet capture 26 September | 9 | 0,3037 | 0,2631 | 0,8031 | 0,7196 | +12,67% | −36,72% |

Pada 72 Best Bet, rata-rata peluang model untuk arah terpilih **12,44 poin persentase lebih besar** daripada probabilitas pasar yang telah dikurangi margin. Selisih aktual−EV adalah **−44,83 poin** per kontrak; interval bootstrap pertandingan 95% [−66,66; −23,44] poin. Selisih Brier model−pasar pada 72 kontrak adalah +0,0661, dengan interval bootstrap [+0,0318; +0,1033]. Ini mendukung hipotesis bahwa model melebihkan peluang pada kandidat yang dipilih karena EV tinggi. Pembuktian kausal belum ada: seleksi berdasarkan EV menciptakan bias seleksi, dan data mencampur beberapa versi kode.

Pola terlihat pada kedua arah: Over 41 kontrak, ROI −29,2%; Under 31, ROI −23,7%. Pada 58 Best Bet line 2.5 ROI −36,7%; pada 14 line 3.5 ROI +14,3% dengan sampel kecil. Kelompok edge model−pasar ≥10 poin mempunyai 36 kontrak, EV rata-rata +30,3%, ROI aktual −45,5%; kelompok 5–10 poin mempunyai 28 kontrak, EV +6,6%, ROI −7,7%. Pengelompokan ini eksploratif dan tidak dipakai memilih cutoff produksi.

## Kandidat probabilitas: susut ke pasar

Probabilitas shadow dihitung pada **kontrak terpilih yang sama**:

`p_shadow = p_market + w × (p_model − p_market)`.

Bobot `w ∈ {0; 0,25; 0,5; 0,75; 1}` dipilih **hanya** dengan log loss train sebelum 20 September. `w=0` menang (train log loss 0,6624, Brier 0,2345), sedangkan `w=1` memberi 0,7034 dan 0,2526. Tanpa refit, holdout 48 kontrak juga memilih pasar: log loss 0,7589 dan Brier 0,2793 untuk `w=0`; 0,8036 dan 0,2999 untuk `w=1`. Ini baseline kalibrasi, **bukan** bukti bahwa memakai harga pasar saja menghasilkan profit. Pada harga 1xBet yang sama, probabilitas pasar yang sudah di-de-vig menghasilkan EV negatif karena margin bandar; aturan shadow `net EV > 0` tidak meloloskan O/U.

Script membekukan bobot shadow `w=0` setelah pemilihan train. Ketika data baru masuk, ia menghitung Brier/log loss dan EV kontrak pada holdout bertambah tanpa mengubah bobot. Sekarang ada 17 snapshot dengan quote valid tetapi hasil belum tersimpan (5 di antaranya O/U Best Bet); seluruh tanggal kickoffnya sudah berlalu menurut data tersimpan, sehingga ini **backlog hasil**, bukan bukti pertandingan mendatang. Shadow O/U meloloskan 0/17. Backlog perlu status/skor yang dapat dipercaya sebelum dihitung sebagai forward settled.

## Replay keputusan pada kandidat yang sama

Replay memegang quote, line, arah, gate, probabilitas market lain, dan ranking kandidat historis tetap. Hanya probabilitas/EV kandidat O/U terpilih yang diganti. Ranking dengan `w=1` cocok dengan keputusan terbit pada 162/244 snapshot, maka efek transisi hanya dinilai pada 162 yang cocok. Pada 71 O/U Best Bet yang dapat direproduksi, `w=0` mengalihkan 38 menjadi NO_BET, 26 ke BTTS, 6 ke 1X2, dan 1 ke Double Chance. Pada 9 O/U Best Bet tanggal 26 September, 7 menjadi NO_BET dan 2 menjadi BTTS.

Angka alih ke 1X2/Double Chance berasal dari kebijakan lama; kedua market itu dikecualikan dalam kode Best Bet saat ini. Hasil market pengganti tidak diuji di sini. Replay ini hanya membuktikan transisi mekanis O/U → ranking baru pada subset yang dapat direproduksi; ia tidak mengestimasi ROI portofolio alternatif atau pengaruh perubahan model terhadap arah/line/gate upstream.

## Keputusan dan batas promosi

1. Akar masalah yang terukur adalah **probabilitas O/U pada kontrak yang dipilih**, terutama saat model mengklaim edge besar. Kontrak, harga, dan settlement tidak menunjukkan salah hitung material. Jangan menaikkan coverage atau melonggarkan gate O/U Best Bet atas dasar EV mentah sekarang.
2. `w=0` dipakai sebagai **shadow no-bet comparator** pada snapshot yang sama, bukan perubahan produksi. Rerun script saat snapshot dan skor baru tersedia. Simpan train cutoff dan bobot tetap; bandingkan skor probabilitas dan selisih EV−hasil per versi kebijakan.
3. Sebelum promosi model probabilitas atau aturan seleksi baru, butuh holdout prospektif pada satu versi kode/konfigurasi, cukup banyak tanggal dan kontrak selesai, serta kandidat yang memperbaiki skor probabilitas dan menutup gap EV. Saat ini holdout hanya dua hari dan 20 O/U Best Bet; klaim profit model baru atau efek spesifik aturan arah belum didukung.

Script audit dan JSON shadow ditambahkan; kode prediksi, konfigurasi produksi, dan database tidak diubah.

Lanjutan audit hulu tersedia di [dekomposisi sumber error λ](ou_lambda_root_cause_2026-10-02.md): perbandingan Poisson murni dengan λ sama menunjukkan bentuk distribusi hampir tidak menjelaskan gap probabilitas, sedangkan intensitas per fixture lebih mungkin menjadi sumbernya.
