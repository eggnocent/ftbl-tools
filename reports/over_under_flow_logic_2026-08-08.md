# Audit Deep-Dive: Flow Logic Market Over/Under

Tanggal audit: 2026-08-08  
Ruang lingkup: jalur produksi O/U full-time dari odds 1xBet sampai settlement, value-bet, CLV, dan laporan forward.  
Metode: pembacaan source end-to-end, inspeksi read-only database lokal, dan penelusuran test regresi. Tidak ada source produksi yang diubah oleh audit ini.

## Kesimpulan eksekutif

Market O/U tidak ditentukan oleh satu aturan lambda saja. Ia adalah pipeline berlapis: distribusi skor ensemble menentukan probabilitas per line, lalu arah diubah oleh GAP, H2H, xGA, dan DCI; selector memilih line; harga pasar menentukan edge dan gate; akhirnya readiness serta Best Bet menentukan apakah pick boleh dipublikasikan sebagai taruhan.

Kontrak **exact selected line** sudah kuat pada value-bet detector, readiness, dan evaluator forward. Namun kontrak itu belum seragam di seluruh pipeline. Terdapat bug terkonfirmasi pada CLV generik, gate odds minimum, serta integritas evidence forward. Karena itu, kualitas *logic selector* dan kualitas *metrik performa* harus dinilai terpisah.

Database lokal belum dapat menilai performa forward O/U: terdapat 83 row evidence, 55 berstatus entry `VALID`, tetapi seluruh 83 masih `closing_status=PENDING` dan `settlement_status=PENDING`; 81 terkait laga berstatus `finished`. Jadi saat audit dilakukan ada **0 observasi eligible-settled** untuk ROI/CLV forward yang valid.

## Peta alur menyeluruh

```text
1xBet G17 totals
  -> MatchOdds per {match, line, Over odds, Under odds}
  -> get_odds_summary(): totals_lines + main totals (utama 2.5)
  -> build lambda + variance + cup/NT context
  -> Ensemble Poisson/NB + Dixon-Coles + intensity-smile
       -> ou_table: P(Over) standard lines
       -> at_table: Asian-total quarter lines
  -> GAP P(Over 2.5) + LLM lean + H2H + xGA + DCI
  -> O/U selector: arah -> line 2.5/3.5 -> model P(pick) -> exact quote/edge/confidence
  -> Best-Bet score, MinOdds, readiness
  -> Prediction row + value-bet detector
  -> [generic CLV snapshot]                 [isolated exact-line forward evidence]
  -> generic CLV / UI                       -> exact close -> Asian settlement -> ROI/CLV report
```

## 1. Ingest dan normalisasi odds

1. Parser 1xBet mengambil grup `G17`: event `T9` sebagai Over dan `T10` sebagai Under. Ia menyimpan satu `MatchOdds` untuk setiap `P=line`, dengan `home_odds=Over` dan `away_odds=Under`.
   Source: `backend/scraper/oneXbet_odds.py:141-147`.

2. `fetch_and_save_odds()` menyimpan row-row itu dengan timestamp fetch.
   Source: `backend/services/odds_service.py:195-210`.

3. `get_odds_summary()` mengelompokkan row per `(market, O/U line, AH line)`. Untuk tiap line ia mempertahankan row dari generasi lima menit terakhir **untuk line tersebut**, membangun rata-rata odds, lalu de-vig pasangan Over/Under dengan Shin.
   Source: `backend/services/odds_service.py:236-320`.

4. Hasil normalisasi memiliki dua bentuk:

   | Field | Arti | Catatan |
   |---|---|---|
   | `totals_lines` | ladder seluruh line dengan raw odds dan implied de-vig | sumber yang benar untuk selected line |
   | `totals` | satu line utama: 2.5 bila ada, atau line pertama | kompatibilitas lama, tidak cukup untuk 3.5 |
   | `fetched_at` | timestamp maksimum dari **seluruh** odds match | bukan freshness per line |

5. Konsekuensi desain: ladder dapat memadukan line yang baru di-fetch dan line pinggir yang masih lama. Itu berguna agar ladder tidak hilang, tetapi timestamp global tidak dapat membuktikan kesegaran line individual.

## 2. Pembentukan probabilitas O/U

1. `llm_service` membangun lambda kandang/tandang beserta variance dan konteks cup/national team, lalu memanggil `_compute_ensemble_markets()`.
   Source: `backend/services/llm_service.py:1871-1919`.

