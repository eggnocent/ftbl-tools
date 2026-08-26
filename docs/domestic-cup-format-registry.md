# Domestic cup format registry v1

## Scope

`config/domestic_cup_formats_v1.json` is the authoritative, provider-neutral
rule artifact for domestic cups that currently have local match data.  It
covers 15 competitions.  The other 26 registered cups are explicitly marked
`no_local_data`; they are not assigned guessed rules.

Each supported entry is bound to:

- a canonical competition and country;
- one or more explicit season keys (with provider aliases where necessary);
- an official source, publication/access date, and effective date;
- canonical stage/round codes, tie format, venue mode, and format family.

The resolver is point-in-time.  For example, the Copa Colombia Round of 16
resolves as two-legged before the DIMAYOR amendment on 19 August 2026 and as
single-legged from that date onward.

## Runtime contract

Use `backend.services.domestic_cup_state.resolve_domestic_cup_state` for a
read-only snapshot.  It owns the composition of:

- official competition format;
- provider PIT evidence;
- parent-league membership and division gap;
- deterministic tie identity and aggregate state.

Provider evidence has priority.  The registry fills missing values; it never
silently overwrites a provider disagreement.  A provider/rule disagreement is
reported as `format_resolution_status=CONFLICT`, and format adjustments fail
closed.

Two-legged ties use either the provider `tie_id` or the deterministic fallback:

`competition + season + round_code + sorted canonical team IDs`

Date proximity and display names are not part of tie identity.

## Policy v3

`config/domestic_cup_profiles_v1.json` introduces a hierarchical strength
profile contract:

1. exact competition;
2. format family;
3. global pool;
4. control.

An exact profile is emitted only after all gates pass: 60 total matches, 30
cross-division matches, and 15 chronological holdout matches.  The shipped
artifact therefore uses the proven pooled profile and reports
`POOLED_FALLBACK`.  The model remains shadow-only and
`production_allowed=false`; official rules may be active without granting the
statistical model production authority.  Existing rollout ledgers and gates
remain the sole promotion authority.

## Migration and backfill

Plan first:

```bash
venv/bin/python -m backend.tools.migrate_domestic_cup_formats --db football.db
```

Apply only in an operator-controlled maintenance window (the command creates
and validates an online SQLite backup):

```bash
venv/bin/python -m backend.tools.migrate_domestic_cup_formats \
  --db football.db --apply
```

Then inspect the existing backfill in dry-run mode before applying it:

```bash
venv/bin/python -m backend.tools.backfill_match_competition_context \
  --db football.db
venv/bin/python -m backend.tools.backfill_match_competition_context \
  --db football.db --apply
```

Historical enrichment is persisted with `evidence_mode=RECONSTRUCTED`.  It may
support diagnostics and research but cannot become forward PIT evidence.

## Operational API and UI

- `GET /api/matches/{id}` includes `domestic_cup_state`.
- `GET /api/matches/{id}/domestic-cup-state` exposes the deep snapshot.
- `GET /api/domestic-cup/health` includes registry coverage and model-profile
  fallback health.
- The match card displays `RULE ACTIVE`, `MODEL SHADOW`, `POOLED FALLBACK`, or
  `CONFLICT` independently, so rule certainty is not confused with model
  rollout state.

Regular league fixtures return `NOT_DOMESTIC_CUP` before any cup identity or
observation write.  Regression tests freeze this isolation boundary.
