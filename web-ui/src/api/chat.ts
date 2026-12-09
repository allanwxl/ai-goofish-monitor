import { extractErrorMessage, http } from '@/lib/http'
import { useAuth } from '@/composables/useAuth'
import type { ChatRequest, ChatResponse, ChatStreamEvent } from '@/types/chat.d'

export async function sendChatMessage(payload: ChatRequest): Promise<ChatResponse> {
  return await http('/api/results/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

/**
 * 调用流式接口，按到达顺序把事件交给 onEvent。
 *
 * 浏览器自带的 EventSource 只能发 GET，带不了消息和条件，所以这里用 fetch
 * 逐块读取响应并自行解析 SSE 文本。
 */
export async function streamChatMessage(
  payload: ChatRequest,
  onEvent: (event: ChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const { logout } = useAuth()
  const response = await fetch('/api/results/chat/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify(payload),
    signal,
  })

  if (response.status === 401) {
    logout()
    throw new Error('Unauthorized')
  }
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}))
    throw new Error(extractErrorMessage(errorData, response.status))
  }
  if (!response.body) {
    throw new Error('Streaming is not supported by this browser.')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  // 一个事件以空行结尾；data 可能被拆成多行，遇到空行才整体解析。
  const flush = (block: string) => {
    let name = ''
    const data: string[] = []
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) {
        name = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        data.push(line.slice(5).trimStart())
      }
    }
    if (!name) return
    let parsed: unknown = null
    try {
      parsed = data.length ? JSON.parse(data.join('\n')) : null
    } catch {
      return
    }
    onEvent({ event: name, data: parsed } as ChatStreamEvent)
  }

  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let boundary = buffer.indexOf('\n\n')
    while (boundary !== -1) {
      flush(buffer.slice(0, boundary))
      buffer = buffer.slice(boundary + 2)
      boundary = buffer.indexOf('\n\n')
    }
  }
  buffer += decoder.decode()
  if (buffer.trim()) flush(buffer)
}