2. Ensemble membangun matriks skor Poisson dan, bila variance memadai serta sample minimal terpenuhi, Negative Binomial. Matriks kemudian dikoreksi Dixon-Coles dan dinormalisasi.
   Source: `backend/core/math/ensemble.py:32-135`.

3. Dari matriks itu, `ou_table[line]` adalah `P(total goals > line)`. Tabel tersedia untuk 0.5 sampai 5.5, termasuk whole lines; `at_table` menghitung rata-rata dua half-line bagi quarter Asian total.
   Source: `backend/core/math/ensemble.py:158-185`.

4. Intensity-smile meningkatkan probabilitas Over pada 2.5--5.5; efeknya dilemahkan bila NB aktif. Ini sudah termasuk dalam `ou_table` yang dipakai selector.
   Source: `backend/core/math/ensemble.py:163-193`.

5. GAP menghitung sinyal terpisah `P(Over 2.5)` dari shots/corners, dengan optional anchor implied Over 2.5 dari pasar.
   Source: `backend/services/llm_service.py:1934-1985`.

## 3. Seleksi arah dan line produksi

`_python_select_markets()` adalah inti keputusan O/U. LLM tidak menentukan arah final; lean LLM hanya memodulasi confidence.
Source: `backend/services/market_service.py:525-590`, `1664-2403`.

### 3.1 Urutan pengubah arah

| Urutan | Aturan | Dampak |
|---:|---|---|
| 1 | Lambda total | Over bila `lambda_home + lambda_away` mencapai 2.65; cup dan Premier League memakai 2.80. |
| 2 | GAP blend | Menggabungkan P(O2.5) ensemble dan GAP. Bobot bergantung pada real shots/xGA/proxy; Premier League = 0; divergent >=20pp membatasi bobot GAP maksimal 0.40. |
| 3 | H2H | >=5 H2H sangat high-scoring dapat memaksa Over jika lambda/GAP tidak terlalu melawan; H2H low-scoring dapat memaksa Under. Override dimatikan untuk UEFA. |
| 4 | xGA total | Bila xGA total berbeda >0.5 gol dan arahnya bertentangan, lambda dan xGA dibaurkan 70/30. |
| 5 | DCI | DCI defensif tinggi dapat membalik Over menjadi Under; tidak pada cup/UEFA. |

Source rinci: `backend/services/market_service.py:1664-1869`.

### 3.2 Kandidat line dan probabilitas pick

- Mesin probabilitas menghitung banyak line, tetapi selector produksi hanya mempertimbangkan standard `1.5`, `2.5`, `3.5`, lalu menetapkan lantai 2.5. Maka output operasional saat ini hanya 2.5 atau 3.5.
- Quarter dan whole-line sengaja tidak dipilih, karena `ou_table` binary tidak merepresentasikan push/half settlement dengan benar untuk pembandingan harga line tersebut.
- Pass 1 memilih kandidat arah terpilih dengan model probability >=60% dan edge terbesar. Pass 2 memakai kandidat model probability >=55% tertinggi bila pass pertama kosong.
- Over 3.5 dibatasi lagi bila GAP blend O2.5 <60%; Over 2.5 Premier League dialihkan secara paksa menjadi Under 3.5.

Source: `backend/services/market_service.py:1871-2034`.

### 3.3 Kontrak quote dan edge

`resolve_totals_quote()` adalah resolver yang benar untuk kontrak taruhan:

| Kondisi | `source` | Executable | Dampak yang semestinya |
|---|---|---:|---|
| Ada ladder pada line yang sama | `exact_ladder` | Ya | boleh menghitung edge/value/CLV exact |
| Main totals berline sama | `exact_main` | Ya | boleh menghitung edge/value |
| Hanya dua line tetangga | `interpolated` | Tidak | analitis saja |
| Tidak ada quote relevan | `missing` | Tidak | tidak ada harga pasar |

Source: `backend/core/totals_quote.py:7-58`.

Selector memakai quote exact untuk edge. Bila hasilnya interpolasi atau konstanta liga, `edge_ou` dinolkan (unknown), walaupun angka implied tetap dapat muncul pada reasoning. Exact edge di bawah floor 1.5pp menurunkan confidence ke 0.52 dan mengecualikan market dari Best Bet.
Source: `backend/services/market_service.py:2036-2206`.

