# Flow Over/Under — pembacaan kode 5 September 2026

Ruang lingkup: alur generate prediction dari UI sampai pemilihan O/U, Best Bet, persistence, value badge, settlement, dan evidence forward. Dibaca dari source saat ini; laporan 8 Agustus hanya dipakai sebagai konteks historis. Source produksi tidak diubah. Database diperiksa melalui SQLite `mode=ro` dan `query_only=ON`. Tidak menjalankan scrape, panggilan LLM, atau generate prediction produksi.

## 1. Peta alur aktual

```mermaid
flowchart TD
    UI[Generate di halaman match] --> API[POST /api/predict/id]
    API --> PS[PredictionService: stats, form, lineup, konteks, odds]
    BOOK[1xBet totals: G17 dan G99] --> ODDS[MatchOdds lalu totals_lines]
    ODDS --> PS
    PS --> LAM[Lambda home/away dan variance]
    LAM --> MAT[Ensemble Poisson/NB + Dixon-Coles]
    MAT --> TAB[ou_table + intensity smile]
    MAT --> DIST[total_distribution tanpa smile]
    PS --> GAP[GAP: shots, xGA proxy, corners, implied O2.5]
    TAB --> SEL[Python: arah lalu line 2.5 atau 3.5]
    GAP --> SEL
    ODDS --> SEL
    SEL --> GATE[Confidence, cross-market, gates, exact quote]
    GATE --> READY[Readiness]
    READY --> ECON[Kontrak settlement dan robust EV]
    DIST --> ECON
    ECON --> DS[DeepSeek pilih kandidat eligible atau No Bet]
    DS --> SAVE[Prediction + Match.best_bet + snapshots]
    SAVE --> VIEW[UI: pick, odds, confidence, NO BET, VALUE]
    SAVE --> VALUE[Value detector: model dari reasoning vs exact implied]
    SAVE --> FWD[Evidence O/U: entry pertama per match-arm]
    FWD --> CLOSE[Closing quote arah dan line identik]
    CLOSE --> SETTLE[Settlement dan report forward]
```

Diagram menggambarkan jalur utama. Ada cabang canary, shadow, backtest, serta analisis AI terpisah yang dijelaskan di bawah.

## 2. Titik masuk dan data

- `frontend-v2s/app/composables/usePrediction.ts:64`: POST prediction, buka log SSE, polling status setiap 10 detik.
- `backend/api/routes.py:2445`: enqueue background task; permintaan identik yang masih berjalan dideduplikasi. Parameter backtest/persist/season memengaruhi mode.
- `backend/services/prediction_service.py`: menyiapkan statistik tim, venue, form, H2H, standings, lineup/player features, identitas kompetisi, dan snapshot audit sebelum `predict_match()`.
- `backend/services/odds_service.py:154`: fetch aktif hanya dari 1xBet. Fetch sukses mengganti odds lama; fetch kosong mempertahankan data sebelumnya.
- `backend/scraper/oneXbet_odds.py:163`: totals menggabungkan G17 (Over T9, Under T10) dengan G99 quarter-line (Over T3827, Under T3828). Hanya line yang punya kedua sisi disimpan. `home_odds` berarti **Over**, `away_odds` berarti **Under** untuk market totals.
- `backend/services/odds_service.py:211`: summary memakai generasi terbaru per market/line dalam window lima menit; rata-rata harga kemudian di-de-vig dengan helper Shin. `totals_lines` berisi seluruh ladder beserta timestamp per line. `totals` memilih 2.5 jika tersedia, selain itu line pertama.

`totals` adalah field kompatibilitas, bukan bukti bahwa line tersebut selalu main line bandar yang paling likuid. Summary generik juga tidak memfilter bookmaker; sumber tunggal dijamin oleh jalur ingestion aktif, bukan tipe summary.

## 3. Dari statistik ke distribusi gol

Di `prediction_service`, statistik sudah dapat mengalami venue shrink, penyesuaian home advantage/kompetisi, opponent-xGA, DC ratings, lineup, dan fitur pemain. Saat DC ratings aktif, beberapa jalur melepas opponent adjustment naif agar tidak dihitung dua kali (`prediction_service.py:1190`). Hook pemain tidak otomatis aktif untuk semua pertandingan.

`llm_service.py:3000` mengambil lambda dengan prioritas:

