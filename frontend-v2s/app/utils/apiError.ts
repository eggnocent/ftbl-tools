export interface StructuredApiError {
  code: string
  message: string
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null
    ? value as Record<string, unknown>
    : null
}

export function readApiError(
  error: unknown,
  fallbackMessage = 'Request gagal',
): StructuredApiError {
  const root = asRecord(error)
  const response = asRecord(root?.response)
  const data = asRecord(root?.data) ?? asRecord(response?._data)
  const detail = data?.detail

  if (typeof detail === 'string' && detail.trim()) {
    return { code: 'REQUEST_FAILED', message: detail }
  }

  const structured = asRecord(detail)
  if (structured) {
    return {
      code: typeof structured.code === 'string' ? structured.code : 'REQUEST_FAILED',
      message: typeof structured.message === 'string'
        ? structured.message
        : fallbackMessage,
    }
  }

  return {
    code: 'REQUEST_FAILED',
    message: root instanceof Error && root.message ? root.message : fallbackMessage,
  }
}
