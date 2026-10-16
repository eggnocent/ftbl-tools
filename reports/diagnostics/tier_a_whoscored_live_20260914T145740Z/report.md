# Tier A WhoScored live test

Started: 2026-09-14T14:57:41.032403+00:00

All tests use active application seasons and a read-only production database.
A complete result requires all 15 tab/scope groups and valid xG/xGA for each team.
Team completeness is checked against the provider Overall summary, not an independent league roster.

| League | Season | Teams | Groups / 15 | Status | Seconds |
|---|---|---:|---:|---|---:|
| Premier League | 2026-2027 | 20 | 15 | PASS | 49.5 |
| Championship | 2026-2027 | 24 | 15 | PASS | 37.8 |
| League One | 2026-2027 | 24 | 15 | PASS | 40.1 |
| League Two | 2026-2027 | 24 | 15 | PASS | 41.5 |
| La Liga | 2026-2027 | 20 | 15 | PASS | 39.3 |
| Serie A | 2026-2027 | 20 | 10 | FAIL | 36.8 |
| Bundesliga | 2026-2027 | 18 | 15 | PASS | 37.3 |
| 2. Bundesliga | 2026-2027 | 18 | 15 | PASS | 37.2 |
| Ligue 1 | 2026-2027 | 18 | 15 | PASS | 37.2 |
| Eredivisie | 2026-2027 | 18 | 15 | PASS | 39.2 |
| Primeira Liga | 2026-2027 | 18 | 15 | PASS | 38.2 |
| Pro League | 2026-2027 | 18 | 15 | PASS | 38.6 |
| Süper Lig | 2026-2027 | 18 | 15 | PASS | 37.2 |
| Russian Premier League | 2026-2027 | 16 | 15 | PASS | 36.6 |
| Scottish Premiership | 2026-2027 | 0 | 0 | FAIL | 23.7 |
| Brasileirão Série A | 2026 | 20 | 15 | PASS | 47.5 |
| MLS | 2026 | 30 | 15 | PASS | 40.0 |

## Serie A

- Home/summary: incomplete or inconsistent team set (19 rows; summary 20)
- Home/defensive: incomplete or inconsistent team set (19 rows; summary 20)
- Home/offensive: incomplete or inconsistent team set (19 rows; summary 20)
- Home/xg: incomplete or inconsistent team set (19 rows; summary 20)
- Home/xga: incomplete or inconsistent team set (19 rows; summary 20)

## Scottish Premiership

- RuntimeError: dictionary changed size during iteration
