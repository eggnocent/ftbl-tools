# Best Bet production: aggressive_net_ev_v1

Implementasi permintaan agar Best Bet lebih sering muncul, dengan target coverage 80%. Target ini berarti frekuensi rekomendasi, bukan akurasi atau jaminan profit. Draft sebelumnya telah dilanjutkan sebagai rekomendasi taruhan dengan EV bersih positif.

Perubahan perilaku:

- Kandidat dibangun langsung dari kuotasi 1xBet yang tersedia: 1X2, Double Chance, BTTS, seluruh garis O/U dan AH yang dapat dihitung settlement-nya. EU tidak dimasukkan sebagai kontrak tambahan yang bisa menduplikasi pasar lain.
- Pilihan analisis per market tetap tersimpan. Best Bet dapat memilih arah atau garis lain; ia membawa odds, probabilitas settlement, EV, timestamp dan ID kontraknya sendiri.
- Preferensi confidence/prior/gate analisis menjadi informasi bagi selector. Readiness model/identitas, waktu prematch, kesegaran kuotasi dan validitas probabilitas/settlement tetap wajib.
- EV bersih harus positif setelah buffer 0,005 unit per unit stake. Minimum odds 1,30 dipertahankan. Radius ketidakpastian tetap 0,10 untuk ranking; batas robust EV lama tidak lagi otomatis menggugurkan kandidat. Konstanta tidak dipilih ulang dari hasil tiga minggu sebelumnya.
- DeepSeek tetap mengambil keputusan final dari kandidat terverifikasi. Disediakan cadangan waktu 30 detik; evidence yang terlambat tidak menghabiskan seluruh kesempatan selector final. Abstain/kegagalan tetap dicatat sebagai no-bet.
- Tampilan Best Bet baru menunjukkan estimasi EV bersih. Confidence analisis lain dan edge dari kontrak lain tidak disalin ke Best Bet alternatif.

Coverage tersedia lewat `GET /api/best-bet/coverage?days=21` atau `venv/bin/python -B -m backend.tools.report_best_bet_coverage`. Denominator input ditentukan sebelum filter odds minimum dan EV. Hanya observasi policy pertama per fixture dihitung, termasuk ketika regenerasi melintasi jendela laporan. Coverage terhadap semua generate, alasan no-bet, jumlah settlement dan ROI juga dilaporkan. ROI merupakan hasil flat-stake pada odds tersimpan; berbeda dari estimasi EV setelah buffer biaya.

Settlement ledger Best Bet terhubung ke evaluasi hasil setelah scrape ESPN/backfill dan `/accuracy/check`. Pengulangan bersifat idempoten. Kegagalan settlement tidak menghentikan evaluasi akurasi. Tidak ada perubahan otomatis pada threshold berdasarkan hasil ini.

Manifest policy: `reports/experiments/best_bet_aggressive_net_ev_v1.json`. Periode forward dibekukan pada **7–27 September 2026 WIB**, berakhir 28 September 00:00 WIB. Eksperimen O/U menggunakan manifest baru `ou_canonical_21d_v3_aggressive_best_bet.json`, dengan hash kode yang mencakup builder dan selector Best Bet. Manifest lama dipertahankan. Evaluasi v3 dijadwalkan terpisah pukul 00:20 pada 7–28 September; laporan sebelum periode selesai bersifat interim.

Validasi: 118 tes backend terkait lulus; tes terarah diulang setelah perbaikan pengukuran rolling window dan metadata kontrak. Typecheck Nuxt lulus. Backend lokal merespons dan endpoint coverage terverifikasi. Saat pemeriksaan rilis belum ada fixture tersimpan dengan policy baru: coverage masih `null`, sehingga target 80% belum terbukti tercapai.

Batas praktis: perluasan seluruh garis dapat membuat model memilih odds tinggi ketika estimasi probabilitas berbeda jauh dari pasar. Ranking robust EV tidak menjamin pilihan tersebut terkalibrasi. Pantau pilihan garis/odds bersama ROI forward; jangan menafsirkan naiknya coverage sebagai naiknya kualitas. Tidak ada kuota yang memaksa kontrak ber-EV negatif.

Aktivasi default: `BEST_BET_PRODUCTION_POLICY=aggressive_net_ev_v1`. Rollback ke jalur lama dengan `BEST_BET_PRODUCTION_POLICY=legacy`, lalu restart backend. Perubahan masih berada di workspace; belum di-commit/push pada tahap ini.
