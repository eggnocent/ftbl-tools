# Peta: Flow Best Bet × Analisis AI — as-is, riset best practice, dan opsi target

Status: **PEMETAAN — belum ada yang dieksekusi.** (2026-07-31)
Sumber internal: pembacaan langsung `market_service.py`, `ai_analysis_service.py`,
`llm_service.py`, `core/config.py` + pengukuran empiris sesi 2026-07-27→31.
Sumber eksternal: riset Thorough (10 query, ~16 sumber ber-konten; daftar di akhir).

---

## BAGIAN 1 — Peta as-is: di mana AI berada (dan tidak berada)

### 1.1 Flow 9 tahap

```
[1] Perakitan data      TeamStats multi-provider (+arbitrasi shadow), form, H2H,
                        standings, odds (1xBet; coverage upcoming 5,3%), lineup,
                        player-module (match-log FotMob)                     — NO AI
[2] Rantai λ            raw→rest/DVI/IBQ/CAI→DC-ratings blend→NT paths      — NO AI
[3] Ensemble            NB+Poisson+Dixon-Coles → tabel 6 market             — NO AI
[4] ★ AI #1: Turn 1     gpt-4o-mini, independent read (SENGAJA tanpa angka
                        model), output arah 1X2/AH/OU + conviction 3-level
                        (json_schema strict; logprobs degenerate → guard)
[5] Seleksi market      pilih garis, hitung implied/edge (anchor-tagged),
                        ±30 gate; Turn 1 masuk sebagai AGREE/DISAGREE/flip   — NO AI
[6] BEST BET            score = confidence × prior atas {OU, AH, BTTS, DC};
                        hard-exclusion (1x2, EU, daftar AH, gate NT-1..3,
                        guard liga); prior = tabel hit-rate historis
                        hardcoded; rescue paths; readiness gate bisa null    — NOL AI
[7] Platt remap         display-only, SETELAH BB dipilih                    — NO AI
[8] ★ AI #2: Panel      input = 6 baris Prediction + odds summary + blok
                        konsensus + tabel reliabilitas NT; LLM menulis
                        narasi + memilih saran DARI daftar eligible;
                        server meng-enforce; fallback deterministik 3 tahap
[9] Persistensi & eval  AccuracyLog, AiPanelSuggestionSnapshot (append-only),
                        CLV (infra sehat, data starving), forward-eval shadow
```

### 1.2 Tabel otoritas keputusan

| Keputusan | Siapa yang memutus | Peran AI |
|---|---|---|
| λ / probabilitas | Statistik murni | nol |
| Arah 1x2 | **LLM primary** saat `_llm_valid` (Framework B) | penuh (dgn safety net Poisson) |
| Garis AH/OU/EU | Python (target-62 / edge-max) | tak langsung (flip AH di bucket edge 5-8%, OU redirect) |
| Confidence | Tier table + boost/cap + Platt | ±0.03 (AGREE/DISAGREE) |
| **Best bet** | **conf × prior argmax + gate** | **nol** |
| Saran panel | LLM memilih → server memvalidasi → fallback deterministik | terukur: **11/14 saran ter-evaluasi = fallback**, LLM hanya 3 |
| Narasi panel | LLM | penuh — guardrail **prompt-only** (7 aturan) |

### 1.3 Temuan kunci internal

1. **BB sekarang 100% mekanis**, dan karena resolusi confidence terukur ≈ nol
   (AH 0.0005, BTTS 0.0000; hanya 1x2 0.0199), skor `conf × prior` praktis
   didominasi **tabel prior** → BB berperilaku seperti urutan preferensi statis
   (Under 3.5 = 705/3059 BB bersih). Prior adalah hafalan hit-rate historis,
   bukan penilaian per-match.
2. **Satu-satunya titik AI ber-dampak terbukti adalah Turn 1**: LLM solo 55,4%
   vs Poisson solo 47,2% (gpt-4o-mini, n=231); DISAGREE: LLM 50,9% vs 17,5%;
   studi qwen: info unik LLM 0,141 bit vs Poisson 0,016. TAPI Turn 1 hanya
   melihat **angka yang sama** dengan model statistik — info uniknya datang dari
   reasoning, bukan data baru.
3. **Panel dalam praktik ~78% deterministik** (11/14 fallback). LLM-nya lebih
   sering jadi penulis narasi daripada pemilih. Guardrail asimetris: saran
   di-enforce kode, narasi hanya prompt.
