import { expect, test } from '@playwright/test'

const tierALeagues = [
  ['eng.1', 'Premier League', 'England', 'split'],
  ['eng.2', 'Championship', 'England', 'split'],
  ['eng.3', 'League One', 'England', 'split'],
  ['eng.4', 'League Two', 'England', 'split'],
  ['esp.1', 'La Liga', 'Spain', 'split'],
  ['ita.1', 'Serie A', 'Italy', 'split'],
  ['ger.1', 'Bundesliga', 'Germany', 'split'],
  ['ger.2', '2. Bundesliga', 'Germany', 'split'],
  ['fra.1', 'Ligue 1', 'France', 'split'],
  ['ned.1', 'Eredivisie', 'Netherlands', 'split'],
  ['por.1', 'Primeira Liga', 'Portugal', 'split'],
  ['bel.1', 'Pro League', 'Belgium', 'split'],
  ['tur.1', 'Süper Lig', 'Turkey', 'split'],
  ['rus.1', 'Russian Premier League', 'Russia', 'split'],
  ['sco.1', 'Scottish Premiership', 'Scotland', 'split'],
  ['bra.1', 'Brasileirão Série A', 'Brazil', 'calendar'],
  ['usa.1', 'MLS', 'USA', 'calendar'],
] as const

const coverage = {
  tier: 'A',
  provider: 'whoscored',
  total: 17,
  leagues: tierALeagues.map(([league_key, name, country, season_mode], index) => ({
    league_key,
    name,
    country,
    continent: country === 'Brazil' || country === 'USA' ? 'americas' : 'europe',
    season_mode,
    target_season: season_mode === 'calendar' ? '2026' : '2026-2027',
    latest_provider_season: index === 0 ? '2025-2026' : null,
    raw_team_rows: index === 0 ? 20 : 0,
    logical_team_count: index === 0 ? 20 : 0,
    provider_team_count: index === 0 ? 20 : 0,
    ws_complete_count: index === 0 ? 20 : 0,
    identity_unmapped: 0,
    identity_conflicts: 0,
    duplicate_logical_rows: 0,
    merged_redirect_missing: 0,
    coverage_pct: index === 0 ? 100 : 0,
    last_scraped: index === 0 ? '2026-08-25T08:00:00' : null,
    status: index === 0 ? 'stale' : 'missing',
  })),
}

test.beforeEach(async ({ page }) => {
  await page.route('**/api/leagues', route => route.fulfill({ json: [] }))
  await page.route('**/api/scrape/jobs?**', route => route.fulfill({ json: { items: [] } }))
})

test('tier A renders the shared coverage registry and operational state', async ({ page }) => {
  await page.route('**/api/tiers/A/coverage', route => route.fulfill({ json: coverage }))

  await page.goto('/tier-a')

  await expect(page.getByRole('heading', { name: 'Tier A — Premium' })).toBeVisible()
  await expect(page.getByTestId('tier-a-league-card')).toHaveCount(17)
  const premierLeague = page.getByTestId('tier-a-league-card').filter({
    has: page.getByRole('heading', { name: 'Premier League', exact: true }),
  })
  await expect(premierLeague).toContainText('Target 2026-2027')
  await expect(premierLeague).toContainText('Provider 2025-2026')
  await expect(premierLeague).toContainText('20/20 tim')
  await expect(premierLeague).toContainText('Stale')
})

test('tier A exposes identity blockers on the affected league card', async ({ page }) => {
  const conflicted = structuredClone(coverage)
  Object.assign(conflicted.leagues[0], {
    status: 'partial',
    identity_conflicts: 2,
    duplicate_logical_rows: 1,
    merged_redirect_missing: 1,
  })
  await page.route('**/api/tiers/A/coverage', route => route.fulfill({ json: conflicted }))

  await page.goto('/tier-a')
  const premierLeague = page.getByTestId('tier-a-league-card').filter({
    has: page.getByRole('heading', { name: 'Premier League', exact: true }),
  })

  await expect(premierLeague).toContainText('2 konflik identitas')
  await expect(premierLeague).toContainText('1 baris duplikat')
  await expect(premierLeague).toContainText('1 redirect merge belum ada')
})

