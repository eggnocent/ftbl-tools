import { expect, test } from '@playwright/test'

const leagues = [
  {
    continent: 'Eropa',
    countries: [
      {
        country: 'England',
        competitions: [
          { id: 'eng.1', name: 'Premier League', is_cup: false, tier: 'A' },
          { id: 'eng.2', name: 'Championship', is_cup: false, tier: 'A' },
        ],
      },
    ],
  },
]

const matches = [
  {
    id: 991,
    home_team: 'Manchester City',
    away_team: 'Liverpool',
    match_date: '2026-08-22T19:00:00+07:00',
    league: 'Premier League',
    status: 'scheduled',
    home_score: null,
    away_score: null,
    best_bet: {
      market: 'over_under',
      selection: 'Over',
      line: 2.5,
      confidence: 0.72,
      odds: 1.91,
    },
    predictions: [
      { type: '1x2', prediction: 'home', confidence: 0.66, is_value_bet: false },
      { type: 'over_under', prediction: 'over', line: 2.5, confidence: 0.72, is_value_bet: true },
    ],
  },
]

test.beforeEach(async ({ page }) => {
  const corsHeaders = { 'access-control-allow-origin': '*' }

  await page.route('**/api/leagues', route => route.fulfill({ headers: corsHeaders, json: leagues }))
  await page.route('**/api/matches**', route => route.fulfill({ headers: corsHeaders, json: matches }))
  await page.route('**/api/scrape/jobs?**', route => route.fulfill({ headers: corsHeaders, json: { items: [] } }))
  await page.route('**/api/tiers/A/coverage', route => route.fulfill({
    headers: corsHeaders,
    json: {
      tier: 'A',
      provider: 'whoscored',
      total: 1,
      leagues: [{
        league_key: 'eng.1',
        name: 'Premier League',
        country: 'England',
        continent: 'europe',
        season_mode: 'split',
        target_season: '2026-2027',
        latest_provider_season: null,
        raw_team_rows: 0,
        logical_team_count: 0,
        provider_team_count: 0,
        ws_complete_count: 0,
        identity_unmapped: 0,
        identity_conflicts: 0,
        duplicate_logical_rows: 0,
        merged_redirect_missing: 0,
        coverage_pct: 0,
        last_scraped: null,
        status: 'missing',
      }],
    },
  }))
})

test('dashboard workflow remains usable across responsive layouts', async ({ page }, testInfo) => {
  await page.goto('/')

  await expect(page.getByRole('heading', { name: 'Dashboard' })).toBeVisible()
  await expect(page.getByText('Manchester City', { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Match intelligence' })).toBeVisible()

  const viewport = page.viewportSize()
  if (testInfo.project.name === 'mobile') {
    const visibleSidebar = page.locator('[data-tour="sidebar-nav"]:visible')
    await expect(visibleSidebar).toHaveCount(0)
    await page.getByRole('button', { name: 'Buka navigasi' }).click()
    await expect(visibleSidebar).toHaveCount(1)
    await page.keyboard.press('Escape')
  } else {
    await expect(page.locator('[data-tour="sidebar-nav"]')).toBeVisible()
  }

  const width = await page.evaluate(() => ({
    client: document.documentElement.clientWidth,
    scroll: document.documentElement.scrollWidth,
  }))
  expect(width.scroll, `document overflow at ${viewport?.width}px`).toBeLessThanOrEqual(width.client + 1)

  await page.getByRole('button', { name: 'Tambah ke prediction queue' }).click()
  await page.getByRole('button', { name: 'Buka prediction queue' }).click()
  await expect(page.getByRole('heading', { name: 'Prediction queue' })).toBeVisible()
  await expect(page.getByText('Manchester City vs Liverpool', { exact: true })).toBeVisible()
  const detailLink = page.getByRole('link', { name: 'Buka detail Manchester City vs Liverpool di tab baru' })
  await expect(detailLink).toHaveAttribute('target', '_blank')
  await expect(detailLink).toHaveAttribute('rel', 'noopener noreferrer')
  await page.keyboard.press('Escape')

  await page.getByRole('button', { name: /Semua liga/ }).click()
  await expect(page.getByRole('heading', { name: 'Pilih liga' })).toBeVisible()
  await page.getByRole('button', { name: /Premier League/ }).click()
  await expect(page).toHaveURL(/league=eng\.1/)
})
