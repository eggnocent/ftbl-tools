import { expect, test } from '@playwright/test'

function leagueCoverage(overrides: Record<string, unknown> = {}) {
  return {
    league: 'Thai League 1',
    espn_slug: 'tha.1',
    season: '2026-2027',
    teams: 0,
    sc_filled: 0,
    sc_pct: 0,
    sc_basic_pct: 0,
    xg_pct: 0,
    xg_source: 'none',
    nb_pct: 0,
    last_scraped: '2026-08-24T04:49:22',
    match_stats: 0,
    lineups: 0,
    status: 'stale',
    seasonal_status: 'stale',
    xg_status: 'missing',
    target_season: '2026-2027',
    provider_season: '2025-2026',
    raw_team_rows: 0,
    logical_team_count: 0,
    provider_team_count: 16,
    snapshot_row_count: 16,
    expected_team_count: 16,
    fetched_team_count: 16,
    verified_nonparticipant_count: 0,
    unresolved_absent_count: 0,
    unavailable_count: 0,
    identity_unmapped: 0,
    identity_conflicts: 0,
    duplicate_logical_rows: 0,
    seasonal_field_pct: 95.8,
    seasonal_snapshot_at: '2026-08-24T04:49:22',
    match_context_at: null,
    issues: [
      { code: 'PROVIDER_SEASON_STALE', count: 1, team_names: [] },
      { code: 'XG_CURRENT_MISSING', count: 1, team_names: [] },
    ],
    ...overrides,
  }
}

test.beforeEach(async ({ page }) => {
  await page.route('**/api/leagues', route => route.fulfill({ json: [] }))
  await page.route('**/api/scrape/jobs?**', route => route.fulfill({ json: { items: [] } }))
  await page.route('**/api/tiers/B/coverage', route => route.fulfill({
    json: { tier: 'B', provider: 'sofascore', total: 1, leagues: [leagueCoverage()] },
  }))
  await page.route('**/api/tiers/C/coverage', route => route.fulfill({
    json: {
      tier: 'C',
      provider: 'sofascore',
      total: 1,
      leagues: [leagueCoverage({
        league: 'League Two',
        espn_slug: 'eng.4',
        status: 'partial',
        seasonal_status: 'partial',
        provider_season: '2026-2027',
        raw_team_rows: 23,
        logical_team_count: 22,
        provider_team_count: 24,
        expected_team_count: 24,
        fetched_team_count: 24,
        identity_conflicts: 1,
        duplicate_logical_rows: 1,
        issues: [
          { code: 'IDENTITY_CONFLICT', count: 1, team_names: ['Example FC'] },
          { code: 'DUPLICATE_LOGICAL_TEAM', count: 1, team_names: ['Example FC'] },
        ],
      })],
    },
  }))
})

test('tier B/C exposes season, identity, and xG readiness independently', async ({ page }) => {
  await page.goto('/tier-b')

  await expect(page.getByRole('heading', { name: 'Tier B & C — Sofascore' })).toBeVisible()
  const thai = page.getByTestId('tier-b-league-card').filter({
    has: page.getByText('Thai League 1', { exact: true }),
  })
  await expect(thai).toContainText('Target season')
  await expect(thai).toContainText('2026-2027')
  await expect(thai).toContainText('2025-2026')
  await expect(thai).toContainText('Snapshot provider berasal dari musim lama')
  await expect(thai).toContainText('xG musim berjalan belum ada')

  const leagueTwo = page.getByTestId('tier-b-league-card').filter({
    has: page.getByText('League Two', { exact: true }),
  })
  await expect(leagueTwo).toContainText('Identitas: 0 belum dipetakan · 1 konflik · 1 duplikat')
  await expect(leagueTwo).toContainText('Example FC')
})
