// 对话找商品：请求 / 响应类型，与后端 src/api/routes/result_chat.py 对应。

export interface ChatKeywordCondition {
  label: string
  /** 任一写法在商品自身的文本里命中即满足 */
  phrases: string[]
  /** 出现即不计入的写法 */
  exclude: string[]
}

export interface ChatSpecCondition {
  kind: 'memory' | 'storage'
  /** 以 GB 计 */
  value: number
}

/** 一段对话里当前生效的完整检索条件 */
export interface ChatConditions {
  task_name: string | null
  min_price: number | null
  max_price: number | null
  include_hidden: boolean
  /** 仅看在售商品；为 false 时后端不会返回该键 */
  only_available?: boolean
  keywords: ChatKeywordCondition[]
  specs: ChatSpecCondition[]
}

export interface ChatRequest {
  /** 本轮消息；为空表示只按条件重新查询（翻页、切换排序） */
  message: string
  conditions: ChatConditions
  page?: number
  limit?: number
  sort_by?: 'price' | 'crawl_time'
  sort_order?: 'asc' | 'desc'
}

/** 命中依据：哪条条件、来自商品记录的哪个字段、原文是什么 */
export interface ChatEvidence {
  condition: string
  field: string
  text: string
}

export interface ChatItem {
  item_id: string
  title: string
  link: string
  /** 商品图片，仅用于卡片展示 */
  image_url: string
  /** 抓取时记录的价格；无法解析时为 null */
  price: number | null
  price_display: string
  task_name: string
  result_filename: string
  crawl_time: string
  seller_nickname: string
  is_hidden: boolean
  hidden_reason: 'manual' | 'rule' | 'expired' | null
  /** 商品在闲鱼上的真实状态；抓取后未复核时为 unknown */
  listing_status?: 'active' | 'sold' | 'delisted' | 'unknown'
  /** AI / 关键词规则是否推荐过这件商品 */
  is_recommended?: boolean
  evidence: ChatEvidence[]
}

/** 本轮相对上一轮的条件变更 */
export interface ChatConditionDiff {
  op: 'add' | 'remove' | 'update'
  label: string
}

export interface ChatResponse {
  status: 'ok' | 'needs_clarification'
  clarification: string | null
  conditions: ChatConditions
  condition_labels: string[]
  /** 匹配总数；需要澄清时为 null */
  total_items: number | null
  page: number
  limit: number
  items: ChatItem[]
  /** 模型给出的一句中文总结；旧链路下为 null */
  assistant_note?: string | null
  /** 本轮相对上一轮的条件变更；旧链路下为空数组 */
  condition_diff?: ChatConditionDiff[]
}

export type ChatSortBy = 'price' | 'crawl_time'
export type ChatSortOrder = 'asc' | 'desc'

export type ChatStage =
  | 'interpreting'
  | 'searching'
  | 'relaxing'
  | 'analyzing_price'
  | 'retrying'

/** 流式接口推送的事件；result 的结构与 ChatResponse 相同 */
export type ChatStreamEvent =
  | { event: 'stage'; data: { stage: ChatStage } }
  | { event: 'thinking'; data: { text: string } }
  | { event: 'result'; data: ChatResponse }
  | { event: 'error'; data: { message: string; reason: string } }
