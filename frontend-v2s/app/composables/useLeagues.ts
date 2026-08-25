export interface Competition {
  name: string
  id: string
  is_cup: boolean
  tier: 'A' | 'B' | 'C'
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

export const useLeagues = () => {
  const config = useRuntimeConfig()

  return useAsyncData<ContinentGroup[]>(
    'leagues',
    () => $fetch<ContinentGroup[]>('/leagues' as string, { baseURL: config.public.apiBase }),
    { server: false, default: () => [] }
  )
}

export const useLeaguesByTier = () => {
  const { data, pending, error, refresh } = useLeagues()

  const refreshLeagues = () => refresh()

  const tierGroups = computed((): TierGroup[] => {
    const allComps = (data.value ?? []).flatMap(g =>
      g.countries.flatMap(c =>
        c.competitions.map(comp => ({
          ...comp,
          tier: comp.tier,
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
