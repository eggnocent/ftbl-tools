# Draft tujuan production: best bet lebih sering muncul

Permintaan pengguna: keputusan production lebih berani, dengan target coverage sekitar/minimal 80%. Coverage berarti frekuensi rekomendasi, bukan akurasi atau tingkat kemenangan. Definisi rekomendasi masih menunggu pilihan pengguna; belum ada perubahan policy production.

## Baseline dan kelayakan

Audit generate 16 Agustus–5 September: 45/315 pertandingan memiliki best bet (14,3%). Di antara 280 pertandingan yang masuk evaluasi ekonomi: 45/280 (16,1%). Target 80% pada denominator kedua berarti 224 pertandingan.

Menghilangkan kegagalan waktu LLM saja menyisakan paling banyak 73 pertandingan yang saat itu memiliki kandidat eligible. Menghilangkan hanya penalty ketidakpastian menghasilkan 118 kandidat fixture, dan sekadar mensyaratkan salah satu EV mentah positif dengan gate awal yang sama hanya menyediakan 130 fixture. Semua angka ini menjelaskan keterbatasan struktur saat ini, bukan estimasi hasil policy baru.

Jadi target 80% memerlukan perubahan definisi kelayakan/pembentukan kandidat, bukan sekadar perubahan prompt agar DeepSeek lebih berani.

## Definisi metrik yang diusulkan

- Metrik utama: fixture prematch dengan best bet / seluruh fixture prematch dalam scope rilis yang memiliki data minimum dan quote valid, satu keputusan per fixture.
- Eligibility input ditentukan sebelum ranking, bukan setelah gate market/EV; tidak boleh mengecilkan denominator menggunakan hasil selector untuk membuat coverage tampak tinggi.
- Metrik pendamping: coverage terhadap seluruh generate, jumlah data/quote tidak valid, temporal exclusion, alasan abstain, dan kegagalan teknis.
- Definisi dan scope dibekukan sebelum periode evaluasi. Target 80% tidak digunakan untuk memilih threshold dari cohort tiga minggu sebelumnya.

## Dua arti best bet yang perlu dibedakan

1. **Rekomendasi taruhan agresif:** model memilih lebih banyak kandidat, tetapi input/quote/settlement harus valid dan EV yang dihitung tetap dilaporkan jujur. Angka 80% merupakan target coverage yang diuji, bukan jaminan ada kontrak menguntungkan pada 80% pertandingan.
2. **Pilihan analisis paling baik:** dapat ditampilkan meski semua kontrak memiliki EV negatif, tetapi status tersebut tidak boleh disamarkan menjadi rekomendasi bernilai positif. Coverage pilihan analisis dan rekomendasi taruhan harus diukur terpisah.

## Bagian eksekusi yang sama untuk kedua opsi

1. Sisihkan waktu untuk selector final, dengan deadline evidence lebih awal daripada deadline prediction. Timeout evidence tidak membatalkan sisa waktu selector.
2. Pisahkan validasi input/quote/settlement dari aturan preferensi confidence/prior. Identifikasi gate mana yang bisa menjadi bobot ranking, dengan alasan per aturan, tanpa membuka semua market secara otomatis.
3. Bangun kandidat dari kontrak yang benar-benar tersedia, hitung probabilitas dan EV konsisten, lalu kirim kandidat terverifikasi ke selector. Memperluas market memerlukan kontrak settlement dan sumber odds yang sudah tervalidasi.
4. Rekam alasan hasil akhir secara lengkap dan uji kehilangan kandidat akibat error teknis.
5. Sambungkan settlement idempoten dan evaluasi forward. Ukur coverage bersama hasil/kalibrasi; coverage sendiri tidak menyatakan kualitas strategi.
6. Rilis menggunakan policy/version baru. Pertahankan manifest dan evidence eksperimen O/U yang telah dibekukan; jangan mencampur versi baru ke cohort lama tanpa deklarasi perubahan.

Pemilihan opsi menentukan perubahan ekonomi dan tampilan. Draft ini belum menetapkan threshold baru atau menjanjikan coverage 80% akan tercapai.
