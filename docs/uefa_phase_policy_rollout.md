# UEFA Phase Policy — Phase 4 Rollout

Phase 4 menjadikan state kompetisi dari Phase 1–3 sebagai satu-satunya sumber
struktur pertandingan untuk UCL, UEL, dan UECL. Runtime tidak lagi menebak fase
dari bulan pertandingan atau kedekatan tanggal. Adjustment fase aktif langsung
hanya bila state pre-kickoff `FORWARD_PIT` berstatus `READY` dan artifact
terkalibrasi lolos seluruh validation gate. Semua kondisi lain turun secara
deterministik ke `GENERIC_FALLBACK`.

## Kontrak produksi

- `LEAGUE_PHASE` adalah fixture tunggal tanpa aggregate.
- `FINAL_NEUTRAL` adalah fixture tunggal dengan venue blend 100%.
- Venue blend adalah **fakta struktural, bukan koefisien hasil fit**. Runtime
  menurunkannya dari competition state (`neutral_site`, atau format
  `SINGLE_LEG_FINAL`) dan mengabaikan nilai `venue_blend` di profil artifact.
  Netralitas yang tak diketahui tetap tertutup (0.0).
- Qualifying play-offs dan knockout phase play-offs memiliki identity berbeda.
- Tie dua leg memakai `tie_id`, `leg_number`, round, serta aggregate sebelum
  kickoff. Proximity tanggal tidak menjadi evidence.
- Fase leg kedua dibedakan menjadi `HOME_LEADS`, `LEVEL`, atau `HOME_TRAILS`
  berdasarkan orientasi fixture saat ini.
- Resolver menghasilkan satu frozen object `UefaPhasePolicy`. Lambda, baseline
  1X2, BTTS, O/U, venue, confidence cap, prompt, persistence, dan API membaca
  object yang sama; tidak boleh menginferensi ulang fase.
- Prompt hanya menerima fakta struktur. Numeric adjustment diterapkan oleh
  Python tepat satu kali dan tidak diserahkan kepada LLM.
- Domestic cup dan kompetisi continental non-UEFA tetap memakai jalur lama.

`GENERIC_FALLBACK` mempertahankan profil umum per kompetisi dan confidence cap,
tetapi memakai lambda fase netral, venue blend nol, dan delta BTTS/O2.5 nol.
Fallback terjadi bila state ambigu/parsial/reconstructed, capture tidak
pre-kickoff, artifact hilang/rusak, profile tidak cukup sampel, atau kill switch
aktif.

## Artifact dan kalibrasi

Artifact frozen berada di `config/uefa_phase_policy_v1.json`. Dataset research
memakai musim 2024/25 untuk training dan musim 2025/26 sebagai holdout
kronologis tetap. Rekonstruksi historis hanya boleh dipakai oleh fitter; setiap
baris ditandai `RECONSTRUCTED` dan tidak pernah memenuhi admission runtime.

Fitter memakai empirical-Bayes shrinkage dengan prior 30 match. Exact/family
profile memerlukan minimal 30 training match dan 15 holdout match. Publication
memerlukan minimum 500 row per split, coverage profile minimal 90%, coefficient
di dalam bound, seluruh delta holdout di dalam toleransi, dan — yang menentukan
— **bukti interval**: paired percentile bootstrap 95% atas delta rata-rata
`candidate − control` per metrik. Profile sparse tidak dipublikasikan dan
otomatis memakai generic UEFA.

### Apa yang SEBENARNYA diukur holdout offline

Kedua arm-nya **konstanta**: control = baseline level-kompetisi, candidate =
baseline level-fase. Produksi mengalikan factors yang sama ke λ **per-match**
yang sudah membawa xG, DC team ratings, dan venue split. Jadi lolos di sini
TIDAK menetapkan bahwa faktor fase memperbaiki produksi.

Yang lebih tajam: baris riset tidak memuat identitas tim sama sekali (team id
dibaca dari event Sofascore hanya untuk orientasi aggregate, lalu dibuang). Jadi
"efek fase" tak bisa dipisahkan dari "fase ini berisi tim yang berbeda
kekuatannya" — dan komponen itu SUDAH ada di dalam λ produksi, sehingga akan
diterapkan dua kali. Ini kelas kesalahan yang sama dengan double-count
`venue_blend`, satu tingkat di atasnya.

Artifact menyatakannya secara eksplisit di `holdout.control_definition`,
`holdout.team_identity_available`, dan `holdout.limitations` supaya gate ini tak
bisa disalahbaca sebagai perbandingan pipeline.

