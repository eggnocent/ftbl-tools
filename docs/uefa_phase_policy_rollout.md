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
di dalam bound, holdout degradation di dalam toleransi yang dibekukan, dan
minimal dua metric membaik. Profile sparse tidak dipublikasikan dan otomatis
memakai generic UEFA.

Artifact saat implementasi ini berstatus `READY`, coverage holdout `0.931322`,
dan checksum:

```text
a78b2fb3a4984025872336725e261b9e0d7ebd6970bbddc28eac029e42b711ee
```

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
fingerprint, sample per profile, gate, dan holdout delta wajib ikut diperiksa.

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
`CANARY 10%`. Baris Phase 4 tetap terbaca sebagai `LEGACY_UNPAIRED` tetapi tidak
boleh masuk evidence forward. Checksum drift atau schema parsial menghentikan
proses.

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
pada authority awal hanya bucket `<10%` yang memublikasikan PHASE.

```bash
# Evaluasi read-only (exit 2 selama FULL gate belum lengkap)
venv/bin/python -m backend.tools.run_uefa_phase_evidence_cycle \
  --db football.db

# Settle, persist evidence run immutable, dan jalankan safety auto-kill
venv/bin/python -m backend.tools.run_uefa_phase_evidence_cycle \
  --db football.db --apply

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