```text
adj_lambda → xG venue home/away → xG overall → 1.3
```

Sesudah itu terdapat penyesuaian kondisional: kompetisi cup/UEFA, shrink timnas, offensive efficiency, momentum xG L5, momentum defensif xGA L5, blend DC ratings dengan guard, market anchoring timnas tertentu, dan state knockout/phase. Maka lambda final bukan sekadar rata-rata xG mentah.

`backend/core/math/ensemble.py:133` membangun matriks skor:

1. Poisson sebagai basis; NB dipakai jika parameter variance kedua tim memadai. Sampel yang diketahui kurang dari 10 menonaktifkan NB.
2. Bobot default NB 65% liga, 45% cup, 55% timnas; liga tertentu menaikkan hingga 80%, liga low-data memakai bobot khusus. Tanpa NB efektif kembali ke Poisson.
3. Support skor adaptif, bukan grid keras 0–6; massa tail diperiksa.
4. Koreksi Dixon-Coles pada skor rendah dan normalisasi matriks.
5. Marginalisasi menghasilkan `total_distribution`, `ou_table`, `at_table`, BTTS, 1X2, serta market lain.

`ou_table[line]` menyimpan **P(Over line) dalam persen**. Untuk half-line, P(Under) adalah komplemennya. Whole/quarter-line membutuhkan settlement eksplisit, bukan komplemen biner sembarang.

Ada koreksi intensity smile setelah pembentukan tabel: faktor Over 2.5 = 1.030 dan Over 3.5 = 1.055, dilemahkan jika NB aktif. Koreksi mengubah tabel O/U/Asian totals, **tidak mengubah matriks atau `total_distribution`** (`ensemble.py:306`).

## 4. GAP dan pemilihan arah

GAP di `backend/core/math/gap.py:78` membentuk volume serangan/pertahanan dari shots, xG/xGA proxy, goals proxy, serta corners. Shots serangan: data asli → xG × 11 → goals × 5. Shots pertahanan umumnya proxy xGA × 11 atau goals conceded × 5. Jadi kategori “real shots” tidak berarti seluruh komponen GAP observasi langsung.

Probabilitas GAP O2.5 memakai regresi logistik terhadap `gap_combined` dan implied pasar O2.5. Koefisien lokal menyebut 258 sampel; angka akurasi di artifact adalah metadata fitting, bukan hasil validasi forward baru.

Urutan keputusan di `backend/services/market_service.py:2212`:

| Tahap | Aturan yang dieksekusi |
|---|---|
| Arah awal | Lambda total ≥2.65 → Over; cup dan Premier League memakai 2.80. UEFA dengan policy memakai P(O2.5), termasuk logit adjustment jika phase aktif. |
| GAP blend | Jika GAP tersedia, arah ditentukan ulang dari blended P(O2.5) ≥50%. Bobot default 0.70 untuk shots kedua tim, maksimal 0.50 untuk tier berbasis daftar liga xGA, maksimal 0.30 untuk proxy. Premier League = 0. |
| Disagreement | Selisih ensemble/GAP ≥20pp membatasi bobot GAP maksimal 0.40. |
| H2H Over | Minimal 5 hasil, rata-rata ≥3 gol, O2.5 ≥70%, lambda total ≥2.2, dan GAP blend tidak kuat melawan (<45%). |
| H2H Under | Minimal 5 hasil, rata-rata <2 gol, O2.5 ≤33%. Override H2H dimatikan untuk klub UEFA. |
| xGA cross-check | Jika total xGA berbeda >0.5 gol dan arah berlawanan, blend 70% lambda + 30% total xGA; threshold arah 2.55. |
| DCI | Minimal 2 komponen tersedia. DCI ≥0.65 dapat membalik Over menjadi Under, kecuali cup/UEFA. |

DCI menggabungkan PPDA, rendahnya output xG, posisi klasemen, dan H2H low-scoring (`backend/core/math/dci.py`).

Implikasi penting: threshold lambda bukan keputusan final. Bahkan bobot GAP nol di PL tetap membuat cabang blend memakai probabilitas ensemble untuk menentukan arah apabila GAP tersedia. H2H/xGA/DCI selanjutnya juga dapat menimpanya.

## 5. Pemilihan line

`market_service.py:2444` mulai dari whitelist 1.5/2.5/3.5, kemudian membuang line <2.5. Jadi selector utama saat ini menghasilkan **2.5 atau 3.5**.