Instrumen yang menjawab pertanyaan produksi adalah **evidence cycle forward**,
yang membandingkan CONTROL dan PHASE pada λ produksi yang SAMA per match.
Counterfactual berpasangan itu dihitung untuk setiap prediksi eligible dan tidak
digerbangi arm — jadi bukti forward menumpuk selama `SHADOW`, tanpa
memublikasikan apa pun. (Selama artifact belum `READY`, kedua arm identik, jadi
`READY` adalah prasyarat untuk MENGUKUR, bukan untuk menerbitkan.)

**Karena itu publikasi PHASE butuh evidence forward di KEDUA tingkat.**
Sebelumnya `CANARY` 10% cukup dengan `artifact.status == READY` saja, sehingga
proxy konstanta-lawan-konstanta di atas adalah satu-satunya gate kuantitatif
menuju traffic nyata. Sekarang:

| target | syarat |
|---|---|
| `SHADOW` / `KILLED` | tak ada — rollback tak pernah digerbangi bukti |
| `CANARY` | evidence run ber-`eligible_for_canary`: paired ≥ `MIN_PAIRED_SETTLED` DAN metrik primer **tidak lebih buruk** secara signifikan di λ produksi (`ci_lo <= 0`) |
| `FULL` | seluruh gate FULL, termasuk metrik primer **terbukti lebih baik** (`ci_hi <= 0`), 30 canary settled, 14 hari, previous == `CANARY` |

Dua tingkat itu sengaja menanyakan hal berbeda: CANARY mengekspos 10% match
nyata dan hanya perlu bukti bahwa arm PHASE tidak MERUGIKAN; FULL perlu bukti
bahwa ia MENOLONG. `paired_primary_non_regressive` dan
`paired_sample_gate_passed` dilaporkan terpisah — flag bernama "non regressive"
tidak boleh diam-diam juga berarti "sampelnya cukup".

### Gate bukti holdout

Dua gate memegang authority produksi:

| gate | kriteria |
|---|---|
| `no_holdout_metric_significantly_degrades` | batas BAWAH CI ≤ 0 untuk SETIAP metrik |
| `primary_holdout_metrics_improve_significantly` | batas ATAS CI < 0 untuk `poisson_nll` dan `brier_1x2` |

Pasangan metrik primer dan statistiknya sengaja SAMA dengan evidence gate
domestic cup (`domestic_cup_policy_evaluator`) — dua rollout tidak boleh
menjawab "apakah ini menolong?" dengan statistik berbeda. Satu perbedaan
disengaja: di sini batasnya `< 0`, bukan `<= 0`. Di domestic cup kedua arm
adalah prediksi settled terpisah sehingga delta nol-eksak tak terjangkau; di
fitter sebuah profil bisa identik secara numerik dengan control dan
menghasilkan interval degenerate `(0.0, 0.0)`, yang lolos `<= 0`. "Tak ada
bedanya sama sekali" bukan "terbukti lebih baik".

Empat gate toleransi lama di-rename `*_within_tolerance`. Namanya dulu
`*_non_degrading` padahal kriterianya `delta <= toleransi` (0,01–0,05), jadi ia
lolos SAMBIL memburuk. Gate itu dipertahankan sebagai jaring pengaman kasar,
bukan sebagai bukti.

`load_uefa_phase_artifact` menolak authority yang diberikan validasi lama:
artifact tanpa `holdout.ci95_candidate_minus_control` atau tanpa kedua gate di
atas bernilai `true` diturunkan ke `INSUFFICIENT_EVIDENCE` dengan reason code
`UEFA_PHASE_HOLDOUT_CI_MISSING` / `UEFA_PHASE_HOLDOUT_EVIDENCE_GATE_MISSING`.
Bukti yang hilang bukan kelulusan; ia pertanyaan yang belum dijawab.

Artifact yang ter-commit menyimpan `status: READY` sebagai catatan sejarah apa
yang disimpulkan gate LAMA. Ia **tidak** memegang authority: gate bukti di atas
menurunkannya saat load karena artifact itu tak memuat interval. Statusnya
sengaja tidak diedit di file — mengubahnya akan menghapus jejak klaim aslinya,
sementara reason code sudah menjelaskan kenapa klaim itu tidak diterima.

Angka yang jadi dasar penolakan (delta = candidate − control, makin kecil makin
baik): `poisson_nll` +0,001979 · `log_loss_1x2` +0,002436 · `brier_btts`
+0,002609 · `brier_over_2_5` +0,002699 — keempatnya MEMBURUK; `goal_mae`
−0,002248 dan `brier_1x2` −0,000022 membaik. Gate lama lolos karena toleransinya
0,01–0,05, dan "minimal dua metric membaik" dipenuhi oleh pergerakan 2,2e-05
(0,003% relatif) yang tak bisa dibedakan dari derau pada n=961.

