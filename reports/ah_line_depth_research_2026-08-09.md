# Asian Handicap: Underdog +0.25 dan Heavy Favourite -1.25

Date: 2026-08-09

## Pertanyaan

Apakah selector AH menangani dua keadaan yang berbeda secara benar?

1. Tim underdog diberi `+0.25`.
2. Tim besar melawan tim lebih lemah layak diberi `-1.25`.

## Aturan pasar yang harus dipenuhi

- `+0.25` dan `-1.25` adalah quarter handicap: stake dibagi 50/50 ke dua line
  tetangga. Pinnacle menyatakan `-1.25` berarti `-1` dan `-1.5`, masing-masing
  memakai setengah stake. [Pinnacle betting rules](https://www.pinnacle.com/en/future/betting-rules/)
- Karena itu, seri pada `+0.25` adalah half-win; kemenangan favourite tepat satu
  gol pada `-1.25` adalah half-loss. Ini sejalan dengan pembahasan formal
  quarter-handicap sebagai gabungan whole dan half handicap dalam
  [Constantinou (2022)](https://journals.sagepub.com/doi/full/10.3233/JSA-200588).
- Literatur tersebut juga menilai AH dengan selisih antara probabilitas model dan
  payoff/implied market probability, serta menguji berbagai threshold keputusan;
  tidak mendukung pemilihan line hanya dari status favourite/underdog.
- Studi besar lain atas 84.230 pertandingan menekankan bahwa AH memiliki
  full-win, refund, dan half-win/half-loss yang tidak dapat direduksi menjadi
  probabilitas biner dari dua odds saja; line exact dan refund harus dimodelkan
  secara eksplisit. [Hegarty & Whelan, working paper](https://mpra.ub.uni-muenchen.de/116925/1/MPRA_paper_116925.pdf)

## Kondisi kode saat ini

### Underdog `+0.25`

Status: **matematikanya benar, kebijakan seleksinya masih kasar.**

- `backend/core/ah_settlement.py` membagi quarter line ke dua leg dan memberi
  `+0.25` saat seri sebagai `half_win`.
- `backend/core/prediction/ah_margin_surface.py` menghitung effective-cover
  `+0.25` sebagai full win ditambah 75% half-win; ini konsisten dengan split-leg.
- `backend/services/market_service.py` memilih underdog saat
  `abs(expected_margin) < 0.50`, lalu membangun kandidat `+0.25`, `+0.50`, dan
  `+0.75`. Target depth memakai `L*` atau expected margin dan kemudian diikat
  ke quote exact.

Risiko: `0.50` adalah hard switch. Ia tidak membandingkan value seluruh ladder
untuk memutus apakah `+0.25` memang line terbaik; price-aware selector baru
masih shadow-only. Selain itu, snap quote dapat memindahkan target `+0.25` ke
line yang lebih dalam apabila hanya line tersebut yang tersedia.

### Heavy favourite `-1.25`

Status: **line dan settlement didukung; kebijakan produksi tidak konsisten.**

- Kandidat favourite memang mencakup `-1.25` sampai `-2.75`.
- Untuk kompetisi klub biasa, policy depth cap membuang semua line di atas
  `-0.75`. Line dalam hanya diizinkan untuk kompetisi tim nasional ketika
  `lambda_max / lambda_min >= 2.5`; cap lalu menjadi `2.75`.
- `-1.25` sendiri diselesaikan dengan benar: menang tepat satu gol = half-loss,
  menang dua gol atau lebih = full win.
- AH dengan `|line| >= 1.00` tetap dikeluarkan dari Best Bet, tetapi masih dapat
  muncul sebagai rekomendasi market utama.

## Bug yang direproduksi

Ada **policy-cap bypass setelah quote snapping**.

Reproduksi menggunakan selector produksi:

| Konteks | Target policy | Ladder tersedia | Hasil akhir |
|---|---:|---:|---:|
| Liga klub, `expected_margin=+1.4` | Home `-0.75` | hanya Home `-1.25` | Home `-1.25` |
| Konteks sama | Home `-0.75` | Home `-0.75`, Home `-1.25` | Home `-0.75` |

Penyebabnya: cap diterapkan ketika kandidat model dibangun, tetapi
`select_target_matched_exact_ah` kemudian mencari quote terdekat tanpa batas
kedalaman. Akibatnya, bila satu-satunya quote pada sisi itu adalah `-1.25`, snap
melewati cap `-0.75` dan menjadikannya kontrak produksi yang executable.

Efek samping yang sama berlaku pada cap momentum dan cap missing striker, karena
keduanya juga diterapkan sebelum snapping. Secara simetris, underdog target
`+0.25` dapat tersnap ke `+1.25` bila quote yang lebih dangkal tidak ada.

## Kesimpulan research

- Sistem **sudah benar secara settlement** untuk `+0.25` dan `-1.25`.
- Sistem **belum konsisten secara risk policy**: deep line klub normal dilarang
  pada tahap target, tetapi dapat muncul kembali pada tahap contract binding.
- Karena AH adalah pasar yang sangat bergantung pada line dan harga exact,
  memindahkan line tanpa memeriksa policy cap mengubah risiko taruhan. Literatur
  AH menekankan evaluasi pada payoff/odds serta threshold keputusan, bukan sekadar
  arah team strength. [Constantinou (2022)](https://journals.sagepub.com/doi/full/10.3233/JSA-200588)
  Model probabilitas juga wajib menghormati refund/partial refund dari line exact,
  bukan menyamakan `-0.75` dan `-1.25`. [Hegarty & Whelan](https://mpra.ub.uni-muenchen.de/116925/1/MPRA_paper_116925.pdf)

## Rekomendasi implementasi

1. Tambahkan `max_abs_line` pada `select_target_matched_exact_ah`; filter quote
   candidate sebelum ranking nearest-target.
2. Dari `market_service`, kirim cap aktif (`0.75` untuk klub normal, `2.75`
   hanya untuk NT extreme mismatch) ke selector exact-quote tersebut.
3. Jika tidak ada quote exact dalam policy cap, jangan snap ke line lebih dalam;
   hasil harus `MISSING_ALLOWED_EXACT_QUOTE` dan AH tidak executable/Best Bet.
4. Simpan `depth_cap`, `snap_rejected_outside_cap`, dan line kandidat yang ditolak
   dalam forward evidence agar dampak coverage dapat diukur.
5. Setelah bug cap ditutup, gunakan arm `price_aware_shadow_v1` untuk menilai
   apakah club heavy favourite membutuhkan perluasan cap berbasis bukti forward,
   bukan hardcode `-1.25` dari status “tim besar”.

## Acceptance tests yang diperlukan sebelum perbaikan dipromosikan

- Underdog `+0.25`, skor seri, settle sebagai half-win.
- Favourite `-1.25`, menang satu gol, settle sebagai half-loss; menang dua gol,
  settle sebagai full win.
- Klub normal: target `-0.75` dengan ladder hanya `-1.25` menghasilkan no-bet,
  bukan `-1.25`.
- NT extreme mismatch: ladder `-1.25` tetap boleh dipilih bila semua syarat
  extreme terpenuhi.
- Target dan quote berada dalam cap: snap tetap executable dan probability/edge
  dihitung ulang untuk line exact.
