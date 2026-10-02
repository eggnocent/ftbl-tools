# Monitor forward O/U per versi — mulai 2 Oktober 2026

## Yang sudah dipasang

Jalankan dari repo: `bash reports/diagnostics/run_ou_forward_monitor.sh`. Runner membaca database secara read-only dan memperbarui dua artefak: [EV/probabilitas shadow](ou_ev_shadow_20261002.json) serta [λ, provenance, dan cohort versi](ou_lambda_decomposition_20261002.json). Ia membaca **snapshot pertama sebelum kickoff** per fixture, quote exact 1xBet sebelum kickoff, lalu memisahkan input capture dari hasil yang baru tersedia setelah pertandingan. Bobot shadow O/U tetap `0.0` sebagaimana dipilih dari train sebelum 20 September; data baru tidak dipakai untuk refit.

Monitor λ mengelompokkan bukti menurut gabungan hash kode, konfigurasi, dan artifact. Untuk tiap versi ia mencatat jumlah capture prematch, hasil selesai dengan quote 2.5 valid, tanggal capture, selisih Brier model−pasar, besar selisih λ terhadap proxy intensitas pasar, dan jumlah kasus selisih ≥0,75 gol. Indikator xG venue tipis hanya menghitung rate `current_only`/`blended` dengan kurang dari tiga observasi venue lokal; indikator ini **bukan bukti provider tidak mempunyai data musim penuh**. Dua puluh fixture paling menyimpang disimpan bersama sumber λ dan provenance kedua tim.

`monitor_ready_100_fixtures_8_dates` hanyalah penanda volume data untuk mulai meninjau satu versi. Ia **bukan** syarat cukup promosi atau perintah mengubah keputusan produksi. Hasil market lain, line/gate, dan kinerja strategi alternatif tetap perlu dinilai tersendiri.

## Status eksekusi awal

Runtime lokal saat audit: `c27f5b4b:71e88f0b:a7ab4698`; status `AWAITING_CAPTURE`: **0 snapshot prematch, 0 hasil selesai** dengan kombinasi hash itu. Seluruh 270 snapshot prematch yang ada berasal dari 10 cohort versi historis. Ada 244 fixture selesai dengan quote 2.5 valid. Cohort historis terbesar mempunyai 149 capture dan 145 hasil valid, tetapi hanya **5 tanggal capture**; karena itu ia juga belum memenuhi penanda volume lintas tanggal. Versi 26 September mempunyai 24 capture dan 20 hasil valid pada satu tanggal. Angka performa historis tidak dianggap bukti untuk kode/config lokal sekarang.

Pada cohort historis, 20 dari 244 fixture selesai mempunyai selisih absolut λ−proxy pasar ≥0,75 gol. Di antara 20 kasus dengan selisih terbesar, 13 memakai pasangan `xg_home_pm/xg_away_pm`, 6 `adj_lambda/adj_lambda`, dan 1 campuran fallback pemain. Contoh teratas di Ligue 2 memakai xG venue yang metadata lokalnya hanya 1–2 laga serta kebijakan `early_season_v1`; kode sekarang sudah memakai `current_season_only_v2`, sehingga fixture lama tidak cukup untuk mengubah rumus saat ini.

## Tindak operasional

Setelah proses capture prediksi dan pembaruan skor berikutnya, jalankan runner yang sama pada **lingkungan kode/config yang benar-benar menjalankan prediksi**. Tinjau `local_runtime.matching_first_prematch_snapshots` lebih dulu, lalu `matching_finished_exact_2_5` dan `version_monitor[version_key]`. Bila capture tetap nol, periksa apakah replay O/U dipersist untuk prediksi baru. Bila capture ada tetapi belum settled, tunggu bukti hasil. Evaluasi keputusan model hanya pada cohort satu versi yang jumlah fixture dan tanggalnya memadai, dengan Brier/log loss dan gap EV terhadap hasil; perbandingan historis lintas versi tetap referensi diagnostik.

Tidak ada gate, ranking, atau probabilitas produksi yang diubah oleh monitor ini.
