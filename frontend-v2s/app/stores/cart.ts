import { defineStore } from 'pinia'

export interface CartItem {
  id: number
  home_team: string
  away_team: string
  league: string
  match_date: string
  status: string
}

export interface QueueItem {
  match_id: number
  status: 'pending' | 'processing' | 'done' | 'error'
  queued_at?: string
  started_at?: string
  done_at?: string
  error?: string
  /** Generated after the prematch boundary; never an executable betting pick. */
  analysis_only?: boolean
  temporal_status?: string
}

export interface QueueState {
  is_running: boolean
  items: QueueItem[]
}

export const useCartStore = defineStore('cart', () => {
  const config = useRuntimeConfig()

  const items = ref<CartItem[]>([])
  const isGenerating = ref(false)
  const queue = ref<QueueState | null>(null)
  const error = ref<string | null>(null)

  let pollInterval: ReturnType<typeof setInterval> | null = null

  // Computed
  const count = computed(() => items.value.length)

  const ids = computed(() => new Set(items.value.map(i => i.id)))

  const doneCount = computed(() =>
    queue.value?.items.filter(i => i.status === 'done').length ?? 0
  )

  const progress = computed(() => ({
    done: doneCount.value,
    total: queue.value?.items.length ?? items.value.length,
  }))

  // Actions
  const isInCart = (id: number): boolean => ids.value.has(id)

  const toggle = (match: CartItem) => {
    if (isInCart(match.id)) {
      remove(match.id)
    } else {
      items.value.push(match)
    }
  }

  const remove = (id: number) => {
    items.value = items.value.filter(i => i.id !== id)
  }

  const clear = () => {
    items.value = []
    queue.value = null
    error.value = null
    stopPolling()
    isGenerating.value = false
  }

  const stopPolling = () => {
    if (pollInterval) {
      clearInterval(pollInterval)
      pollInterval = null
    }
  }

  const generate = async () => {
    if (!items.value.length || isGenerating.value) return
    isGenerating.value = true
    queue.value = null
    error.value = null

    try {
      await $fetch('/queue/enqueue', {
        baseURL: config.public.apiBase,
        method: 'POST',
        body: { match_ids: items.value.map(i => i.id) },
      })
    } catch (cause: unknown) {
      error.value = cause instanceof Error ? cause.message : 'Gagal memulai prediction queue'
      isGenerating.value = false
      return
    }

    pollInterval = setInterval(async () => {
      try {
        const status = await $fetch<QueueState>('/queue/status', {
          baseURL: config.public.apiBase,
        })
        queue.value = status
        if (!status.is_running) {
          stopPolling()
          isGenerating.value = false
        }
      } catch {
        // lanjut polling
      }
    }, 3000)
  }

  return {
    items,
    isGenerating,
    queue,
    error,
    count,
    ids,
    doneCount,
    progress,
    isInCart,
    toggle,
    remove,
    clear,
    generate,
    stopPolling,
  }
})