Coverage holdout `0.931322`, dan checksum:

```text
387c00f2dede6c532d0a4025bd8b2cd719b9675ddd6cb2bb68eebeb8147636c9
```

### Koreksi `uefa_phase_coefficients_20260828_v2`

Versi `..._20260826_v1` mem-fit `venue_blend` per profil dari `shrunk_means`
yang **sama** dengan sumber `lambda_factors`, sehingga ia adalah encoding kedua
atas satu selisih home-away. `paired_uefa_lambdas` menerapkan blend **sebelum**
factors, jadi selisih itu terkompresi dua kali — sementara evaluasi holdout di
fitter hanya memakai factors. Produksi karena itu menjalankan transform yang
tidak pernah divalidasi (contoh λ 1.60/1.20 di `ALL:KNOCKOUT_LEG1`: fitter
menghitung 1.410/1.393, runtime memublikasikan 1.261/1.589 — favoritnya
terbalik).

v2 menolkan `venue_blend` pada delapan profil hasil fit dan mempertahankan 1.0
hanya pada entri struktural `ALL:FINAL_NEUTRAL`. **Ini bukan perubahan model:**
`venue_blend` tak pernah dibaca `_probabilities`, `_metrics`, gate, maupun
coverage di fitter, sehingga seluruh metrik holdout, validation gate, dan
`lambda_factors` identik byte-per-byte dengan v1 — v2 justru membuat artifact
mendeskripsikan transform yang memang diukur. Yang berubah hanya delapan nilai
`venue_blend`, `artifact_version`, dan `artifact_checksum`.

Konsekuensi operasional: `load_uefa_rollout_authority` mengunci event rollout ke
`(artifact_version, artifact_checksum)`, jadi authority `CANARY 10%` yang
dibekukan untuk v1 **tidak** diwarisi v2. Authority efektif kembali ke `SHADOW`
0% dan pemberian ulang adalah tindakan operator eksplisit. Event v1 tetap utuh
di ledger append-only.

Reproduksi tanpa menulis artifact:

```bash
venv/bin/python -m backend.tools.fit_uefa_phase_policy \
  --cache /tmp/uefa_phase_sofascore_2024_2026.json
```

Refresh provider dan publication harus eksplisit. `--write-artifact` gagal bila
satu gate saja tidak lolos:

```bash
venv/bin/python -m backend.tools.fit_uefa_phase_policy \
  --cache /tmp/uefa_phase_sofascore_2024_2026.json --refresh

venv/bin/python -m backend.tools.fit_uefa_phase_policy \
  --cache /tmp/uefa_phase_sofascore_2024_2026.json --write-artifact
```

Perubahan artifact harus direview sebagai perubahan model: checksum, dataset
fingerprint, sample per profile, gate, holdout delta, dan **CI95** wajib ikut
diperiksa.

Untuk memulihkan authority UEFA, artifact harus di-fit ULANG di bawah gate
bukti (butuh cache provider; `--refresh` mengambilnya dari Sofascore). Selama
belum, seluruh pertandingan UEFA memakai `GENERIC_FALLBACK` — dan berdasarkan
delta di atas, hasil refit kemungkinan besar tetap `INSUFFICIENT_EVIDENCE`.

## Install schema dan bootstrap Phase 5

Migration menambah decision/result ledger dan trigger SQLite append-only.
Perintah pertama read-only; apply membuat serta memvalidasi online backup.

```bash
venv/bin/python -m backend.tools.migrate_uefa_phase_policy --db football.db
venv/bin/python -m backend.tools.migrate_uefa_phase_policy \
  --db football.db --apply --retain-backups 2
```

Migration `20260826_006` idempotent dan dicatat bersama checksum manifest di
`schema_migrations`. Ia menambah paired decision fields, evidence/rollout
ledger, trigger append-only, lalu membekukan authority awal sebagai
**`SHADOW` 0%**. Baris Phase 4 tetap terbaca sebagai `LEGACY_UNPAIRED` tetapi
tidak boleh masuk evidence forward. Checksum drift atau schema parsial
menghentikan proses.

Sebelumnya migration ini menyemai `CANARY 10%` — dan melakukannya dengan
meng-INSERT event rollout langsung, melewati `plan_uefa_rollout_change` beserta
gate-nya, atas dasar holdout offline saja. Migration skema memasang tabel; ia
tidak boleh memberi authority produksi. `MIGRATION_CHECKSUM` diturunkan dari
manifest SKEMA (tabel/kolom/trigger), jadi perubahan seeding ini tidak menggeser
checksum dan tidak memutus idempotensi.

