export interface TaskStatus {
  status: 'processing' | 'done' | 'error'
  elapsed_seconds?: number
  result?: unknown
  error?: string
  match_id?: number
}

export const usePrediction = () => {
  const config = useRuntimeConfig()

  const taskId = ref<string | null>(null)
  const taskStatus = ref<TaskStatus | null>(null)
  const isLoading = ref(false)
  const streamLog = ref<string[]>([])
  const error = ref<string | null>(null)

  let pollInterval: ReturnType<typeof setInterval> | null = null
  let eventSource: EventSource | null = null

  const stopAll = () => {
    if (pollInterval) {
      clearInterval(pollInterval)
      pollInterval = null
    }
    if (eventSource) {
      eventSource.close()
      eventSource = null
    }
    isLoading.value = false
  }

  const startStream = (tid: string) => {
    streamLog.value = []
    const url = `${config.public.apiBase}/predict/task/${tid}/logs`
    eventSource = new EventSource(url)
    eventSource.onmessage = (e) => {
      if (e.data === '__DONE__') {
        eventSource?.close()
        return
      }
      streamLog.value.push(e.data)
    }
    eventSource.onerror = () => eventSource?.close()
  }

  const pollStatus = (tid: string, onDone?: (result: TaskStatus) => void) => {
    pollInterval = setInterval(async () => {
      try {
        const status = await $fetch<TaskStatus>(
          `/predict/task/${tid}`,
          { baseURL: config.public.apiBase }
        )
        taskStatus.value = status
        if (status.status === 'done' || status.status === 'error') {
          stopAll()
          onDone?.(status)
        }
      } catch {
        // lanjut polling
      }
    }, 10000)
  }

  const predict = async (
    matchId: number,
    onDone?: (result: TaskStatus) => void,
    season?: string | null,
  ) => {
    isLoading.value = true
    error.value = null
    taskStatus.value = null
    streamLog.value = []
    try {
      const res = await $fetch<{ task_id: string }>(
        `/predict/${matchId}`,
        {
          baseURL: config.public.apiBase,
          method: 'POST',
          query: season ? { season } : undefined,
        }
      )
      taskId.value = res.task_id
      startStream(res.task_id)
      pollStatus(res.task_id, onDone)
    } catch (e: unknown) {
      error.value = e instanceof Error ? e.message : 'Predict gagal'
      isLoading.value = false
    }
  }

  onUnmounted(() => stopAll())

  return { taskId, taskStatus, isLoading, streamLog, error, predict, stopAll }
}