4. **Evaluasi baru mulai ada**: panel n=14 (8/14, indikatif), CLV starving
   (odds coverage upcoming 5,3%, close-batch manual), belum ada bukti edge vs
   pasar (PIT liga +3pp tak signifikan; NT: hanya AH).
5. `_AI_MIN_ODDS=1.40` menolak pick tanpa melihat edge — instrumen tumpul.
6. Duplikasi lookup harga (`_pick_odds` panel vs `_pick_raw_odds` market) —
   hazard drift yang sudah pernah menggigit (bug B2).

---

## BAGIAN 2 — Riset eksternal: best practice (Thorough)

### Ringkasan eksekutif

Bukti 2024-2026 konvergen pada satu bentuk: **LLM zero-shot adalah sumber
probabilitas yang buruk tapi sumber penalaran/konteks yang baik; sistem yang
menang adalah scaffold** — retrieval berita + prompt terstruktur (rephrase →
argumen dua sisi → bobot → rekalibrasi ke base rate) + ensemble beberapa
sampel + agregasi trimmed-mean — dan kemenangannya **selektif**: justru di zona
ketidakpastian, bukan di kasus jelas. Pasar taruhan tetap sangat sulit
dikalahkan (bookmaker mengungguli semua model ML di EURO 2024), sehingga metrik
kebenaran yang tepat adalah **CLV**, bukan hit-rate. Untuk penggabungan, bukti
mendukung **ensemble eksplisit di ruang probabilitas** (averaging) di atas
"LLM diminta menimbang angka model" — dan mendukung **LLM-sebagai-fitur/kritikus**
di atas LLM-sebagai-penentu-akhir.

### Temuan bernomor

**R1. Kalibrasi LLM mentah buruk; scaffold memperbaikinya.** Base model
zero-shot mengelompok dekat 0.5 dan overconfident; sistem Halawi et al. (2024)
mencapai Brier 0.179 vs crowd 0.149 dan *terkalibrasi alami* setelah
fine-tune + ensemble. [arxiv 2402.18563]

**R2. Kemenangan LLM bersifat SELEKTIF.** Sistem Halawi mengungguli crowd saat:
(a) crowd tak pasti (0.3–0.7), (b) retrieval awal, (c) artikel relevan ≥5.
Implikasi: pakai LLM di zona ambigu, jangan di semua match. [arxiv 2402.18563]

**R3. Retrieval adalah komponen paling berdampak.** Ablasi tanpa retrieval:
Brier 0.179 → 0.206 (≈ kembali ke baseline). LLM tanpa informasi baru ≈ tidak
berguna sebagai forecaster. [arxiv 2402.18563]

**R4. Ensemble + agregasi sederhana.** 12-LLM ensemble (median) setara crowd
manusia (Brier 0.20 vs 0.19); Halawi pakai 6 sampel + trimmed mean. Bias yang
terdokumentasi: acquiescence (rata-rata >50%), overconfidence, hedging akibat
safety-training. [Science Advances / arxiv 2402.19379]

**R5. Averaging > "LLM menimbang".** LLM yang diberi median manusia membaik
17-28%, TAPI **rata-rata sederhana manusia+mesin tetap lebih akurat** daripada
integrasi via reasoning LLM. → Gabungkan di ruang probabilitas, jangan suruh
LLM mengintegrasikan. [arxiv 2402.19379]

**R6. LLM ≈ ML klasik untuk prediksi bola; bookmaker > keduanya.** Studi
komparatif: LLM setara RF/XGBoost tanpa training. EURO 2024: bookmaker 101/195
vs model gabungan 96/195. [OSF e5wpy; arxiv 2410.09068]

**R7. CLV = gold standard; hit-rate menipu.** Konsensus komunitas profesional:
CLV positif konsisten = bukti edge; win-rate bisa 58% sebulan dan tetap −EV.
[Pinnacle/Pikkit/VSiN cluster]

**R8. LLM-as-judge bisa dipakai tapi ber-bias.** Position/verbosity/
self-enhancement bias; pairwise > direct scoring; CoT + rubric spesifik
menaikkan alignment; abstention/selective-evaluation (Trust-or-Escalate) untuk
menahan judgment saat confidence rendah; recall LLM judge utk error halus cuma
30-60% → jangan jadi guardrail recall-critical tanpa fine-tune. [eugeneyan;
arxiv 2407.18370]

**R9. Arah LLM-sebagai-FITUR didukung bukti.** Sentimen dari teks (DeepSeek-R1,
GPT-4o-mini, dkk.) → fitur untuk LR/SVC/RF/XGBoost pada prediksi taruhan bola
(IEEE 2026). Konsisten dengan R3: nilai LLM = membawa informasi tekstual yang
tak tertangkap fitur numerik. [ieeexplore 11415979]

