# Best Bet — kritik adversarial dan deep-research

Tanggal: 2026-08-09

## Kesimpulan eksekutif

Flow Best Bet saat ini cukup kuat sebagai safety gate, tetapi belum layak disebut mesin pemilih taruhan yang mengoptimalkan profit. Ia lebih tepat disebut **risk-adjusted market selector**: kandidat dipilih dari `confidence × accuracy_prior`, sementara odds terutama dipakai sebagai gate, fallback, dan readiness check.

Kritik paling kerasnya: sistem dapat memilih market dengan hit-rate historis tinggi meskipun expected value-nya kalah dari kandidat lain. Itu bertentangan dengan tujuan Best Bet bila Best Bet dimaknai sebagai taruhan dengan expected return terbaik.

## Rekonstruksi flow aktual

Entry point utama adalah `backend/services/market_service.py::_python_select_markets`.

1. Poisson/lambda, statistik, arah Turn-1 LLM, dan odds dibentuk menjadi kandidat 1X2, O/U, AH, EU, BTTS, dan Double Chance.
2. Setiap market menjalani gate data, line, odds, confidence, dan market-specific heuristics.
3. Pool Best Bet utama hanya berisi O/U, AH, BTTS, dan Double Chance. 1X2 serta EU dikecualikan dari pool utama.
4. Skor kandidat dihitung sebagai `score = confidence_pre_platt × empirical_prior`.
5. Jika tidak ada kandidat, sistem mencoba fallback berbasis edge. EU memiliki jalur rescue tersendiri bila exact equivalent quote tersedia.
6. MinOdds dapat menggugurkan kandidat dan memicu re-selection.
7. Platt/caps/reliability policy/NT divergence dapat mengubah confidence atau menghapus kandidat setelah pemilihan awal.
8. `prediction_readiness_service` menjadi pagar publikasi terakhir: odds hilang/stale, identitas inti hilang, atau kontrak line tidak executable menyebabkan Best Bet disuppress.

Lokasi utama:

- `market_service.py:4051` — score pool dan hard exclusions.
- `market_service.py:4520` — argmax score.
- `market_service.py:4563` — minimum conviction dan edge fallback.
- `prediction_readiness_service.py:74` — readiness publikasi.

## Kritik 1 — objective utama salah untuk taruhan

`confidence × prior` bukan expected value. Untuk decimal odds `o` dan probabilitas terkalibrasi `p`, taruhan biner sederhana memiliki:

`EV = p × (o - 1) - (1 - p)`

atau setara dengan `p × o - 1`.

Dua kandidat dapat memiliki hit-rate berbeda tetapi EV terbalik karena harga berbeda. Sistem sekarang hanya menggunakan edge sebagai hard gate/fallback; edge tidak menjadi objective utama saat `_bb_scores` dihitung.

Konsekuensinya:

- prior historis dapat mengalahkan kandidat dengan EV lebih besar;
- odds rendah dapat terlihat aman karena confidence/prior tinggi, walaupun margin bookmaker membuat return tidak menarik;
- Double Chance memiliki edge floor 5%, tetapi itu tambalan market-specific, bukan objective konsisten lintas market;
- AH/EU memiliki settlement berbeda, sehingga hit-rate sederhana tidak dapat dibandingkan tanpa mengonversi payout/half-win/push ke return.

Studi Walsh–Joshi menunjukkan bahwa model yang dipilih berdasarkan calibration mengungguli pemilihan berdasarkan accuracy dalam eksperimen betting mereka; tujuan taruhan adalah menemukan mispricing terhadap odds, bukan hanya menebak pemenang.

Referensi: https://arxiv.org/abs/2303.06021

## Kritik 2 — confidence belum diperlakukan sebagai probabilitas kontrak

Kode membedakan `model_probability` dan `confidence`, tetapi Best Bet masih memakai `confidence` untuk score. Itu hanya sah bila confidence benar-benar probabilitas keberhasilan yang terkalibrasi. Di flow ini confidence juga dapat berarti risk haircut, cup cap, data-poor cap, NT cap, LLM modulation, atau sentinel `0.52` untuk market yang digate.

Satu angka akhirnya dipakai untuk dua fungsi:

- probabilitas outcome;
- keyakinan terhadap kualitas data/model.

Keduanya seharusnya dipisah. Odds/EV membutuhkan probabilitas outcome. Seleksi risiko membutuhkan uncertainty atau reliability penalty. Mengalikan confidence dengan prior mencampur probabilitas, kualitas data, dan prior historis dalam satu skor yang tidak memiliki interpretasi probabilistik tunggal.

Referensi: https://projecteuclid.org/journals/annals-of-statistics/volume-39/issue-5/Evaluating-probability-forecasts/10.1214/11-AOS902.pdf

## Kritik 3 — prior historis berisiko policy leakage dan selection bias