- Pass 1: kandidat pada arah yang sudah dipilih dengan model probability ≥60%; pilih gap model-minus-implied terbesar.
- Pass 2 jika pass 1 kosong: mencari probabilitas tertinggi yang memenuhi ≥55%; default awal tetap 2.5 dan probabilitas sesuai arah. Ambang ini bukan jaminan seluruh output ≥55%, karena default bisa bertahan.
- Jika GAP blend O2.5 <60%, Over 3.5 dilewati.
- Khusus PL: hasil Over 2.5 diarahkan ke Under 3.5 (`market_service.py:2595`). Ini aturan eksplisit, bukan hasil optimisasi EV.
- Quarter/whole-line tersedia di ingestion dan settlement, tetapi tidak masuk pencarian line produksi ini.

Pemilihan line masih boleh menggunakan implied hasil interpolasi atau konstanta liga. Kontrak eksekusi divalidasi setelah line terpilih. Jadi ini **bukan pencarian semua arah × semua line berdasarkan executable EV**. Selektor ekonomi menerima satu kandidat O/U hasil tahap tersebut; ia tidak mengulang pencarian ladder O/U.

## 6. Quote, confidence, gate, dan arti angka

`backend/core/totals_quote.py:7` menerapkan urutan:

| Sumber | Harga executable? |
|---|---|
| `exact_ladder` | Ya, arah dan line identik, implied serta raw odds valid. |
| `exact_main` | Ya, main totals berline identik. |
| `interpolated` | Tidak; hanya implied analitis, raw odds `None`. |
| `missing` | Tidak. Selector dapat menampilkan baseline konstanta untuk analisis. |

Tanpa exact quote, output `ANALYSIS_ONLY`, `entry_odds=None`, tidak eligible untuk Best Bet, dan canonical EV `None`. Legacy `edge=0` di jalur ini adalah sentinel unknown, bukan bukti fair price.

Pisahkan lima besaran:

| Field | Makna |
|---|---|
| `model_pct` | Probabilitas pick dari tabel selector, persen 0–100. |
| `confidence` | Skor rekomendasi setelah tier, risiko, calibration/caps; skala 0–1. |
| market `edge` | Awalnya model-minus-de-vig implied dalam pp; dapat diperkecil oleh heuristik. |
| `python_expected_return` / `expected_value` | Expected net profit per 1 unit stake dari distribusi settlement dan odds nyata. |
| `robust_ev` / `robust_expected_value` | EV setelah penalti uncertainty dan biaya. |

Confidence awal memakai tier di `market_service.py:604`, kemudian antara lain terkena cap Over, boost Under tertentu, DCI, disagreement GAP, dan cross-market. Platt diterapkan satu kali di tahap akhir; gate struktural akhirnya dikunci kembali ke 0.52. **52% pada market gated adalah sentinel No Bet.**

Guard penting:

- Exact edge <1.5pp (default configurable): floor confidence 0.52 dan exclude Best Bet.
- Under pada mismatch lambda ≥3.5 liga atau ≥2.5 timnas: exclude Best Bet lewat blowout guard.
- Odds exact <1.30 (default): MinOdds gate.
- BTTS No + Over ≥2.5: confidence cap dan penyusutan edge.
- BTTS Yes + Under 2.5 dengan P(1–1)<8%: bila O/U lebih lemah, dapat flip ke Over dengan rekalkulasi probabilitas, quote, edge/floor. Bila BTTS lebih lemah, BTTS menjadi No Bet.
- Gate data/kompetisi/timnas dan kebijakan Best Bet lain dapat membatasi lebih lanjut.

Kombinasi BTTS No + Over secara matematis tetap mungkin (misalnya 3–0); penanganan tersebut adalah heuristik risiko di source, bukan kontradiksi logis mutlak.

## 7. Peran LLM dan Best Bet final

Lean O/U Turn-1 kini `GENERIC_SHADOW`: mencatat agree/disagree tanpa mengubah confidence (`market_service.py:2663`). Komentar lama yang menyebut boost/penalty tidak lagi menggambarkan eksekusi.

Jalur production canary menonaktifkan legacy Turn-1. Context LLM tervalidasi dapat memengaruhi 1X2 dan margin distribution melalui bounded transform, lalu selector diulang. Helper transform tidak langsung mengubah `ou_table`/`total_distribution` (`backend/core/llm_bounded_influence.py:148`). Tetap periksa `production_canary` ketika mengaudit output lintas market.