test('tier A shows an error and exposes no scrape action when registry loading fails', async ({ page }) => {
  await page.route('**/api/tiers/A/coverage', route => route.fulfill({ status: 503, json: { detail: 'offline' } }))

  await page.goto('/tier-a')

  await expect(page.getByText('Coverage Tier A gagal dimuat')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Scrape Stats' })).toHaveCount(0)
})

test('tier A queues a single league and renders persisted job progress', async ({ page }) => {
  await page.route('**/api/tiers/A/coverage', route => route.fulfill({ json: coverage }))
  const queued = {
    id: 91,
    job_type: 'TIER_A_TEAM_STATS',
    scope_type: 'competition',
    scope_key: 'eng.1',
    mode: 'force_refresh',
    status: 'QUEUED',
    total_items: 1,
    processed_items: 0,
    success_count: 0,
    failed_count: 0,
    skipped_count: 0,
    progress_percent: 0,
    payload_json: { league_keys: ['eng.1'] },
    result_json: null,
    error_summary: null,
    deduplicated: false,
  }
  await page.route('**/api/scrape/whoscored/team-stats/jobs', async route => {
    expect(route.request().postDataJSON()).toEqual({ league_keys: ['eng.1'] })
    await route.fulfill({ status: 202, json: queued })
  })
  await page.route('**/api/scrape/jobs/91', route => route.fulfill({ json: {
    ...queued,
    status: 'SUCCESS',
    processed_items: 1,
    success_count: 1,
    progress_percent: 100,
    result_json: { items: [{ league_key: 'eng.1', status: 'SUCCESS', saved_teams: 20 }] },
  } }))

  await page.goto('/tier-a')
  const premierLeague = page.getByTestId('tier-a-league-card').filter({
    has: page.getByRole('heading', { name: 'Premier League', exact: true }),
  })
  await premierLeague.getByRole('button', { name: 'Scrape Stats' }).click()

  await expect(page.getByRole('progressbar', { name: 'Progress scrape Tier A' })).toHaveAttribute('aria-valuenow', '100')
  await expect(premierLeague).toContainText('20 tim tersimpan')
})

test('tier A exposes structured job failure and retries every unfinished league', async ({ page }) => {
  await page.route('**/api/tiers/A/coverage', route => route.fulfill({ json: coverage }))
  const failed = {
    id: 92,
    job_type: 'TIER_A_TEAM_STATS',
    scope_type: 'all',
    scope_key: 'whoscored-tier-a',
    mode: 'force_refresh',
    status: 'FAILED',
    total_items: 2,
    processed_items: 2,
    success_count: 0,
    failed_count: 1,
    skipped_count: 1,
    progress_percent: 100,
    payload_json: { league_keys: ['eng.1', 'esp.1'] },
    result_json: { items: [
      { league_key: 'eng.1', status: 'FAILED', code: 'TARGET_SEASON_UNAVAILABLE', message: 'Regular stage belum tersedia.' },
      { league_key: 'esp.1', status: 'SKIPPED_PROVIDER_ABORT', reason: 'PROVIDER_DISCOVERY_UNAVAILABLE' },
    ] },
    error_summary: '1 league(s) failed',
  }
  let requestNumber = 0
  await page.route('**/api/scrape/whoscored/team-stats/jobs', async route => {
    requestNumber += 1
    if (requestNumber === 1) {
      await route.fulfill({ status: 202, json: { ...failed, status: 'QUEUED', processed_items: 0, result_json: null } })
      return
    }
    expect(route.request().postDataJSON()).toEqual({ league_keys: ['eng.1', 'esp.1'] })
    await route.fulfill({ status: 202, json: { ...failed, id: 93, status: 'QUEUED', processed_items: 0, result_json: null } })
  })
  await page.route('**/api/scrape/jobs/92', route => route.fulfill({ json: failed }))
  await page.route('**/api/scrape/jobs/93', route => route.fulfill({ json: { ...failed, id: 93, status: 'RUNNING' } }))

  await page.goto('/tier-a')
  const premierLeague = page.getByTestId('tier-a-league-card').filter({
    has: page.getByRole('heading', { name: 'Premier League', exact: true }),
  })
  await premierLeague.getByRole('button', { name: 'Scrape Stats' }).click()

  await expect(premierLeague).toContainText('TARGET_SEASON_UNAVAILABLE')
  await expect(premierLeague).toContainText('Regular stage belum tersedia')
  await page.getByRole('button', { name: 'Retry 2 liga' }).click()
  await expect.poll(() => requestNumber).toBe(2)
})