**R10. Kisah peringatan.** "Not feeling the buzz" (koreksi, IJF 2025): profit
strategi sentimen Wikipedia ternyata bergantung pada SATU bet outlier ber-odds
salah; setelah dikoreksi, mayoritas profit lenyap. Sensitivitas single-bet +
kualitas data = ancaman utama klaim profit. [arxiv 2306.01740]

**R11. Produksi ≠ benchmark.** Ekspektasi realistis: laporan 90% → 70-80% di
produksi; failure mode dominan = overconfidence + halusinasi + drift; mitigasi
= grounding (RAG), evaluator eksternal, jangan percaya self-report model.
[failure-mode cluster]

### Pandangan kontrarian & risiko

- CLV sendiri tidak sempurna (closing line dibentuk juga oleh public money /
  book shading) — tapi tetap jauh lebih baik daripada hit-rate.
- Semua studi "LLM setara crowd/ML" memakai agregasi & scaffold; TIDAK ada
  bukti LLM tunggal satu-sampel mengalahkan apa pun.
- Biaya: ensemble & retrieval menaikkan biaya per prediksi beberapa kali lipat.
- Sampel kecil membunuh inferensi: klaim edge butuh ratusan bet + CLV, bukan
  puluhan (lihat R10).

---

## BAGIAN 3 — Gap analysis

| # | Best practice (riset) | Status kita | Gap |
|---|---|---|---|
| 1 | Retrieval berita/konteks sebelum LLM menilai (R3) | **Tidak ada sama sekali** — Turn 1 & panel hanya melihat angka internal | **Terbesar.** Info unik LLM saat ini murni dari reasoning |
| 2 | Sinyal LLM independen, digabung eksplisit di luar LLM (R5) | ✅ SUDAH BENAR — Turn 1 sengaja tak diberi angka model; Python yang menggabung | — (pertahankan; jangan "kasih angka model ke LLM") |
| 3 | LLM dipakai selektif di zona tak pasti (R2) | LLM dipanggil untuk SEMUA match; BB (keputusan final) justru 0% LLM | Terbalik dua-duanya |
| 4 | Ensemble sampel + trimmed mean/median (R4) | 1 model × 1 sampel | Sinyal Turn 1 lebih berisik dari yang seharusnya |
| 5 | Elisitasi probabilitas terstruktur + rekalibrasi base-rate (R1) | Conviction 3-level self-reported; logprobs degenerate | Skala kasar; belum pernah diuji sebagai elisitasi |
| 6 | Kritikus/adjudicator ber-rubric, pairwise, dengan abstain (R8) | Panel = pemilih ter-guardrail; TIDAK ada kritikus atas BB pipeline | BB tak pernah di-cross-examine |
| 7 | CLV sebagai metrik utama (R7) | Infra ada & sudah difix, tapi starving (odds 5,3%, close-batch manual) | Prasyarat semua klaim edge |
| 8 | Enforcement kode atas output LLM (R8, R11) | ✅ saran panel server-enforced; ❌ narasi prompt-only | Separuh jalan |
| 9 | Staking layer (fractional Kelly, edge threshold) (Kelly cluster) | Tidak ada — output "best bet" tanpa ukuran taruhan | Produk berhenti sebelum keputusan uang |
| 10 | Evaluasi append-only setiap opini AI | ✅ baru dibangun (panel snapshot + eval tool) | Tinggal menumpuk n |

---

## BAGIAN 4 — Peta target: opsi memaksimalkan AI (BELUM DIEKSEKUSI)

### Opsi A — Retrieval & context brief (fondasi; lever terbesar per R3)
Ingest berita/team-news per match (cedera, suspensi, rotasi, motivasi,
cuaca/jadwal padat) → LLM merangkum jadi **context brief terstruktur**
(JSON: availability, motivasi, intensitas ekspektasi) → masuk sebagai
(a) konteks Turn 1, (b) kandidat fitur (pola R9). Shadow-first, snapshot
append-only. Risiko: sumber berita & biaya scraping; PIT wajib dijaga.

