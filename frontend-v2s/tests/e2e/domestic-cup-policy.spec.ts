import { expect, test } from '@playwright/test'

const policy = {
  applicable: true,
  decision_id: null,
  policy_version: 'domestic_cup_policy_v3',
  policy_checksum: 'checksum-test',
  status: 'SHADOW_BLOCKED',
  effective_arm: 'CONTROL',
  production_effect: 'NONE',
  used_for_final_prediction: false,
  input_scope: {
    match_competition: 'Carabao Cup',
    season_key: '2026-2027',
    mode: 'active',
    evidence_mode: 'FORWARD_PIT',
    home: {
      competition_key: 'League One',
      pyramid_level: 3,
      scope_source: 'PARENT_LEAGUE',
    },
    away: {
      competition_key: 'Championship',
      pyramid_level: 2,
      scope_source: 'PARENT_LEAGUE',
    },
  },
  match_state: {
    tie_state: 'SINGLE_LEG',
    venue_mode: 'HOME',
    resolution_status: 'READY',
    evidence_mode: 'FORWARD_PIT',
    round_code: 'ROUND_2',
    format_family: 'SINGLE_KNOCKOUT_TWO_LEG_SEMIS',
    format_resolution_status: 'READY',
    parent_resolution_status: 'READY',
    format_evidence_mode: 'FORWARD_PIT',
  },
  profile_selection: {
    status: 'SELECTED',
    level: 'GLOBAL',
    profile_key: 'GLOBAL',
  },
  reason_codes: [
    'NO_POLICY_DECISION_CAPTURED',
    'INSUFFICIENT_FORWARD_EVIDENCE',
  ],
  latest_evidence: {
    status: 'SHADOW_BLOCKED',
  },
  components: {
    strength: {
      authority: { state: 'SHADOW', canary_percent: 0 },
      evidence: { settled_snapshots: 28, minimum_settled: 100, eligible_for_canary: false },
    },
    match_state: {
      authority: { state: 'SHADOW', canary_percent: 0 },
      evidence: { settled_snapshots: 12, minimum_settled: 150, eligible_for_canary: false },
    },
    joint: {
      authority: { state: 'SHADOW', canary_percent: 0 },
      evidence: { settled_snapshots: 12, minimum_settled: 150, eligible_for_canary: false },
    },
  },
}

function matchPayload(domesticCupPolicy = policy) {
  return {
    id: 49185,
    home_team: 'Blackpool',
    away_team: 'Lincoln City',
    match_date: '2026-08-27T01:45:00+07:00',
    league: 'Carabao Cup',
    status: 'scheduled',
    predictions: [],
    prediction_readiness: null,
    domestic_cup_policy: domesticCupPolicy,
  }
}

test.beforeEach(async ({ page }) => {
  await page.route('**/api/leagues', route => route.fulfill({ json: [] }))
  await page.route('**/api/scrape/jobs?**', route => route.fulfill({ json: { items: [] } }))
  await page.route('**/api/matches/49185', route => route.fulfill({
    json: matchPayload(),
  }))
  await page.route('**/api/standings**', route => route.fulfill({ json: [] }))
  await page.route('**/api/seasons**', route => route.fulfill({ json: {
    seasons: ['2026-2027'],
    current: '2026-2027',
  } }))
})

test('match detail explains the cross-division cup policy without implying production effect', async ({ page }) => {
  await page.goto('/matches/49185')

  const card = page.getByTestId('domestic-cup-policy-card')
  await expect(card).toBeVisible()
  await expect(card).toContainText('Domestic cup policy')
  await expect(card).toContainText('Shadow · bukti belum cukup')
  await expect(card).toContainText('RULE ACTIVE')
  await expect(card).toContainText('POOLED FALLBACK')
  await expect(card).toContainText('Blackpool · League One · Divisi 3')
  await expect(card).toContainText('Lincoln City · Championship · Divisi 2')
  await expect(card).toContainText('Gap 1 tingkat divisi')
  await expect(card).toContainText('Control (legacy)')
  await expect(card).toContainText('Tidak mengubah output produksi')
  await expect(card).toContainText('28/100 settled')

  const width = await page.evaluate(() => ({
    client: document.documentElement.clientWidth,
    scroll: document.documentElement.scrollWidth,
  }))
  expect(width.scroll).toBeLessThanOrEqual(width.client + 1)
})

test('historical cup analysis is labelled as reconstructed diagnostic evidence', async ({ page }) => {
  const reconstructedPolicy = {
    ...policy,
    input_scope: { ...policy.input_scope, evidence_mode: 'RECONSTRUCTED' },
    match_state: {
      ...policy.match_state,
      evidence_mode: 'RECONSTRUCTED',
      format_evidence_mode: 'RECONSTRUCTED',
    },
    reason_codes: ['DOMESTIC_CUP_POLICY_RECONSTRUCTED_DIAGNOSTIC'],
  }
  await page.route('**/api/matches/49185', route => route.fulfill({
    json: matchPayload(reconstructedPolicy),
  }))

  await page.goto('/matches/49185')

  const card = page.getByTestId('domestic-cup-policy-card')
  await expect(card).toContainText('Data historis hanya untuk diagnosis')
  await expect(card).toContainText('Tidak mengubah output produksi')
})