### 3.4 Confidence, consistency, dan gate

Setelah line dipilih, confidence dipengaruhi oleh:

- agreement/disagreement lean LLM (arah tetap Python);
- cap Over 0.73;
- boost Under pada bookmaker high-line;
- penalti konflik `BTTS No + Over`;
- modulasi DCI dan disagreement Poisson--GAP;
- edge floor;
- blowout suppression untuk Under pada ketimpangan lambda ekstrem;
- cap data-poor, early season, dan national-team.

Konflik `BTTS Yes + Under 2.5` menggunakan P(1-1); jika probabilitas 1-1 rendah, salah satu market dibalik dan edge/model probability dihitung ulang.
Source: `backend/services/market_service.py:2081-2415`, `3387-3471`.

Best Bet tidak otomatis berarti market terbaik secara edge: ia memakai `confidence × historical prior`, dengan hard exclusion untuk edge-floored, blowout Under, Over 3.5, dan O/U tanpa xGA yang confidence-nya <0.65. Fallback edge O/U mensyaratkan edge >=8% dan model probability >=60%.
Source: `backend/services/market_service.py:3636-3794`, `4160-4250`.

`PredictionReadinessService` kemudian memblokir Best Bet O/U bila selected line tidak memiliki quote executable exact.
Source: `backend/services/prediction_readiness_service.py:137-178`.

## 4. Persist, value-bet, CLV, dan settlement

### 4.1 Persist produksi

`PredictionService` menghapus prediksi lama, menyimpan hasil baru, lalu menjalankan capture evidence O/U. `Prediction` menyimpan selection, confidence, gate, reasoning, dan derived value-bet fields, tetapi tidak menyimpan `model_pct`, `edge`, atau `implied_source` sebagai kolom terstruktur.
Source: `backend/services/prediction_service.py:1496-1559`, `3838-3868`.

### 4.2 Value-bet

`detect_value_bets()` mem-parsing selected line dari `Prediction.prediction_value`, memakai `resolve_totals_quote()`, dan hanya menghitung value-bet bila quote exact executable. Tanpa quote exact, ia menghapus implied probability dan menulis edge 0 agar nilai lama tidak tertinggal.
Source: `backend/services/odds_service.py:518-730`.

### 4.3 Generic CLV lama

Snapshot `Prediction.odds_at_prediction` dan `odds_at_close` hanya mempertahankan object `totals` utama; `totals_lines` dibuang. `_get_relevant_implied()` untuk O/U kemudian membaca `totals` tanpa memeriksa selected line.
Source: `backend/services/prediction_service.py:1515-1542`; `backend/services/odds_service.py:1194-1330`, `1334-1365`.

### 4.4 Evidence forward exact-line

Tabel `OuForwardEvaluation` memisahkan evidence dari `Prediction` agar regenerasi tidak menghapus quote yang sudah dicatat. Ia menyimpan direction, line, probability, odds/implied entry dan close, status, score aktual, serta P&L Asian-total.
Source: `backend/models/database.py:787-835`.

- Entry hanya menerima quote ladder exact.
- Closing hanya menerima quote ladder exact dan valid bila timestamp berada T-15 sampai T+5 menit dari kickoff.
- Settlement memahami full win/loss, half win/loss, dan push Asian totals.
- Laporan forward hanya menerima entry `VALID`, close `VALID`, settled, P&L tersedia, dan secara default bukan gated; activation menuntut >=300 sample, >=50 per standard stratum, CLV CI positif, ROI CI non-negatif, serta konsentrasi liga <=40%.

Source: `backend/services/ou_forward_evaluation_service.py:36-177`; `backend/tools/evaluate_ou_exact_line_performance.py:114-165`.

## 5. Temuan audit dan dampak

### P0 — evidence entry pasca-kickoff dapat ditandai `VALID`

**Status: bug terkonfirmasi, memengaruhi integritas evaluasi.**

`capture_entry_snapshot()` hanya memeriksa `entry_snapshot_at >= kickoff`. Ia tidak memeriksa waktu capture saat ini. Jadi prediksi yang dibuat setelah kickoff tetapi membawa summary odds lama sebelum kickoff akan diberi status `VALID`.
Source: `backend/services/ou_forward_evaluation_service.py:66-116`.