Urutan publikasi utama di `prediction_service.py:2337` dan `:2459`:

1. Readiness memeriksa graph/data, probabilitas, ketersediaan dan status odds; kandidat O/U memerlukan exact selected-line quote.
2. `best_bet_economics_service` membangun kontrak ekonomi dari kandidat final, menghormati gate dan `bb_excluded_markets`.
3. O/U menggunakan `total_distribution` dengan lima state win/half-win/push/half-loss/loss.
4. Evaluasi robust EV; default arm yang dibaca lokal adalah `robust_ev_production`.
5. **DeepSeek memilih kandidat final dari daftar eligible, atau No Bet.** Kandidat ID, odds, probabilitas, dan market tidak boleh diciptakan LLM. Kegagalan pilihan/provider mengosongkan Best Bet, bukan fallback otomatis ke pick lama (`deepseek_best_bet_service.py:105`).

Formula implementasi `backend/core/betting_economics.py:165`:

```text
EV = Σ P(outcome) × net_profit(outcome)
robust_EV = EV − radius/2 × (max_profit − min_profit) − 0.005
eligible bila robust_EV ≥ 0.02, serta kontrak/gate valid
```

Default radius 0.10, dapat diganti estimator q90 economic error dari keputusan settled: specific contract ≥30, market ≥100, global ≥200, lalu static fallback. Ini kebijakan uncertainty implementasi, bukan bukti otomatis bahwa estimasi probabilitas sudah terkalibrasi.

Untuk O/U half-line, `EV = p × odds − 1`. Contoh aritmetika: p=0.65, odds=1.80 → EV=0.17; radius=0.10 menghasilkan robust EV=0.075 setelah buffer. Melewati threshold ekonomi masih belum menjamin DeepSeek memilih kandidat itu.

## 8. Persistence, UI, value, dan hasil pertandingan

- `prediction_service.py:2607`: generate persisted mengganti row Prediction lama. Ini representasi hasil terbaru, bukan riwayat immutable semua generate.
- `_build_prediction_rows()` di `:5949` menyimpan string seperti `Under 3.5`, confidence/raw confidence, gate, execution status, quote source, entry odds, reasoning. `model_pct` dan seluruh diagnostics ekonomi tidak disalin ke kolom Prediction di sini; audit lengkap perlu payload/snapshot terkait.
- `backend/api/routes.py:10001` mengekspos status dan frozen `entry_odds` sebagai odds UI.
- `frontend-v2s/app/pages/matches/[id].vue:2292` menampilkan pick, line, odds, Kepercayaan, badge NO BET dan VALUE.
- `odds_service.py:474`: value detector mengambil token `model=...%` terakhir dari reasoning; fallback ke confidence bila token tidak tersedia. O/U tetap harus memakai exact quote pada selected line. Threshold VALUE =7pp, berbeda dari edge floor 1.5pp dan robust-EV threshold.
- `_evaluate_prediction()` di `prediction_service.py:6128`: half-line dievaluasi boolean; whole-line push dan quarter-line tidak masuk hasil boolean (`None`).
- `ou_forward_evaluation_service.py:198`: settlement ekonomi memakai lima hasil Asian totals; quarter dibelah menjadi dua line ±0.25. Contoh total 2: Over 2.0 push, Over 2.25 half loss, Under 2.25 half win.

## 9. Evidence forward dan kondisi database lokal

`ou_forward_evaluation_service.py:72` merekam O/U terpilih, tidak mensyaratkan O/U menjadi Best Bet. Entry pertama valid per match/selector arm dipertahankan; status invalid tetap disimpan untuk observabilitas. Capture harus sebelum kickoff, memakai quote exact. Re-generate tidak membuat satu laga dihitung berulang sebagai entry valid baru.

Closing harus arah/line sama, window quote T−15 sampai T+5 menit. Quote yang belum tersedia tetap pending selama masih boleh retry. Timestamp yang lolos window adalah kontrak kode; pembacaan ini tidak memverifikasi apakah quote pascakickoff selalu prematch pada level provider.