## Decision ledger dan settlement

Prediksi produksi pre-kickoff menyimpan state, policy/artifact checksum, lambda
sebelum/sesudah fase, probabilitas terpublikasi, market effects, dan reason code
ke `uefa_phase_policy_decisions`. Backtest, generate sesudah kickoff, dan run
analysis-only tidak menulis decision produksi.

Settlement hanya memakai skor regulation eksplisit dari observation
`FORWARD_PIT`. Konflik skor terbaru antar-provider atau skor regulation yang
tidak tersedia akan di-skip; `Match.home_score`/`away_score` tidak digunakan
sebagai tebakan skor 90 menit.

```bash
# Read-only: hitung decision finished yang belum settled
venv/bin/python -m backend.tools.settle_uefa_phase_policy --db football.db

# Append hasil dan metric regulation-time
venv/bin/python -m backend.tools.settle_uefa_phase_policy \
  --db football.db --apply

# Batasi satu match saat investigasi
venv/bin/python -m backend.tools.settle_uefa_phase_policy \
  --db football.db --match-id 70001 --apply
```

Metric settlement meliputi Poisson NLL, goal MAE, 1X2 log loss/Brier,
BTTS Brier, dan O2.5 Brier untuk CONTROL, PHASE, serta arm terpublikasi.

## Evidence cycle dan rollout authority

Semua prediksi eligible menghitung CONTROL dan PHASE dari baseline lambda yang
sama. Hash `policy_checksum + match_id` menetapkan cohort secara deterministik;
hanya bucket di bawah `canary_percent` yang memublikasikan PHASE. Authority
untuk `uefa_phase_coefficients_20260828_v2` saat ini `SHADOW` 0%, jadi seluruh
match publikasi CONTROL sampai operator memberi authority baru.

```bash
# Evaluasi read-only (exit 2 selama FULL gate belum lengkap)
venv/bin/python -m backend.tools.run_uefa_phase_evidence_cycle \
  --db football.db

# Settle, persist evidence run immutable, dan jalankan safety auto-kill
venv/bin/python -m backend.tools.run_uefa_phase_evidence_cycle \
  --db football.db --apply

# CANARY kini juga butuh evidence run ber-eligible_for_canary
venv/bin/python -m backend.tools.manage_uefa_phase_rollout \
  --db football.db --target CANARY --percent 10 --evidence-run-id RUN_ID \
  --reason "forward evidence non-regressive" --actor operator --apply

# Semua perubahan authority dry-run secara default
venv/bin/python -m backend.tools.manage_uefa_phase_rollout \
  --db football.db --target SHADOW --reason "operator investigation"

# FULL memerlukan run-id dengan gate eligible_for_full=true
venv/bin/python -m backend.tools.manage_uefa_phase_rollout \
  --db football.db --target FULL --evidence-run-id RUN_ID \
  --reason "forward gate passed" --actor operator --apply
```

FULL membutuhkan 150 paired settled, 30 canary settled, 14 hari canary, masing-
masing 30 sampel UCL/UEL/UECL dan qualifying/league/knockout, CI bootstrap 95%
primary metrics non-regresif, serta tidak ada drift/boundary violation. Promosi
selalu manual. Publication mismatch atau regresi >5% pada 30 hasil canary
terakhir memicu event `KILLED` otomatis.

## Rollback dan observability

Emergency rollback proses:

```bash
UEFA_PHASE_POLICY_KILL_SWITCH=1
```

Kill switch tidak menghapus artifact atau ledger. Ia memaksa semua pertandingan
UEFA ke `GENERIC_FALLBACK`, sehingga phase-specific lambda/market/venue effects
menjadi netral sambil mempertahankan analisis generic UEFA.

- `GET /api/matches/{id}` memiliki field additive `uefa_phase_policy`.
- `GET /api/matches/{id}/uefa-phase-policy` mengembalikan frozen decision atau
  state/authority read-only bila belum ada capture produksi.
- `GET /api/uefa/phase-policy/health` menampilkan artifact, rollout authority,
  latest evidence, distribusi CONTROL/PHASE, legacy exclusions, integrity, dan
  settlement backlog.
- Detail match frontend v2 menampilkan kartu UEFA phase rollout read-only;
  promote/demote tetap hanya melalui CLI teraudit.
- Prediction readiness memberi advisory bila state belum resolved atau policy
  jatuh ke generic. Advisory tersebut tidak memblokir analisis generic UEFA.

Setelah deploy, periksa bahwa checksum health sama dengan artifact di repository,
jumlah fallback tidak melonjak karena metadata provider, dan settlement backlog
bertambah hanya ketika skor regulation eksplisit belum tersedia.
