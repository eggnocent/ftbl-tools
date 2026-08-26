# Domestic Cup Policy — Phase 4 Rollout

Phase 4 menyatukan normalisasi kekuatan lintas divisi dan kondisi pertandingan
cup ke satu policy kanonis. Runtime saat ini memakai `domestic_cup_policy_v2`.
Default deployment tetap `SHADOW`: candidate selalu
dihitung dan dibekukan, tetapi lambda/market produksi tetap memakai `CONTROL`
(perilaku legacy) sampai operator memberikan authority yang didukung evidence
run immutable.

## Batas keselamatan

- Hanya domestic cup yang terdaftar di registry provider-neutral yang berlaku.
- Hanya capture pre-kickoff dengan `input_scope.evidence_mode` dan
  `match_state.evidence_mode` yang bernilai persis `FORWARD_PIT` yang dapat
  menerima treatment. Nilai hilang, reconstructed, atau label lain ditolak.
- Backtest dan generate sesudah kickoff memaksa kedua evidence mode menjadi
  `RECONSTRUCTED`. Candidate tetap dihitung untuk diagnosis, semua assignment
  dimatikan, dan hasil eksperimen tidak ditulis ke ledger produksi.
- Evidence hasil wajib memakai skor regulation eksplisit dari provider;
  `Match.home_score`/`away_score` tidak pernah ditebak sebagai skor 90 menit.
- Settlement hanya menerima observation `FORWARD_PIT`; skor reconstructed
  diabaikan dan konflik skor regulation antar-provider ditolak.
- Policy membuat empat candidate dari input yang sama: `CONTROL`, `STRENGTH`,
  `MATCH_STATE`, dan `JOINT`.
- Probabilitas setiap candidate dihitung oleh ensemble produksi yang sama
  (Poisson/Negative Binomial + Dixon-Coles), memakai variance, jumlah laga,
  tipe kompetisi, dan liga yang sama. Konteks yang hilang/tidak cocok menutup
  gate dengan `DOMESTIC_CUP_MARKET_MODEL_CONTEXT_REQUIRED`.
- Setelah publikasi, boundary check membandingkan `p1x2`, BTTS, dan O/U 2.5
  candidate terpilih dengan output ensemble aktual. Mismatch memaksa
  `CONTROL_FALLBACK` dan tidak pernah menjadi evidence rollout yang valid.
- Urutan `JOINT` adalah strength terhadap lambda pre-state, lalu match-state.
- Dua component individual tidak boleh aktif bersamaan tanpa authority `JOINT`.
- Canary assignment stabil berdasarkan match ID, terpisah per component, dan
  dibatasi maksimum 10%.
- Missing table, artifact drift, checksum drift, state reconstructed, capture
  post-kickoff, atau exception selalu kembali ke `CONTROL`.
- Tidak ada auto-promotion. Evidence cycle hanya dapat melakukan automatic
  safety kill; promotion tetap tindakan operator eksplisit.

Keputusan produksi dibekukan di `domestic_cup_policy_decisions`. Outcome dan
metrik berada di `domestic_cup_policy_results`; evidence report di
`domestic_cup_evidence_runs`; setiap perubahan authority berupa event baru di
`domestic_cup_rollout_events`. Keempat ledger append-only dilindungi listener
ORM dan trigger SQLite untuk `UPDATE`/`DELETE`.

## Install schema

Migration bersifat additive. Plan tidak menulis database. Apply membuat online
backup SQLite, menjalankan integrity/page validation, memasang trigger
append-only, lalu seed authority `SHADOW` untuk ketiga component.

```bash
# Read-only
venv/bin/python -m backend.tools.migrate_domestic_cup_policy --db football.db

# Apply, kemudian hanya pertahankan dua backup tervalidasi terbaru
venv/bin/python -m backend.tools.migrate_domestic_cup_policy \
  --db football.db --apply --retain-backups 2
```

Migration idempotent dan dicatat dengan checksum di `schema_migrations`.
Checksum mismatch atau schema parsial menghentikan proses.

Migration `20260826_003` adalah artefak historis policy v1 dan checksum-nya
sengaja dibekukan. Upgrade runtime ke v2 tidak mengubah atau menjalankan ulang
manifest migration tersebut.

## Upgrade dan rebase policy v2

Decision, result, evidence run, dan rollout event v1 tidak dihapus. Gate,
authority, status, settlement, dan health v2 hanya membaca baris dengan versi
serta checksum v2 yang persis cocok. Health melaporkan arsip yang dikecualikan
melalui `excluded_legacy_evidence`.

Sesudah deploy v2, buat evidence report v2 baru dan rebase ketiga authority ke
`SHADOW`. Perintah berikut bersifat append-only; jalankan tanpa `--apply` lebih
dahulu bila ingin memeriksa plan.

