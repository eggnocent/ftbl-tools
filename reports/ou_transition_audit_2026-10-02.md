# Audit transisi Over/Under — 2 Oktober 2026

## Cakupan dan metode

Audit ini membaca `football.db` tanpa menulis ke database. Unit analisis adalah **snapshot replay O/U pertama sebelum kickoff per pertandingan**. Kickoff tersimpan dalam WIB tanpa zona waktu; waktu snapshot dan quote diperlakukan sebagai UTC. Dari 279 snapshot, 5 snapshot prematch yang lebih akhir dan 4 snapshot pasca-kickoff dikeluarkan. Tersisa 270 pertandingan; 249 sudah punya skor akhir, 21 belum.

Angka profit pada pilihan yang *tidak* terbit sebagai Best Bet adalah simulasi satu unit pada quote yang sudah dibekukan di snapshot, bukan taruhan yang benar-benar dipasang. Perubahan aturan arah dibandingkan pada **line tetap 2.5, pertandingan dan harga yang sama**. Perubahan line dibandingkan pada **arah tetap, pertandingan yang sama, dan kedua line ber-quote valid**. Ini pembandingan deskriptif; beberapa aturan dapat aktif pada satu pertandingan, sehingga efeknya tidak boleh dijumlahkan atau diberi tafsir kausal.

Data melewati 10 hash versi kode dan beberapa kebijakan September. Hasil keseluruhan adalah audit historis, bukan estimasi bersih konfigurasi saat ini. Angka mentah per fixture dan hitungan lengkap tersimpan dalam [`ou_transition_audit_2026-10-02.json`](ou_transition_audit_2026-10-02.json). Reproduksi: `python3 reports/audit_ou_transitions_2026_10_02.py`.

Jejak implementasi: distribusi dasar di [`ensemble.py`](../backend/core/math/ensemble.py) dan [`ou_probability.py`](../backend/core/ou_probability.py); aturan arah, line, dan gate di [`market_service.py`](../backend/services/market_service.py); quote di [`totals_quote.py`](../backend/core/totals_quote.py); kandidat EV di [`best_bet_aggressive_service.py`](../backend/services/best_bet_aggressive_service.py); keputusan akhir di [`deepseek_best_bet_service.py`](../backend/services/deepseek_best_bet_service.py); bukti hasil di [`ou_forward_evaluation_service.py`](../backend/services/ou_forward_evaluation_service.py).

## Waterfall keputusan

