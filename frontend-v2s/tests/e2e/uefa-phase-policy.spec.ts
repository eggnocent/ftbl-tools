import { expect, test } from '@playwright/test'

const uefaPolicy = {
  applicable: true,
  decision_id: 'decision-uefa-1',
  policy_version: 'uefa_phase_policy_v1',
  status: 'ACTIVE',
  rollout_status: 'CANARY_APPLIED',
  effective_arm: 'PHASE',
  phase_key: 'KNOCKOUT_ROUND_OF_16_LEG2_LEVEL',
  profile_key: 'ALL:KNOCKOUT_LEG2_LEVEL',
  evidence_mode: 'FORWARD_PIT',
  production_effect: 'PHASE_AND_MARKETS',
  used_for_final_prediction: true,
  evidence_eligible: true,
  publication_integrity_status: 'VALID',
  match_state: {
    competition_code: 'UCL',
    season_key: '2026-2027',
    stage_code: 'KNOCKOUT_PHASE',
    round_code: 'ROUND_OF_16',
    match_format: 'TWO_LEG',
    leg_number: 2,
    tie_id: 'ucl-r16-1',
    aggregate_score_before: '1-1',
    neutral_site: false,
    resolution_status: 'READY',
    prediction_eligible: true,
    evidence_mode: 'FORWARD_PIT',
  },
  assignment: {
    assigned: true,
    bucket_percent: 4.25,
    canary_percent: 10,
    authority_valid: true,
  },
  rollout_authority: {
    state: 'CANARY',
    canary_percent: 10,
  },
  artifact: {
    status: 'READY',
    artifact_version: 'uefa_phase_coefficients_v1',
  },
  latest_evidence: {
    status: 'CANARY_MONITORING',
    gate: { eligible_for_full: false },
    report: {
      settled_paired: 72,
      minimum_settled_paired: 150,
      settled_canary: 12,
      minimum_settled_canary: 30,
      canary_duration_days: 8,
      minimum_canary_duration_days: 14,
    },
  },
  reason_codes: [],
}

test.beforeEach(async ({ page }) => {
  await page.route('**/api/leagues', route => route.fulfill({ json: [] }))
  await page.route('**/api/scrape/jobs?**', route => route.fulfill({ json: { items: [] } }))
  await page.route('**/api/matches/70001', route => route.fulfill({
    json: {
      id: 70001,
      home_team: 'Arsenal',
      away_team: 'Inter',
      match_date: '2027-03-10T03:00:00+07:00',
      league: 'Champions League',
      status: 'scheduled',
      predictions: [],
      prediction_readiness: null,
      domestic_cup_policy: null,
      uefa_phase_policy: uefaPolicy,
    },
  }))
  await page.route('**/api/standings**', route => route.fulfill({ json: [] }))
  await page.route('**/api/seasons**', route => route.fulfill({ json: {
    seasons: ['2026-2027'], current: '2026-2027',
  } }))
})

test('UEFA match detail exposes canary assignment and forward evidence progress', async ({ page }) => {
  await page.goto('/matches/70001')

  const card = page.getByTestId('uefa-phase-policy-card')
  await expect(card).toBeVisible()
  await expect(card).toContainText('UEFA phase rollout')
  await expect(card).toContainText('Canary diterapkan')
  await expect(card).toContainText('ucl · knockout phase · round of 16 · leg 2 · agregat 1-1')
  await expect(card).toContainText('CANARY · 10%')
  await expect(card).toContainText('Bucket 4.25 · batas 10%')
  await expect(card).toContainText('72/150 paired settled')
  await expect(card).toContainText('12/30 canary settled')
  await expect(card).toContainText('8/14 hari')

  const width = await page.evaluate(() => ({
    client: document.documentElement.clientWidth,
    scroll: document.documentElement.scrollWidth,
  }))
  expect(width.scroll).toBeLessThanOrEqual(width.client + 1)
})