```bash
venv/bin/python -m backend.tools.run_domestic_cup_evidence_cycle \
  --db football.db --apply

venv/bin/python -m backend.tools.manage_domestic_cup_rollout \
  --db football.db --component strength --target SHADOW \
  --reason "rebase authority to domestic cup policy v2" --actor operator --apply
venv/bin/python -m backend.tools.manage_domestic_cup_rollout \
  --db football.db --component match_state --target SHADOW \
  --reason "rebase authority to domestic cup policy v2" --actor operator --apply
venv/bin/python -m backend.tools.manage_domestic_cup_rollout \
  --db football.db --component joint --target SHADOW \
  --reason "rebase authority to domestic cup policy v2" --actor operator --apply
```

Jangan memakai evidence run v1 untuk promotion v2; checksum gate akan menolak
transisi tersebut.

## Evidence cycle

Jalankan dry-run lebih dahulu. Lock filesystem mencegah dua evaluator berjalan
bersamaan. Exit code `2` berarti hasil yang sehat namun masih
`SHADOW_BLOCKED`; exit code `3` berarti lock sedang dipegang proses lain.

```bash
# Read-only: tidak settle dan tidak menulis report
venv/bin/python -m backend.tools.run_domestic_cup_evidence_cycle \
  --db football.db

# Settle outcome regulation baru, simpan report idempotent, dan jalankan kill gate
venv/bin/python -m backend.tools.run_domestic_cup_evidence_cycle \
  --db football.db --apply
```

Gate canary konservatif:

- minimum settled: strength 100, match-state 150, joint 150;
- minimal tiga kompetisi dan satu kompetisi maksimum 60% sampel;
- match-state/joint minimal 30 sampel per faktor tie/venue;
- upper bound bootstrap CI 95% untuk Poisson NLL dan 1X2 Brier harus `<= 0`;
- regresi secondary metric maksimum 2%;
- regresi primary subgroup maksimum 5% untuk subgroup `n >= 20`;
- joint hanya eligible bila kedua component individual juga lolos.

Promotion `FULL` membutuhkan minimal 100 keputusan canary settled, rentang
minimal 14 hari, gate metrik/coverage yang sama, dan tidak pernah mengalami
automatic kill. Production-boundary violation atau regresi primary rolling-30
di atas 5% memicu event `KILLED` otomatis untuk arm aktif.

## Promotion, demotion, dan rollback

Perintah tanpa `--apply` hanya membuat plan. Evidence run ID harus berasal dari
report yang tersimpan dan cocok dengan policy checksum serta versi artifact.

```bash
# Plan canary strength 5%
venv/bin/python -m backend.tools.manage_domestic_cup_rollout \
  --db football.db --component strength --target CANARY --percent 5 \
  --evidence-run-id RUN_ID --reason "forward gates passed" --actor operator

# Apply plan yang sama
venv/bin/python -m backend.tools.manage_domestic_cup_rollout \
  --db football.db --component strength --target CANARY --percent 5 \
  --evidence-run-id RUN_ID --reason "forward gates passed" --actor operator --apply

# Demotion langsung; evidence run tidak diperlukan
venv/bin/python -m backend.tools.manage_domestic_cup_rollout \
  --db football.db --component strength --target SHADOW \
  --reason "operator rollback" --actor operator --apply
```

Emergency process-wide rollback:

```bash
DOMESTIC_CUP_KILL_SWITCH=1
```

Kill switch menahan semua assignment pada `CONTROL` tanpa mengubah ledger.
Setelah insiden diaudit, catat event `KILLED` atau `SHADOW` per component agar
authority persisten juga merefleksikan keputusan operator.

## Observability

- `GET /api/matches/{id}` dan
  `GET /api/matches/{id}/prediction-readiness` memiliki field additive
  `domestic_cup_policy`.
- `GET /api/matches/{id}/domestic-cup-policy` menampilkan frozen decision,
  candidate, state, scope, artifact, evidence gate, dan current authority.
- `GET /api/domestic-cup/health` menampilkan kill switch, authority v2 terkini,
  evidence run v2 terbaru, jumlah decision/settlement v2, serta ringkasan arsip
  legacy yang dikecualikan.
- Match detail frontend menampilkan kartu operator hanya untuk domestic cup dan
  selalu menyebutkan apakah policy benar-benar memengaruhi produksi.

Status awal yang diharapkan setelah migration dan evidence cycle pertama adalah
`SHADOW_BLOCKED` dengan `effective_arm=CONTROL`. Itu bukan error: sistem sedang
menunggu bukti forward yang memenuhi gate.