Bukti lokal: match `23567` kickoff `2026-08-04 00:00`, tetapi row id 31, 38--41 dibuat pada `2026-08-04 15:16`--`15:45`. Seluruhnya memakai snapshot `2026-08-03 15:46` dan berstatus `VALID`. Ini bukan pre-kickoff observation baru; ini reuse data lama setelah pertandingan selesai.

**Dampak:** ROI/CLV forward dapat memasukkan peluang yang tidak pernah tersedia saat keputusan dibuat.

### P0 — evidence forward terduplikasi setiap regenerasi

**Status: bug terkonfirmasi, data lokal terdampak.**

Setiap persist memanggil `capture_entry_snapshot()`, tetapi schema tidak memiliki unique key maupun logic idempotensi. Laporan menghitung semua row valid sebagai sample terpisah.
Source: `backend/services/prediction_service.py:1544-1559`; `backend/services/ou_forward_evaluation_service.py:66-116`; `backend/models/database.py:829-835`; `backend/tools/evaluate_ou_exact_line_performance.py:114-139`.

Bukti lokal: 83 row O/U menghasilkan sedikitnya 21 grup duplikat `(match_id, direction, line)`. Contohnya match 23297 memiliki lima `Over 2.5`, match 23567 memiliki enam `Over 2.5`. Duplikasi dapat menaikkan bobot satu match secara palsu dan mempercepat ambang aktivasi report.

### P1 — generic CLV salah untuk selected line selain main total

**Status: bug terkonfirmasi.**

`Under 3.5` bisa mendapat CLV dari implied 2.5 karena generic snapshot hanya menyimpan main `totals` dan reader tidak memverifikasi line. Evaluator forward exact-line tidak terkena bug ini, tetapi endpoint/report CLV generik tetap berpotensi menampilkan angka salah.
Source: `backend/services/prediction_service.py:1519-1531`; `backend/services/odds_service.py:1334-1365`.

**Dampak:** book-CLV generik tidak boleh dipakai sebagai evidence performa O/U 3.5.

### P1 — MinOdds memakai harga sintetis atau line lain

**Status: pelanggaran kontrak exact-line terkonfirmasi di jalur gate.**

Selector dan value-bet memperlakukan interpolasi sebagai non-executable. Namun `_pick_raw_odds()` untuk O/U melakukan interpolasi raw odds dari ladder; jika itu gagal, ia fallback ke `totals` main tanpa memastikan line sama. Nilai itu kemudian dapat meng-gate O/U sebagai harga `<1.30`.
Source: `backend/services/market_service.py:4215-4288`.

**Dampak:** line 3.5 yang tidak punya quote exact dapat diberi alasan gate memakai harga sintetis atau harga 2.5. Readiness biasanya menahan Best Bet, tetapi state market, confidence, dan reasoning tetap dapat menjadi tidak konsisten dengan kontrak execution.

### P1 — freshness close bukan per selected line

**Status: bug desain terkonfirmasi.**

`get_odds_summary()` sengaja mempertahankan quote terbaru per line, tetapi mengisi `fetched_at` dengan maximum timestamp seluruh match. `capture_closing_snapshots()` memakai timestamp global itu untuk memvalidasi close selected line. Bila 2.5 baru tetapi 3.5 lama, 3.5 dapat lolos window close dengan timestamp 2.5.
Source: `backend/services/odds_service.py:236-269`; `backend/services/ou_forward_evaluation_service.py:123-157`.

**Dampak:** closing CLV exact line secara harga benar, tetapi secara waktu belum tentu valid.

### P2 — `MISSING_EXACT_QUOTE` terminal terlalu dini

**Status: bug flow terkonfirmasi.**

Saat runner capture pertama tidak menemukan selected line, status row diubah menjadi `MISSING_EXACT_QUOTE`. Runner berikutnya hanya mengambil `closing_status=PENDING`, sehingga tidak akan mencoba ulang meskipun line muncul kembali dalam window T-15 sampai T+5.
Source: `backend/services/ou_forward_evaluation_service.py:130-157`; `backend/tools/capture_ou_closing_odds.py:18-27`.

**Dampak:** coverage close berkurang secara permanen, khususnya untuk line pinggir yang hilang/muncul menjelang kickoff.

### P2 — observability tidak cukup untuk evaluasi regime

**Status: gap desain.**

