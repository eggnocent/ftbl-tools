export interface Competition {
  name: string
  id: string
  is_cup: boolean
}

export interface CountryGroup {
  country: string
  competitions: Competition[]
}

export interface ContinentGroup {
  continent: string
  countries: CountryGroup[]
}

export const useLeagues = () => {
  const config = useRuntimeConfig()

  return useAsyncData<ContinentGroup[]>(
    'leagues',
    () => $fetch('/leagues', { baseURL: config.public.apiBase }),
    { server: false, default: () => [] }
  )
}

export const useFlatLeagues = () => {
  const { data } = useLeagues()
  const flat = computed(() =>
    (data.value ?? []).flatMap(g => g.countries.flatMap(c => c.competitions))
  )
  return flat
}
