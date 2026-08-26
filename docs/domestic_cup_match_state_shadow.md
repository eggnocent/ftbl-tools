# Domestic Cup Match State — Phase 3

Phase 3 menambahkan satu seam kanonis untuk keadaan pertandingan cup domestik.
Fitur ini bersifat API-only dan shadow-first. Pipeline prediksi produksi tetap
memakai perilaku legacy yang sama; seluruh row baru memiliki
`used_for_final_prediction=false` dan `production_allowed=false`.

## Kontrak state

Resolver `resolve_domestic_cup_match_state` mengembalikan salah satu state:

- `SINGLE_LEG`
- `TWO_LEG_FIRST`
- `TWO_LEG_SECOND_HOME_LEADS`
- `TWO_LEG_SECOND_AWAY_LEADS`
- `TWO_LEG_SECOND_LEVEL`
- `TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE`
- `UNKNOWN`

Venue hanya `HOME`, `NEUTRAL`, atau `UNKNOWN`. Pairing leg kedua wajib memiliki
canonical team ID yang exact, kompetisi dan musim yang sama, round yang sama,
leg pertama yang selesai sebelum leg kedua, serta skor yang tersedia. Nama tim
tidak pernah menjadi fallback. Label provider seperti “tied on aggregate” hanya
metadata round dan tidak dianggap sebagai skor agregat.

Konflik antar-provider ditandai `CUP_MATCH_STATE_PROVIDER_*_CONFLICT` dan field
terkait menjadi unknown. Missing venue, leg pertama, atau canonical pair juga
fail-closed. Semua kode tersebut advisory untuk readiness selama rollout ini.

## Evidence dan point-in-time

`domestic_cup_match_state_observations` adalah ledger append-only:

- `FORWARD_PIT`: benar-benar diamati ketika fixture/provider di-ingest.
- `RECONSTRUCTED`: metadata historis yang direkonstruksi dan tidak boleh
  disalahartikan sebagai bukti forward.

Skor evaluasi wajib berasal dari field provider yang eksplisit untuk skor 90
menit. `Match.home_score`/`away_score` historis tidak dipromosikan oleh backfill
karena dapat merepresentasikan extra time atau shootout. Sofascore
`homeScore.normaltime`/`awayScore.normaltime` dipertahankan bersama status
periode terminal.

## Shadow counterfactual

Engine produksi membekukan `pre_match_state_lambda` tepat sebelum faktor
knockout legacy. Candidate Phase 3 berangkat dari capture tersebut, sehingga ia
mengganti tahap state dalam counterfactual—bukan menumpuk faktor baru di atas
hasil produksi. Snapshot juga menyimpan lambda/probabilitas produksi yang
dipublikasikan sebagai pembanding terpisah.

Artefak default
`config/domestic_cup_match_state_shadow_v1.json` berstatus
`INSUFFICIENT_EVIDENCE`. Hanya evaluator dengan penulisan eksplisit yang dapat
menghasilkan artefak `RESEARCH_ONLY`; tidak ada auto-promotion.

Gate evaluator:

- minimal 100 pertandingan dengan outcome regulation yang valid;
- minimal 30 training dan 15 holdout untuk setiap factor yang diterbitkan;
- split kronologis dan satu timestamp group tidak boleh terbelah;
- Poisson GLM memakai competition fixed effects, home indicator, signed
  division gap, neutral venue, dan interaksi state per sisi;
- metrik: Poisson NLL, goal MAE, 1X2 Brier/log loss, BTTS Brier, dan Over 2.5
  Brier.

## Operasi

```bash
# Read-only plan
venv/bin/python -m backend.tools.migrate_domestic_cup_match_state --db football.db

# Online backup + integrity/page validation + migration + retain dua backup
venv/bin/python -m backend.tools.migrate_domestic_cup_match_state \
  --db football.db --apply --retain-backups 2

# Dry-run lalu apply dengan checkpoint dan bounded retry
venv/bin/python -m backend.tools.backfill_domestic_cup_match_state --status finished
venv/bin/python -m backend.tools.backfill_domestic_cup_match_state \
  --status finished --apply --batch-size 100 --max-retries 2

# Observability dan evaluation
venv/bin/python -m backend.tools.audit_domestic_cup_match_state
venv/bin/python -m backend.tools.settle_domestic_cup_match_state_shadow
venv/bin/python -m backend.tools.evaluate_domestic_cup_match_state_shadow --mode forward
venv/bin/python -m backend.tools.evaluate_domestic_cup_match_state_shadow --mode historical
```

Capture dapat dihentikan tanpa menyentuh produksi:

```bash
DOMESTIC_CUP_MATCH_STATE_SHADOW_MODE=off
```

Default adalah `capture`. Artifact path dapat dioverride dengan
`DOMESTIC_CUP_MATCH_STATE_ARTIFACT`; artifact tetap ditolak bila mencoba
menetapkan `production_allowed=true`.

## API

Field additive `domestic_cup_match_state` dan
`domestic_cup_match_state_shadow` tersedia pada detail match dan response
prediksi. Endpoint khusus:

```text
GET /api/matches/{match_id}/domestic-cup-state
```

Response selalu menyatakan `production_effect: "NONE"` pada rollout Phase 3.