Evidence forward tidak menyimpan selector version/arm, decision provenance, atau flag “was Best Bet”. Report hanya menyaring `is_gated`; market yang hard-excluded dari Best Bet tetapi tidak ditandai gated masih dapat masuk evaluasi. Saat logic berubah, cohort berbeda dapat tercampur.
Source: `backend/models/database.py:795-835`; `backend/services/market_service.py:3775-3794`; `backend/tools/evaluate_ou_exact_line_performance.py:124-146`.

### P3 — toleransi line longgar

**Status: risiko rendah tetapi nyata.**

Resolver exact menerima perbedaan `<0.01`, sehingga nilai feed abnormal seperti 2.509 dapat dianggap sama dengan 2.50. Feed normal semestinya hanya memakai half/quarter ticks; tetap lebih aman memakai canonical tick/decimal exact daripada float tolerance longgar.
Source: `backend/core/totals_quote.py:61-64`; `backend/services/ou_forward_evaluation_service.py:36-53`.

## 6. Status evidence lokal saat audit

| Metrik | Nilai |
|---|---:|
| Semua `ou_forward_evaluations` | 83 |
| Entry `VALID` | 55 |
| Entry `MISSING_EXACT_QUOTE` | 17 |
| Entry `EXCLUDED_NOT_PRE_KICKOFF` | 11 |
| Closing `PENDING` | 83 |
| Settlement `PENDING` | 83 |
| Row pada match `finished` | 81 |
| Entry valid pada match finished yang close masih pending | 55 |
| Grup duplikat `(match, direction, line)` | 21 |

Interpretasi: data saat ini belum boleh dipakai menyimpulkan ROI, CLV, atau kalibrasi O/U. Sebelum perbaikan, report forward berisiko sekaligus kekurangan close dan mengandung entry duplikat/pasca-kickoff.

## 7. Coverage yang sudah ada dan yang belum

Test yang ada melindungi resolver exact vs interpolated, value-bet agar tidak cross-line, readiness yang menolak Best Bet O/U tanpa quote exact, push whole-line, exact entry/close forward, dan settlement quarter total.
Source: `tests/test_over_under_regressions.py:49-220`; `tests/test_ou_forward_evaluation.py:37-86`.

Belum terlihat regression test untuk:

1. capture dilakukan setelah kickoff dengan `fetched_at` lama sebelum kickoff;
2. idempotensi entry evidence dan dedup report;
3. generic CLV `3.5` yang tidak boleh membaca `2.5`;
4. freshness timestamp per selected line;
5. retry close setelah `MISSING_EXACT_QUOTE` sebelum deadline;
6. MinOdds yang wajib memakai raw odds exact atau skip, tidak interpolasi/fallback;
7. pemisahan report menurut selector/model regime dan Best-Bet eligibility.

## 8. Arah perbaikan yang disarankan sebelum menilai performance

Urutan aman yang disarankan:

1. **Containment metrik:** nonaktifkan generic O/U CLV untuk non-exact snapshot (atau simpan ladder exact pada snapshot), dan jadikan report forward satu-satunya CLV O/U yang sah sementara.
2. **Integritas entry:** tolak capture bila `captured_at >= kickoff`; tambahkan idempotency key yang eksplisit untuk satu observasi per match/selection/selector-arm, tanpa menghapus evidence historis yang sudah ada.
3. **Integritas close:** bawa timestamp per ladder line, retry missing quote sampai deadline window, dan tandai final missing hanya setelah window berakhir.
4. **Satu resolver execution:** MinOdds, AI presentation, value-bet, readiness, dan forward capture harus memakai resolver yang sama dan hanya menggunakan raw exact quote untuk keputusan executable.
5. **Cohort evidence:** simpan selector version/arm, quote source, readiness/Best-Bet eligibility, serta reason penting agar report tidak mencampur regime.
6. **Baru evaluasi performance:** bersihkan/labeli evidence lama, jalankan capture close secara terjadwal, dan kumpulkan sample forward valid sampai activation gate terpenuhi.

## Putusan audit

Logic pemilihan O/U memiliki banyak safeguard yang substantif dan sebagian besar sudah mencegah value-bet lintas line. Namun market ini **belum layak disebut terukur secara reliable** karena bukti forward dan CLV belum memenuhi kontrak waktu/line yang sama dengan selector. Perbaikan pertama harus fokus pada evidence integrity, bukan men-tune threshold lambda atau confidence.
