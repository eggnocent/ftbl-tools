export interface Competition {
  name: string
  id: string
  is_cup: boolean
  tier?: 'A' | 'B' | 'C'  // From backend, based on last season data
}

export interface CountryGroup {
  country: string
  competitions: Competition[]
}

export interface ContinentGroup {
  continent: string
  countries: CountryGroup[]
}

export interface TierCompetition extends Competition {
  tier: 'A' | 'B' | 'C'
}

export interface TierGroup {
  tier: 'A' | 'B' | 'C'
  label: string
  description: string
  competitions: TierCompetition[]
}

// Tier mapping — hardcoded league name → tier (exported for reuse in components)
export const TIER_MAPPING: Record<string, 'A' | 'B' | 'C'> = {
  // Tier A: WhoScored + xG + Player Stats (17 liga)
  'English Premier League': 'A',
  'La Liga': 'A',
  'Serie A': 'A',
  'Bundesliga': 'A',
  'Ligue 1': 'A',
  'Champions League': 'A',
  'Europa League': 'A',
  'UEFA Conference League': 'A',
  'FA Cup': 'A',
  'EFL Cup': 'A',
  'Coppa Italia': 'A',
  'Copa del Rey': 'A',
  'DFB-Pokal': 'A',
  'Coupe de France': 'A',
  'Portuguese Primeira Liga': 'A',
  'Belgian Pro League': 'A',
  'Dutch Eredivisie': 'A',

  // Tier B: TSDL xG + Sofascore stats (24 liga)
  'Eredivisie': 'B',
  'Belgian First Division A': 'B',
  'Greek Super League': 'B',
  'Swedish Allsvenskan': 'B',
  'Norwegian Eliteserien': 'B',
  'Polish Ekstraklasa': 'B',
  'Czech Liga': 'B',
  'Serbian Super Liga': 'B',
  'Romanian Liga 1': 'B',
  'Hungarian OTP Bank Liga': 'B',
  'Turkish Süper Lig': 'B',
  'Israeli Premier League': 'B',
  'Danish Superliga': 'B',
  'Austrian Bundesliga': 'B',
  'Croatian Prva HNL': 'B',
  'Ukrainian Premier League': 'B',
  'La Liga 2': 'B',
  'Serie B': 'B',
  '2. Bundesliga': 'B',
  'Ligue 2': 'B',
  'Scottish Premiership': 'B',
  'Scottish Championship': 'B',
  'Championship': 'B',
  'Allsvenskan': 'B',

  // Tier C: Sofascore stats only, no xG (12 liga)
  'Thai League': 'C',
  'Egyptian Premier League': 'C',
  'Indian Super League': 'C',
  'Liga 1': 'C',
  'Malaysia Super League': 'C',
  'Vietnam V-League': 'C',
  'Chinese Super League': 'C',
  'J-League 1': 'C',
  'K League 1': 'C',
  'Liga Argentina': 'C',
  'Brasileirão': 'C',
  'Campeonato Chileno': 'C',
}

export function getCompetitionTier(name: string): 'A' | 'B' | 'C' {
  return TIER_MAPPING[name] ?? 'C'
}

export const useLeagues = () => {
  const config = useRuntimeConfig()

  return useAsyncData<ContinentGroup[]>(
    'leagues',
    () => $fetch('/leagues', { baseURL: config.public.apiBase }),
    { server: false, default: () => [] }
  )
}

export const useLeaguesByTier = () => {
  const { data, pending, error, refresh } = useLeagues()

  const refreshLeagues = () => refresh()

  function apiTierOrFallback(comp: Competition): 'A' | 'B' | 'C' {
    return comp.tier === 'A' || comp.tier === 'B' || comp.tier === 'C'
      ? comp.tier
      : getCompetitionTier(comp.name)
  }

  const tierGroups = computed((): TierGroup[] => {
    const allComps = (data.value ?? []).flatMap(g =>
      g.countries.flatMap(c =>
        c.competitions.map(comp => ({
          ...comp,
          // Backend is the source of truth. The static mapping is only a
          // compatibility fallback for older API payloads without `tier`.
          tier: apiTierOrFallback(comp),
        }))
      )
    )

    const tiers: Record<'A' | 'B' | 'C', TierGroup> = {
      A: {
        tier: 'A',
        label: 'Tier A - Premium',
        description: 'Full xG data + Player stats (WhoScored)',
        competitions: allComps.filter(c => c.tier === 'A').sort((a, b) => a.name.localeCompare(b.name)),
      },
      B: {
        tier: 'B',
        label: 'Tier B - Standard',
        description: 'xG data + Sofascore stats',
        competitions: allComps.filter(c => c.tier === 'B').sort((a, b) => a.name.localeCompare(b.name)),
      },
      C: {
        tier: 'C',
        label: 'Tier C - Basic',
        description: 'Sofascore stats only',
        competitions: allComps.filter(c => c.tier === 'C').sort((a, b) => a.name.localeCompare(b.name)),
      },
    }

    return [tiers.A, tiers.B, tiers.C]
  })

  return { tierGroups, data, pending, error, refresh: refreshLeagues }
}

export const useFlatLeagues = () => {
  const { data } = useLeagues()
  const flat = computed(() =>
    (data.value ?? []).flatMap(g => g.countries.flatMap(c => c.competitions))
  )
  return flat
}