Pemilihan Best Bet menggunakan prior yang di-hardcode per line/market. Komentar kode sendiri membedakan populasi Best Bet, populasi penuh, Wilson lower bound, dan replay yang berbeda. Itu bukan populasi yang sama.

Risikonya:

- prior yang dihitung dari prediksi yang sudah memenangkan argmax mengkondisikan statistik pada keputusan yang sedang hendak diinformasikan;
- threshold dan prior telah berulang kali dituning berdasarkan korpus yang sama;
- kombinasi banyak gate, line exception, liga modifier, dan rescue path membuat jumlah eksperimen efektif jauh lebih besar daripada yang terlihat di satu file;
- skor konservatif tetap dapat overfit karena rule selection-nya kompleks.

Bailey dkk. memperingatkan bahwa holdout biasa tidak cukup ketika banyak strategi diuji lalu strategi terbaik dipilih, dan mengusulkan Probability of Backtest Overfitting/CSCV.

Referensi: https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253

## Kritik 4 — satu bookmaker bukan market truth

Flow memakai odds 1xBet sebagai execution source dan menghitung implied probability melalui de-vig/normalisasi. Itu berguna untuk menguji keterlaksanaan, tetapi bukan bukti bahwa harga tersebut adalah fair probability atau sharp consensus.

Satu bookmaker dapat memiliki margin, limit policy, stale quote, dan bias market-specific. Literatur fixed-odds menunjukkan bahwa favourite-longshot bias tidak netral terhadap probabilitas; struktur margin 1X2 juga berbeda dari Asian Handicap.

Implikasinya: `edge = model_probability - implied_probability` belum otomatis alpha. Ia baru menjadi kandidat alpha setelah mempertimbangkan margin, source quality, closing price, line movement, dan konsistensi lintas bookmaker/exchange.

Referensi: https://academic.oup.com/oep/article/78/1/90/8244336

## Kritik 5 — Best Bet belum memiliki evaluator terpadu

Evaluasi forward tersedia per market, tetapi belum ada satu snapshot immutable yang menyimpan:

- seluruh kandidat;
- score masing-masing kandidat;
- runner-up dan gap terhadap pemenang;
- exact quote dan odds entry;
- semua exclusion reason;
- versi policy/selector;
- keputusan aktif versus suppressed;
- realized return dan closing-line movement.

`Match.best_bet` hanya menyimpan keputusan final, sehingga re-predict dapat mengganti keputusan historis. Ini membuat audit “mengapa Best Bet dipilih saat itu” rapuh.

## Kritik 6 — hit-rate dan ROI belum dipisahkan

Best Bet memakai prior hit-rate, sedangkan user membutuhkan performa ekonomi. Untuk AH/EU, settlement dapat menghasilkan win, half-win, push, half-loss, dan loss. Mengubah semuanya menjadi Boolean menghilangkan informasi payout.

Laporan Best Bet harus memisahkan hit rate, stake-weighted return, ROI, average odds, implied break-even, CLV, drawdown, losing streak, calibration/ECE/Brier/log loss, serta dampak komisi/limit/slippage.

Kelly juga hanya bermakna bila probabilitas input terkalibrasi dan payoff contract jelas.

Referensi: https://onlinelibrary.wiley.com/doi/abs/10.1002/j.1538-7305.1956.tb03809.x

## Hal yang sudah baik

- exact quote diwajibkan untuk AH/O-U/EU sebelum edge dianggap executable;
- market gated tidak boleh menjadi Best Bet;
- odds stale/missing dapat menahan publikasi;
- kandidat readiness yang gagal disimpan sebagai suppressed;
- LLM tidak diberi otoritas akhir atas pemilihan market;
- pipeline memiliki forward evidence untuk beberapa market;
- regression test menjaga sinkronisasi confidence dan structural gate.

## Prioritas perbaikan

1. Jadikan robust expected return sebagai objective utama, bukan `confidence × prior`.
2. Pisahkan `outcome_probability`, `uncertainty`, dan `policy_prior`.
3. Hitung EV dengan settlement engine yang sama untuk semua market.
4. Gunakan shrinkage/lower confidence bound sebagai uncertainty penalty, bukan pengganti probabilitas.
5. Bangun `BestBetDecisionSnapshot` append-only dengan candidate pool, score, quote, reason, runner-up, policy version, dan outcome.
6. Bekukan policy untuk forward test; lakukan walk-forward dan correction terhadap multiple testing sebelum mengganti prior.
7. Tambahkan benchmark odds: execution price, consensus/sharp price bila tersedia, dan closing price.
8. Tetapkan kelulusan berdasarkan ROI lower confidence bound, CLV, calibration, dan stabilitas lintas liga/season—bukan hit-rate agregat saja.

## Verdict

Secara engineering, Best Bet sudah memiliki banyak pagar keamanan. Secara research, selector saat ini masih **heuristic ranking system**, belum expected-value decision engine.

Perbaikan EU negative-line readiness menutup bug kontrak eksekusi, tetapi tidak menyelesaikan masalah metodologis inti di atas.
