import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import * as chatApi from '@/api/chat'
import type {
  ChatConditionDiff,
  ChatConditions,
  ChatItem,
  ChatResponse,
  ChatSortBy,
  ChatSortOrder,
  ChatStage,
} from '@/types/chat.d'

const PAGE_SIZE = 20
const VIEW_MODE_STORAGE_KEY = 'chatSearch.viewMode'

/** 流式接口以 error 事件报告的失败 */
class StreamChatError extends Error {
  constructor(message: string, reason: string) {
    super(message)
    this.name = `StreamChatError:${reason}`
  }
}

export function defaultChatConditions(): ChatConditions {
  return {
    task_name: null,
    min_price: null,
    max_price: null,
    include_hidden: false,
    only_available: false,
    keywords: [],
    specs: [],
  }
}

export interface UserChatMessage {
  id: number
  role: 'user'
  text: string
}

export interface AssistantChatMessage {
  id: number
  role: 'assistant'
  status: 'ok' | 'needs_clarification' | 'error'
  /** 澄清问题或错误信息 */
  text: string
  conditionLabels: string[]
  totalItems: number | null
  items: ChatItem[]
  page: number
  // 出错时保留原文，方便重试
  retryText: string | null
  // 流式输出过程：是否还在等待、当前阶段、模型返回的思考过程及其耗时
  isStreaming?: boolean
  stage?: ChatStage | null
  thinking?: string
  thinkingSeconds?: number
  /** 模型给出的一句中文总结 */
  assistantNote?: string | null
  /** 本轮相对上一轮的条件变更 */
  conditionDiff?: ChatConditionDiff[]
}

export type ChatMessage = UserChatMessage | AssistantChatMessage

export type ChatSortOption = 'price_asc' | 'price_desc' | 'time_desc'

export type ConditionChipKind = 'task' | 'price' | 'spec' | 'keyword' | 'hidden' | 'available'

/** 一条可以直接从界面上移除的生效条件 */
export interface ConditionChip {
  id: string
  kind: ConditionChipKind
  label: string
  /** 移除时需要用到的定位信息 */
  payload: { label?: string; kind?: 'memory' | 'storage' }
}

const SORT_PARAMS: Record<ChatSortOption, [ChatSortBy, ChatSortOrder]> = {
  price_asc: ['price', 'asc'],
  price_desc: ['price', 'desc'],
  time_desc: ['crawl_time', 'desc'],
}

function readStoredViewMode(): 'grid' | 'list' {
  try {
    return localStorage.getItem(VIEW_MODE_STORAGE_KEY) === 'grid' ? 'grid' : 'list'
  } catch {
    return 'list'
  }
}

function formatPrice(value: number) {
  return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(2)))
}

function priceChipLabel(conditions: ChatConditions): string | null {
  const { min_price: min, max_price: max } = conditions
  if (min !== null && max !== null) return `${formatPrice(min)}–${formatPrice(max)} 元`
  if (max !== null) return `≤ ${formatPrice(max)} 元`
  if (min !== null) return `≥ ${formatPrice(min)} 元`
  return null
}

function buildConditionChips(conditions: ChatConditions): ConditionChip[] {
  const chips: ConditionChip[] = []
  if (conditions.task_name) {
    chips.push({ id: 'task', kind: 'task', label: conditions.task_name, payload: {} })
  }
  const price = priceChipLabel(conditions)
  if (price) {
    chips.push({ id: 'price', kind: 'price', label: price, payload: {} })
  }
  for (const spec of conditions.specs) {
    chips.push({
      id: `spec:${spec.kind}`,
      kind: 'spec',
      label: `${spec.kind === 'memory' ? '内存' : '硬盘'} ${formatPrice(spec.value)}GB`,
      payload: { kind: spec.kind },
    })
  }
  for (const keyword of conditions.keywords) {
    chips.push({
      id: `keyword:${keyword.label}`,
      kind: 'keyword',
      label: keyword.label,
      payload: { label: keyword.label },
    })
  }
  if (conditions.include_hidden) {
    chips.push({ id: 'hidden', kind: 'hidden', label: '包含隐藏商品', payload: {} })
  }
  if (conditions.only_available) {
    chips.push({ id: 'available', kind: 'available', label: '仅看在售', payload: {} })
  }
  return chips
}

