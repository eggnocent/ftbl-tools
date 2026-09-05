# Tier A cross-provider identity repair — 2026-09-05

**Applied and verified against the running local dashboard backend.** All four conflicts are resolved. 2. Bundesliga is `ready` with 18/18 teams; Russian Premier League is `ready` with 16/16 teams. Both report 100% WhoScored xG/xGA coverage, zero identity conflicts and zero duplicate logical rows. All ten leagues from the original scraping incident are now `ready`.

## Cause and reviewed scope

Four clubs had two ACTIVE canonical records. Sofascore and one historical ESPN name mapping pointed to the older record; WhoScored, FotMob and current ESPN mappings pointed to the current record. The dashboard correctly reported one conflict in 2. Bundesliga and three in Russian Premier League despite complete WhoScored xG/xGA.

The provider-native names agree across these pairs. Current-season compatibility rows already use the surviving IDs. Each pair has one compatibility row per season, so canonical reconciliation does not require deleting or combining statistical rows.

| Club | Historical ID → surviving ID | Sofascore ID | WhoScored ID |
| --- | --- | --- | --- |
| Eintracht Braunschweig | 641 → 1604 | 2557 | 1138 |
| Akron Togliatti | 300 → 1705 | 285689 | 28586 |
| FC Rostov | 699 → 1703 | 2326 | 562 |
| FC Krasnodar | 688 → 1702 | 34425 | 7164 |

## Execution and safeguards

The repair uses the existing `merge_canonical_entities` service, with these four explicit pairs and exact provider ownership/name preconditions. It copies aliases, moves provider mappings, redirects mutable match/team-stat identity references and marks the historical canonical record MERGED with an explicit redirect. No fuzzy expansion or unrelated club merge is involved.

A transaction with `BEGIN IMMEDIATE` prevents concurrent writes during validation and merge. Active running jobs and queued Tier A jobs abort the repair. Apply requires a fresh SQLite backup; canonical/provider state must still match that backup. Any failed acceptance check rolls back all four merges.

The read-only dashboard check first reproduced `ger.2: partial / 1 conflict` and `rus.1: partial / 3 conflicts`. The dry run then performed the exact four merges, checked their effects and rolled the transaction back. It produced zero conflicts and `ready` for both leagues.

Evidence:

- [Dry-run report](tier_a_provider_conflicts_dry_run_2026-09-05.json).
- [Apply report](tier_a_provider_conflicts_applied_2026-09-05.json), including the backup location, before/after state and operation counts.

Checks compare all columns of the **78 affected historical snapshots** and all non-identity columns of the **12 affected TeamStats rows** before/after. They also require unchanged coverage for every other Tier A league, no duplicate logical team rows, and a second merge of each pair to be a no-op.

## Regression coverage

`test_reviewed_provider_merge_clears_coverage_and_survives_reingestion` exercises each actual ID/name pair in an isolated database. It first asserts the original coverage conflict, then confirms that a merge clears it, the stored historical snapshot remains unchanged, and another WhoScored ingestion neither creates a duplicate row nor restores the conflict.

The repair changes local database identity state. Prediction algorithms, thresholds and historical snapshot payloads are outside its mutation scope.

Validation completed: **27 tests passed** across canonical redirect resolution, Tier A coverage, the existing identity repair tool and the WhoScored runner. The frozen O/U code/configuration/artifact hashes still match the experiment manifest. A post-commit HTTP request to `/api/tiers/A/coverage` reproduced the accepted result in the dashboard's own read path.

Applied changes: 4 redirects, 4 copied aliases, 8 provider mappings moved and 256 mutable identity references updated. The full pre-repair SQLite backup is recorded in the apply report and passed `PRAGMA quick_check`. The audited one-time runner is retained locally at `.backups/repair_provider_conflicts_20260905.py`.