| Transisi | Hasil pada kohort | Pembacaan |
|---|---:|---|
| Distribusi dasar → probabilitas Over 2.5 | 244 pertandingan selesai punya quote 2.5 valid | Brier model **0,26901**, pasar **0,24746**; selisih model−pasar +0,02155. CI 95% bootstrap pertandingan [+0,0083; +0,0354], blok tanggal [+0,0089; +0,0275]. Bias rata-rata model −0,01 poin persentase: bias agregat yang kecil menyembunyikan kesalahan per pertandingan. |
| Probabilitas dasar → arah λ | 270 distribusi tersedia; arah λ berlawanan dengan outcome yang lebih mungkin menurut distribusi pada 8 pertandingan | Pada 244 pertandingan selesai dengan quote 2.5, arah λ benar 127 kali (52,0%). Ambang λ dan distribusi gol tidak selalu memberikan arah yang sama; pemeriksaan konsistensi hilir membalik 4 pilihan akhir. |
| Arah λ → GAP | 45 perubahan arah; 39 memiliki skor dan dua quote 2.5 valid | Pilihan sesudah GAP menghasilkan **−7,985 unit** relatif terhadap arah sebelumnya pada 39 pasangan (−0,205 unit/pasangan). CI mean [−0,765; +0,390]. |
| GAP → H2H | 15 perubahan; 14 pasangan dapat dinilai | +5,882 unit relatif terhadap arah sebelumnya (+0,420/pasangan); CI [−0,598; +1,455]. |
| H2H → xGA | 26 perubahan; 24 pasangan dapat dinilai | +0,705 unit (+0,029/pasangan); CI [−0,741; +0,786]. |
| xGA → DCI | 8 perubahan; seluruhnya dapat dinilai | −3,285 unit (−0,411/pasangan); CI [−1,396; +0,952]. |
| Arah → pemindaian line | 68 hasil `line_scan` memilih 3.5; 75 pilihan terbit memakai 3.5 setelah aturan lanjutan | Pada 67 pasangan selesai dengan kedua quote, line 3.5 memberi +1,757 unit relatif ke 2.5 pada arah sama (+0,026/pasangan); CI [−0,150; +0,204]. Under saja: 59 pasangan, +0,009/pasangan. |
| Aturan setelah line | 7 redirect Premier League; 4 pembalikan konsistensi probabilitas | Hitungan ini menjelaskan selisih 68 hasil scan dan 75 pilihan akhir 3.5; masing-masing perlu evaluasi tersendiri pada kohort lebih besar. |
| Pilihan → quote exact | 261/270 punya quote pilihan yang valid sebelum kickoff; 9 tidak | Kesembilan yang tanpa quote masuk `MISSING_EXACT_QUOTE`. Tidak ditemukan kasus di mana line alternatif 2.5/3.5 pada arah sama ber-quote valid ketika line pilihan tidak ber-quote dalam kohort ini. |
| Selector → gate publikasi | 119/270 gated pada hasil selector; 128/270 pada hasil terbit | 9 gate tambahan muncul setelah selector. Alasan gate akhir: edge floor 100, MinOdds 9, quote hilang 9, suppress line 9, league block 1. Angka ini merefleksikan kebijakan berbeda sepanjang September. |
| Quote/gate → kandidat ekonomi | 218/270 punya kandidat O/U, 108 kandidat O/U eligible | 52 tidak membentuk kandidat O/U; 110 kandidat O/U terbentuk tetapi tidak eligible. Alasan penolakan bisa lebih dari satu: net EV nonpositif 145 catatan, kartu gated 75, exclusion pertandingan 3, robust EV rendah 2. |
| Kandidat → Best Bet | 77 O/U dipilih; 31 O/U eligible kalah dari market lain; 98 pertandingan tidak punya kandidat eligible dari market mana pun | DeepSeek memilih kandidat ber-ranking teratas pada 170/172 pertandingan yang menghasilkan Best Bet. Dua pengecualian terjadi 19 September pada era kebijakan sebelum penyaringan 1X2/DC diperbaiki. |

## Hasil yang sudah selesai

Ada 244 kontrak O/U dengan entry exact valid dan settlement selesai. Bila semua pilihan O/U itu dipasang secara hipotetis, ROI berdasarkan pilihan akhir adalah: Over 2.5 **−13,76%** (148), Under 2.5 **−20,47%** (29), Under 3.5 **−8,90%** (59), dan Over 3.5 **−1,11%** (8). Angka per line sangat dipengaruhi pemilihan pertandingan dan tidak menilai market secara umum.

Pada 72 pertandingan selesai yang **benar-benar menampilkan O/U sebagai Best Bet di snapshot**, kontrak O/U menghasilkan −19,306 unit atau **−26,81% per satu unit**. CI bootstrap pertandingan untuk mean profit [−47,08%; −5,48%]. Namun hasil itu mencampur kebijakan dan versi kode September. Pada 36 snapshot sejak 26 September, baru 20 pertandingan selesai dan hanya 9 O/U Best Bet yang selesai: −3,305 unit, ROI −36,72%, dengan CI [−100%; +27,61%]. Sampel baru ini belum dapat menetapkan performa kebijakan saat ini.

Pada 72 kontrak yang sama, **EV bruto yang diperkirakan saat publikasi rata-rata +18,01%**, sedangkan profit bruto aktual −26,81%. Selisih berpasangan aktual−perkiraan adalah −44,83 poin persentase per kontrak (CI bootstrap [−66,60; −22,67] poin). Pada sembilan kontrak selesai sejak 26 September, perkiraan EV bruto +12,67% dan hasil aktual −36,72%; sampel ini masih terlalu kecil untuk kesimpulan tentang revisi terbaru. Perbandingan memakai EV bruto agar konsisten dengan profit ledger sebelum buffer biaya eksekusi.