`backend/tools/evaluate_ou_exact_line_performance.py:117` memasukkan cohort dengan entry valid, closing valid, settled, profit tersedia, evidence eligible, dan default tidak gated. Artinya 306 settled **tidak** berarti 306 eligible untuk report ini.

Snapshot read-only 5 September 2026:

| Kondisi | Jumlah |
|---|---:|
| Seluruh evidence O/U | 465 |
| Eligible + entry valid | 309 |
| Eligible + settled | 306 |
| Eligible + settled + close pending | 294 |
| Eligible + settled + close di luar window | 2 |
| Eligible + settled + close valid | 10 |
| Seluruh syarat report, termasuk tidak gated | 5 |
| Quarantine pra-integrity-fix | 83 |

Entry timestamp mencakup 2 Agustus–4 September 2026. Lima row report tersebar O2.5=2, O3.5=1, U2.5=1, U3.5=1. Ini belum cukup untuk menyimpulkan kualitas forward per line/league. Report sendiri memiliki kriteria minimal 300 eligible-settled dan 50 tiap stratum, ditambah batas konsentrasi liga dan CI ROI/CLV.

Distribusi row Prediction terbaru per match juga didominasi U3.5 (1.937), O2.5 (1.235), U2.5 (952), O3.5 (120). Ada 21 row line lain dari histori. Hitungan ini campuran era, bukan cohort performa model saat ini.

## 10. Hal yang perlu dijaga saat membahas perubahan

**A. Dua basis probabilitas O/U benar-benar berbeda.** Dengan `_compute_ensemble_markets(1.5, 1.2)` dan smile aktif, hasil lokal:

| Line | P(Over) selector | P(Over) settlement economics |
|---|---:|---:|
| 2.5 | 52.1% | 50.6375% |
| 3.5 | 30.2% | 28.5908% |

Ini direproduksi langsung melalui fungsi produksi. Value badge mengambil probabilitas selector dari reasoning, sedangkan Best Bet EV mengambil marginal distribusi. Confidence adalah besaran ketiga. Selisih tersebut perlu ditentukan kontraknya sebelum menyamakan “edge positif”, “VALUE”, dan “layak Best Bet”.

**B. Seleksi line mendahului seleksi executable EV.** Implied sintetis masih dapat memengaruhi line analitis yang dipilih. Setelah itu exact-quote gate dapat menggugurkan kandidat, tanpa mencoba ulang semua line executable. Ini konsekuensi struktur source; dampak peluang yang terlewat belum diukur dalam sesi ini.

**C. Freshness per line belum otomatis tervalidasi hanya karena timestamp tersedia.** Summary mempertahankan generasi terakhir setiap line, top-level timestamp memakai maksimum seluruh odds, sementara economics menerima flag stale dari audit. `economics_status()` memeriksa keberadaan timestamp dan flag stale, bukan menghitung umur masing-masing line sendiri. Potensi stale-line perlu audit terpisah terhadap data nyata.

**D. Jalur value masih bergantung teks reasoning.** Exact quote sudah dijaga, tetapi probability lineage tidak seluruhnya terstruktur di row Prediction. Ini penting ketika format reasoning atau source probability diubah.

**E. Dokumentasi lama tidak bisa dijadikan spesifikasi tunggal.** Sumber odds aktif 1xBet, lean O/U generik kini shadow, final Best Bet melewati DeepSeek, dan bug exact-line CLV/MinOdds lama sudah memiliki regresi pelindung. Klaim empiris di komentar source tidak dianggap validasi ulang oleh laporan ini.

## 11. Verifikasi sesi ini

110 tes lulus dari 11 file:

```text
test_over_under_math_audit.py
test_over_under_regressions.py
test_ou_forward_evaluation.py
test_bet_candidate.py
test_betting_economics.py
test_best_bet_economics_service.py
test_bb_policy_excluded_markets.py
test_deepseek_best_bet_selector.py
test_prediction_readiness_gate.py
test_capture_ou_closing_odds.py
test_migrate_ou_forward_evidence_integrity.py
```

Pengujian memakai `PYTHONDONTWRITEBYTECODE=1`, `python -B`, dan pytest `-p no:cacheprovider`. Ada 80 warning deprecation `datetime.utcnow()`, tidak ada kegagalan. Suite ini memverifikasi invariant implementasi yang dicakup, bukan akurasi prediksi atau profitabilitas. Tidak dilakukan pengujian browser maupun panggilan provider live.