### Opsi B — LLM Adjudicator BB, scope SELEKTIF (per R2+R8)
Setelah `_bb_scores` menghasilkan kandidat + runner-up: HANYA saat zona ambigu
(gap skor kecil, conf 0.55-0.65, atau sinyal konflik), panggil LLM **pairwise**:
kandidat vs runner-up vs NO-BET, dengan rubric eksplisit + wajib abstain bila
bukti tipis. Server enforce (pola panel), setiap putusan di-snapshot (infra
sudah ada). Otoritas awal: **shadow** → promote setelah forward-eval.

### Opsi C — Ensemble kecil Turn 1 (per R4)
3 sampel (prompt-varian / temperatur) → majority arah + median conviction →
sinyal FwB lebih stabil. Biaya ~3× panggilan Turn 1. Mudah, terukur lewat
harness FwB yang sudah ada.

### Opsi D — Elisitasi probabilitas ala Halawi (per R1; eksperimen)
Ganti conviction 3-level dengan prompt terstruktur (rephrase → argumen dua
sisi → bobot → rekalibrasi base-rate) yang menghasilkan probabilitas; masuk
sebagai **fitur blend**, bukan pengganti model. Uji offline dulu di korpus FwB.

### Opsi E — Devil's-advocate veto (per R8, otoritas asimetris)
Critic pass atas BB terpilih: cari alasan MEMBATALKAN (bukan mengganti).
Kewenangan veto-only → aman terhadap overconfidence LLM; setiap veto
di-snapshot dan diukur (berapa veto yang benar).

### Prasyarat lintas-opsi
1. **Odds coverage** — tanpa harga, edge/CLV/eligibility panel mati (5,3% →
   target rutin `bulk_scrape_odds` + close-batch di jam kickoff).
2. **Shadow → measure → promote** untuk setiap opsi (konvensi repo).
3. Korpus eval panel & FwB terus menumpuk (ambang 30 / 50).

### Urutan yang kurekomendasikan
**A → B → C → E**, D sebagai eksperimen paralel offline.
A dulu karena R3 (retrieval = komponen paling berdampak) dan karena semua opsi
lain ikut membaik bila LLM akhirnya punya informasi yang model statistik tidak
punya.

### Anti-pattern yang eksplisit dihindari (dari riset)
- LLM zero-shot sebagai sumber probabilitas (R1).
- Menyerahkan angka model ke LLM untuk "ditimbang" (R5 — averaging menang).
- Menilai keberhasilan dari hit-rate (R7) atau dari n kecil (R10).
- Guardrail berbasis prompt untuk keputusan ber-uang (R8/R11).
- LLM full-authority atas best bet — bukti menunjukkan otoritas selektif
  (adjudicator/veto) adalah bentuk yang benar.

---

## Sumber

- Halawi et al., *Approaching Human-Level Forecasting with Language Models* — arxiv.org/abs/2402.18563 (arsitektur retrieval+reasoning+ensemble; kemenangan selektif; ablasi retrieval)
- Schoenegger et al., *Wisdom of the Silicon Crowd* — arxiv.org/abs/2402.19379 / Science Advances (ensemble 12 LLM; averaging > integrasi; bias)
- *Predicting Football Match Outcomes Using LLMs vs Traditional ML* — osf.io/preprints/socarxiv/e5wpy_v1 (LLM ≈ RF/XGBoost)
- *Modeling and Prediction of UEFA EURO 2024* — arxiv.org/pdf/2410.09068 (bookmaker 101/195 > model gabungan 96/195)
- Eugene Yan, *Evaluating LLM-Evaluators* — eugeneyan.com/writing/llm-evaluators (bias judge; pairwise; rubric; batas kepercayaan)
- *Trust or Escalate: LLM Judges with Provable Guarantees* — arxiv.org/pdf/2407.18370 (selective evaluation/abstain)
- *Integrating LLM Sentiment Analysis into ML soccer betting* — ieeexplore.ieee.org/abstract/document/11415979 (LLM-sebagai-fitur)
- Clegg & Cartlidge, *Not feeling the buzz* (koreksi) — arxiv.org/abs/2306.01740 (profit lenyap setelah satu outlier dikoreksi)
- Cluster CLV: pinnacle.com, pikkit.com, vsin.com, betting-forum.com (CLV vs hit-rate)
- Cluster Kelly: pinnacle.com fractional-kelly, matthewdowney.github.io (fractional karena error estimasi edge)
- Cluster failure-mode: evidentlyai.com, getmaxim.ai, arxiv 2509.25370, AbstentionBench arxiv 2506.09038

## Rerun Inputs
workflow: firecrawl-deep-research (surface: WebSearch/WebFetch)
topic: best practices AI/LLM-driven best-bet recommendation pipelines
depth: thorough
output: markdown