Pemeriksaan silang pada seluruh 77 O/U Best Bet menemukan odds pilihan terbit dan odds entry ledger cocok dalam toleransi pembulatan 0,002. Dengan demikian P/L ledger yang dipakai untuk kelompok ini merujuk pada harga kontrak yang sama.

Hitungan Best Bet historis memuat **71 pilihan 1X2** dan **1 Double Chance**. Kode saat ini mengecualikan market tersebut sebelum pembentukan kandidat; snapshot itu berasal dari periode sebelum perbaikan penyaringan. Karena itu hitungan 77 O/U Best Bet dan ROI historis tidak boleh dibaca sebagai satu eksperimen kebijakan yang konsisten.

## Penilaian setiap titik keputusan

1. **Probabilitas dasar adalah temuan paling kuat.** Pada pertandingan yang mempunyai quote 2.5, pasar mengungguli distribusi kanonik dengan interval selisih Brier di atas nol. EV O/U Best Bet juga terlalu optimistis pada 72 kontrak selesai yang sama. Mengubah gate atau ranking tanpa menguji probabilitas yang mendasari EV tidak menyelesaikan masalah ini.
2. **Atribusi aturan arah masih lemah.** GAP tampak merugikan pada pasangan yang ia ubah, H2H tampak membantu, xGA hampir netral, dan DCI tampak merugikan. Seluruh CI profit perubahan arah mencakup nol. Ini cukup untuk memprioritaskan replay/forward per aturan, belum cukup untuk mematikan atau mempromosikan salah satunya.
3. **Pemindaian line belum menunjukkan keuntungan yang jelas.** Pergeseran ke 3.5 nyaris netral relatif terhadap 2.5 pada pertandingan ber-quote kedua line. Sampel 67 dan kebijakan campuran membatasi kesimpulan. Kontrak quote exact bekerja pada kohort ini: kasus line pilihan tidak ber-quote memang ditahan dan tidak menyembunyikan line alternatif ber-quote dalam ruang 2.5/3.5.
4. **Gate berbasis edge tidak terbukti memperbaiki hasil pada gabungan historis.** Pilihan ter-gate dengan quote valid mencatat ROI hipotetis −10,71% (110), sedangkan yang terbuka −14,82% (134). Komposisi harga, line, dan kebijakan berbeda; selisih hit rate/ROI antarkelompok ini bukan efek kausal gate. Gate quote dan waktu tetap merupakan syarat integritas.
5. **Keputusan DeepSeek hampir selalu mengikuti ranking kandidat yang sudah dibentuk.** Hanya 2/172 pilihan Best Bet berbeda dari kandidat eligible ber-ranking teratas, keduanya pada periode kebijakan lama. Nilai tambah DeepSeek terhadap ranking deterministik belum dapat diukur dari audit O/U ini; perlu evaluasi hasil semua kandidat pada fixture yang sama dan periode kebijakan tetap.

## Batas data dan tindak lanjut

- Snapshot hanya tersedia pada tanggal tertentu selama 5–28 September. Audit tidak mewakili seluruh pertandingan dalam database.
- Skor akhir diambil dari `matches` sebagaimana tersimpan sekarang. Identitas fixture dan aturan extra time tidak diaudit ulang di sini.
- CI bootstrap tidak mengoreksi banyaknya transisi yang diamati. CI aturan arah dihitung pada fixture yang benar-benar berubah dan mempunyai kedua quote; ukuran sampelnya kecil.
- Penilaian EV final memerlukan probabilitas yang baik. Langkah berikut yang paling informatif adalah evaluasi forward probabilitas dasar versus pasar pada satu versi kebijakan tetap, lalu replay aturan GAP/H2H/xGA/DCI secara terpisah pada snapshot input identik. Setelah itu, bandingkan pemilihan line dan ranking Best Bet pada kandidat exact yang sama.

Tidak ada konfigurasi, prediksi produksi, atau tabel hasil yang diubah oleh audit ini.