/**
 * 对话找商品：页面内保存当前对话的条件，点「新对话」恢复默认范围。
 *
 * 每次请求都把上一轮已确认的条件发给后端；后端返回本轮完整条件与匹配结果。
 * 请求失败时不改动条件，只把错误显示在对话里，用户可以直接重试。
 */
export function useChatSearch() {
  const { t } = useI18n()
  const messages = ref<ChatMessage[]>([])
  const conditions = ref<ChatConditions>(defaultChatConditions())
  const isSending = ref(false)
  const isLoadingMore = ref(false)
  const sortOption = ref<ChatSortOption>('price_asc')
  const viewMode = ref<'grid' | 'list'>(readStoredViewMode())
  const scrollEl = ref<HTMLElement | null>(null)
  let nextId = 1

  watch(viewMode, (mode) => {
    try {
      localStorage.setItem(VIEW_MODE_STORAGE_KEY, mode)
    } catch {
      // 隐私模式下 localStorage 不可写，忽略即可
    }
  })

  // 当前条件即最近一条助手消息携带的条件（出错的回复也保留上一轮条件）。
  const conditionLabels = computed(() => {
    const lastReply = [...messages.value].reverse().find((message) => message.role === 'assistant')
    return lastReply?.role === 'assistant' ? lastReply.conditionLabels : []
  })

  const hasActiveConditions = computed(() => conditionLabels.value.length > 0)

  /** 当前生效条件拆成可单独移除的芯片。 */
  const activeConditionChips = computed(() => buildConditionChips(conditions.value))

  function sortParams() {
    const [sortBy, sortOrder] = SORT_PARAMS[sortOption.value]
    return { sort_by: sortBy, sort_order: sortOrder }
  }

  function scrollToBottom() {
    nextTick(() => {
      const el = scrollEl.value
      if (el) el.scrollTop = el.scrollHeight
    })
  }

  function lastOkReply(): AssistantChatMessage | null {
    const reply = [...messages.value].reverse().find(
      (message) => message.role === 'assistant' && message.status === 'ok',
    )
    return reply && reply.role === 'assistant' ? reply : null
  }

  function pushAssistant(partial: Partial<AssistantChatMessage> & Pick<AssistantChatMessage, 'status'>) {
    const message: AssistantChatMessage = {
      id: nextId++,
      role: 'assistant',
      text: '',
      conditionLabels: [],
      totalItems: null,
      items: [],
      page: 1,
      retryText: null,
      isStreaming: false,
      stage: null,
      thinking: '',
      thinkingSeconds: 0,
      assistantNote: null,
      conditionDiff: [],
      ...partial,
    }
    messages.value.push(message)
    // 返回数组里的响应式对象：后续翻页、切换排序时要直接改它，原始对象不会触发视图更新。
    return messages.value[messages.value.length - 1] as AssistantChatMessage
  }

  /**
   * 发送一轮消息。`echoUser=false` 用于重试：不再重复显示用户的那句话。
   *
   * 走流式接口：先显示进度和模型的思考过程，结果到达后再渲染商品卡片。
   */
  async function send(text: string, options: { echoUser?: boolean } = {}) {
    const content = text.trim()
    if (!content || isSending.value) return
    const echoUser = options.echoUser !== false
    isSending.value = true
    if (echoUser) {
      messages.value.push({ id: nextId++, role: 'user', text: content })
    }
    // 失败时要沿用发送前已确认的条件。
    const previousLabels = [...conditionLabels.value]
    const reply = pushAssistant({ status: 'ok', isStreaming: true, retryText: content })
    const startedAt = Date.now()
    let thinkingStartedAt = 0
    let thinkingEndedAt = 0
    scrollToBottom()

    try {
      await chatApi.streamChatMessage(
        {
          message: content,
          conditions: conditions.value,
          page: 1,
          limit: PAGE_SIZE,
          ...sortParams(),
        },
        (event) => {
          if (event.event === 'stage') {
            // 模型输出不完整会带着更大的预算重来，之前的思考过程作废。
            if (event.data.stage === 'retrying') {
              reply.thinking = ''
              thinkingStartedAt = 0
              thinkingEndedAt = 0
            }
            reply.stage = event.data.stage
          } else if (event.event === 'thinking') {
            if (!thinkingStartedAt) thinkingStartedAt = Date.now()
            reply.thinking = (reply.thinking || '') + event.data.text
            scrollToBottom()
          } else if (event.event === 'result') {
            applyResult(reply, event.data)
          } else if (event.event === 'error') {
            throw new StreamChatError(event.data.message, event.data.reason)
          }
        },
      )
      if (reply.isStreaming) {
        // 连接正常结束却没有结果，按失败处理，避免界面一直停在等待状态。
        throw new Error(t('chatSearch.requestFailed'))
      }
      thinkingEndedAt = Date.now()
    } catch (e) {
      thinkingEndedAt = Date.now()
      reply.isStreaming = false
      reply.status = 'error'
      reply.text = (e as Error).message || t('chatSearch.requestFailed')
      reply.conditionLabels = previousLabels
      reply.items = []
      reply.totalItems = null
      scrollToBottom()
    } finally {
      reply.isStreaming = false
      reply.stage = null
      if (thinkingStartedAt) {
        reply.thinkingSeconds = Math.max(1, Math.round((thinkingEndedAt - startedAt) / 1000))
      }
      isSending.value = false
      scrollToBottom()
    }
  }

  /** 把一次成功响应写进对话消息；成功后才更新条件，失败时保留上一轮条件。 */
  function applyResult(reply: AssistantChatMessage, data: ChatResponse) {
    conditions.value = data.conditions
    reply.conditionLabels = data.condition_labels
    reply.assistantNote = data.assistant_note ?? null
    reply.conditionDiff = data.condition_diff ?? []
    if (data.status === 'needs_clarification') {
      reply.status = 'needs_clarification'
      reply.text = data.clarification || t('chatSearch.needClarification')
      reply.totalItems = null
      reply.items = []
    } else {
      reply.status = 'ok'
      reply.totalItems = data.total_items
      reply.items = data.items
      reply.page = data.page
    }
    reply.isStreaming = false
    reply.stage = null
    scrollToBottom()
  }

  function retry(message: AssistantChatMessage) {
    if (message.retryText) send(message.retryText, { echoUser: false })
  }

  async function loadMore(message: AssistantChatMessage) {
    if (isLoadingMore.value || isSending.value) return
    isLoadingMore.value = true
    try {
      const data = await chatApi.sendChatMessage({
        message: '',
        conditions: conditions.value,
        page: message.page + 1,
        limit: PAGE_SIZE,
        ...sortParams(),
      })
      conditions.value = data.conditions
      if (data.status === 'ok') {
        const existing = new Set(message.items.map((item) => `${item.result_filename}:${item.item_id}`))
        message.items = [
          ...message.items,
          ...data.items.filter((item) => !existing.has(`${item.result_filename}:${item.item_id}`)),
        ]
        message.page = data.page
        message.totalItems = data.total_items
      }
    } catch (e) {
      pushAssistant({
        status: 'error',
        text: (e as Error).message || t('chatSearch.requestFailed'),
        conditionLabels: message.conditionLabels,
        retryText: null,
      })
    } finally {
      isLoadingMore.value = false
      scrollToBottom()
    }
  }

  function hasMore(message: AssistantChatMessage) {
    return message.status === 'ok' && (message.totalItems ?? 0) > message.items.length
  }

  async function applySort(option: ChatSortOption) {
    if (sortOption.value === option) return
    sortOption.value = option
    const reply = lastOkReply()
    if (!reply) return
    // 只按当前条件重新排序，不经过模型
    await loadFirstPageInto(reply)
  }

  async function loadFirstPageInto(message: AssistantChatMessage): Promise<boolean> {
    try {
      const data = await chatApi.sendChatMessage({
        message: '',
        conditions: conditions.value,
        page: 1,
        limit: PAGE_SIZE,
        ...sortParams(),
      })
      if (data.status === 'ok') {
        conditions.value = data.conditions
        message.items = data.items
        message.page = data.page
        message.totalItems = data.total_items
        message.conditionLabels = data.condition_labels
      }
      return true
    } catch (e) {
      pushAssistant({
        status: 'error',
        text: (e as Error).message || t('chatSearch.requestFailed'),
        conditionLabels: message.conditionLabels,
        retryText: null,
      })
      return false
    }
  }

  /** 新对话：清空消息，任务、预算、隐藏范围等条件全部恢复默认。 */
  function resetConversation() {
    if (isSending.value) return
    messages.value = []
    conditions.value = defaultChatConditions()
    loadInitialScope()
  }

  /**
   * 去掉一条生效条件后重新查询。
   *
   * 不经过模型：条件本来就已确认，直接按新条件查一次，把结果写回最近一条 ok 回复。
   */
  async function requeryWith(next: ChatConditions): Promise<void> {
    if (isSending.value || isLoadingMore.value) return
    const reply = lastOkReply()
    const previous = conditions.value
    // 先更新本地条件，芯片立刻消失；查询失败时再回滚。
    conditions.value = next
    isLoadingMore.value = true
    try {
      const data = await chatApi.sendChatMessage({
        message: '',
        conditions: next,
        page: 1,
        limit: PAGE_SIZE,
        ...sortParams(),
      })
      conditions.value = data.conditions
      if (reply && data.status === 'ok') {
        reply.items = data.items
        reply.page = data.page
        reply.totalItems = data.total_items
        reply.conditionLabels = data.condition_labels
        reply.assistantNote = data.assistant_note ?? null
        reply.conditionDiff = data.condition_diff ?? []
      }
    } catch (e) {
      conditions.value = previous
      pushAssistant({
        status: 'error',
        text: (e as Error).message || t('chatSearch.requestFailed'),
        conditionLabels: reply?.conditionLabels ?? [],
        retryText: null,
      })
    } finally {
      isLoadingMore.value = false
      scrollToBottom()
    }
  }

  function removeConditionChip(chip: ConditionChip): Promise<void> {
    const next: ChatConditions = {
      ...conditions.value,
      keywords: [...conditions.value.keywords],
      specs: [...conditions.value.specs],
    }
    switch (chip.kind) {
      case 'task':
        next.task_name = null
        break
      case 'price':
        next.min_price = null
        next.max_price = null
        break
      case 'spec':
        next.specs = next.specs.filter((spec) => spec.kind !== chip.payload.kind)
        break
      case 'keyword':
        next.keywords = next.keywords.filter((keyword) => keyword.label !== chip.payload.label)
        break
      case 'hidden':
        next.include_hidden = false
        break
      case 'available':
        next.only_available = false
        break
    }
    return requeryWith(next)
  }

  function clearAllConditions(): Promise<void> {
    return requeryWith(defaultChatConditions())
  }

  /** 进入页面先按默认范围（所有任务、不含隐藏）查一次，让用户看到起点。 */
  async function loadInitialScope() {
    const reply = pushAssistant({ status: 'ok', conditionLabels: [] })
    const ok = await loadFirstPageInto(reply)
    if (!ok) {
      messages.value = messages.value.filter((message) => message.id !== reply.id)
    }
  }

  onMounted(() => {
    loadInitialScope()
  })

  return {
    messages,
    conditions,
    conditionLabels,
    hasActiveConditions,
    activeConditionChips,
    isSending,
    isLoadingMore,
    sortOption,
    viewMode,
    scrollEl,
    send,
    retry,
    loadMore,
    hasMore,
    applySort,
    resetConversation,
    removeConditionChip,
    clearAllConditions,
  }
}
