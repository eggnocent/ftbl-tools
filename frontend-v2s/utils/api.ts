export const useApi = () => {
  const config = useRuntimeConfig()
  return <T = unknown>(path: string, opts: Parameters<typeof $fetch>[1] = {}) =>
    $fetch<T>(path, { baseURL: config.public.apiBase, ...opts })
}
