<script setup lang="ts">
import { computed, ref, useTemplateRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { LayoutGrid, List, MessageSquareText, RotateCcw, Send, X } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { useChatSearch } from '@/composables/useChatSearch'
import type {
  AssistantChatMessage,
  ChatMessage,
  ChatSortOption,
  ConditionChip,
  ConditionChipKind,
} from '@/composables/useChatSearch'
import ReasoningBlock from '@/components/chat/ReasoningBlock.vue'
import RecommendationCard from '@/components/chat/RecommendationCard.vue'

const { t } = useI18n()
const {
  messages,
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
} = useChatSearch()

const draft = ref('')

// 对话记录的滚动容器：内容变化后自动滚到底部。
const chatScroll = useTemplateRef<HTMLElement>('chatScroll')
watch(chatScroll, (el) => {
  scrollEl.value = el
})

const sortOptions = computed<{ value: ChatSortOption; label: string }[]>(() => [
  { value: 'price_asc', label: t('chatSearch.sort.priceAsc') },
  { value: 'price_desc', label: t('chatSearch.sort.priceDesc') },
  { value: 'time_desc', label: t('chatSearch.sort.newest') },
])

/** 进入页面时的默认结果不写进对话，避免一上来就是一条没有提问的回复。 */
const transcript = computed(() => {
  const firstUser = messages.value.findIndex((message) => message.role === 'user')
  if (firstUser === -1) {
    return messages.value.filter((message) => message.role === 'assistant' && message.status !== 'ok')
  }
  return messages.value.slice(firstUser)
})

function isSettledResult(message: ChatMessage): message is AssistantChatMessage {
  return message.role === 'assistant' && message.status === 'ok' && !message.isStreaming
}

/** 右侧货架始终展示最近一次已经查完的结果；新的一轮还在跑时先留着上一轮。 */
const resultReply = computed(() => {
  const reply = [...messages.value].reverse().find(isSettledResult)
  return reply ?? null
})

const shelfLoading = computed(() => {
  if (isSending.value && !resultReply.value) return true
  const reply = resultReply.value
  return !!reply && reply.totalItems === null && reply.items.length === 0
})

const shelfSummary = computed(() => {
  const reply = resultReply.value
  if (!reply || reply.totalItems === null) return t('chatSearch.shelf.loading')
  if (reply.totalItems === 0) return t('chatSearch.noMatch')
  return t('chatSearch.shelf.shown', { shown: reply.items.length, total: reply.totalItems })
})

const resultCount = computed(() => resultReply.value?.totalItems ?? 0)

/** 快捷追问按当前结果状态动态给出：0 条时给放宽入口，太多时给收窄入口。 */
const suggestions = computed(() => {
  const reply = resultReply.value
  if (!reply || reply.totalItems === null) {
    return [
      t('chatSearch.examples.budget'),
      t('chatSearch.examples.memory'),
      t('chatSearch.examples.hidden'),
    ]
  }
  if (reply.totalItems === 0) {
    return [
      t('chatSearch.examples.clearPrice'),
      t('chatSearch.examples.hidden'),
      t('chatSearch.examples.clearAll'),
    ]
  }
  if (reply.totalItems > 20) {
    return [
      t('chatSearch.examples.onlyAvailable'),
      t('chatSearch.examples.memory'),
      t('chatSearch.examples.newest'),
    ]
  }
  return [
    t('chatSearch.examples.budget'),
    t('chatSearch.examples.memory'),
    t('chatSearch.examples.hidden'),
  ]
})

// ── 移动端 Tab ──────────────────────────────────────────────────────────

type MobileTab = 'chat' | 'results'
const mobileTab = ref<MobileTab>('chat')
const pendingResultCount = ref<number | null>(null)

watch(
  () => resultReply.value?.id,
  (id, previousId) => {
    if (id === undefined || id === previousId) return
    // 新一轮结果到了：停在对话页时用悬浮条提示，不强行跳走。
    pendingResultCount.value = resultReply.value?.totalItems ?? null
  },
)

function showResults() {
  mobileTab.value = 'results'
  pendingResultCount.value = null
}

function submit() {
  const text = draft.value
  if (!text.trim() || isSending.value) return
  draft.value = ''
  send(text)
}

// Enter 发送，Shift+Enter 换行；输入法组合期间不触发发送。
function onKeydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey) return
  if (event.isComposing) return
  event.preventDefault()
  submit()
}

function stageText(stage: AssistantChatMessage['stage']) {
  if (stage === 'searching') return t('chatSearch.stage.searching')
  if (stage === 'relaxing') return t('chatSearch.stage.relaxing')
  if (stage === 'analyzing_price') return t('chatSearch.stage.analyzingPrice')
  if (stage === 'retrying') return t('chatSearch.stage.retrying')
  return t('chatSearch.stage.interpreting')
}

function replySummary(message: AssistantChatMessage) {
  if (message.status === 'ok') {
    return message.totalItems === 0
      ? t('chatSearch.noMatch')
      : t('chatSearch.matchCount', { count: message.totalItems ?? 0 })
  }
  return message.text
}

const CHIP_TONE: Record<ConditionChipKind, string> = {
  task: 'border-slate-200 bg-slate-100 text-slate-700',
  price: 'border-emerald-200 bg-emerald-50 text-emerald-700',
  spec: 'border-primary/20 bg-primary/10 text-primary',
  keyword: 'border-primary/20 bg-primary/10 text-primary',
  hidden: 'border-amber-200 bg-amber-50 text-amber-700',
  available: 'border-amber-200 bg-amber-50 text-amber-700',
}

const DIFF_TONE: Record<'add' | 'update' | 'remove', string> = {
  add: 'border-emerald-200 bg-emerald-50 text-emerald-700',
  update: 'border-sky-200 bg-sky-50 text-sky-700',
  remove: 'border-slate-200 bg-slate-100 text-slate-500',
}

const DIFF_SYMBOL: Record<'add' | 'update' | 'remove', string> = {
  add: '+',
  update: '~',
  remove: '-',
}

function onRemoveChip(chip: ConditionChip) {
  removeConditionChip(chip)
}
</script>

<template>
  <div class="flex h-[calc(100dvh-6rem)] min-h-[36rem] flex-col md:h-[calc(100dvh-8rem)]">
    <div class="mb-3 flex items-center justify-between gap-3">
      <div class="min-w-0">
        <h1 class="flex items-center gap-2 text-lg font-semibold tracking-tight text-slate-900">
          <MessageSquareText class="h-5 w-5 text-primary" />
          {{ t('chatSearch.title') }}
        </h1>
        <p class="mt-0.5 truncate text-xs text-slate-500">{{ t('chatSearch.subtitle') }}</p>
      </div>
      <Button variant="outline" size="sm" class="shrink-0 bg-white/80" :disabled="isSending" @click="resetConversation">
        <RotateCcw class="mr-2 h-3.5 w-3.5" />
        {{ t('chatSearch.newConversation') }}
      </Button>
    </div>

    <!-- 移动端：对话 / 结果两段式切换，不再上下硬分屏 -->
    <div class="mb-2 grid grid-cols-2 gap-1 rounded-xl bg-slate-100 p-1 lg:hidden" role="tablist">
      <button
        type="button"
        role="tab"
        class="rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
        :class="mobileTab === 'chat' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'"
        :aria-selected="mobileTab === 'chat'"
        @click="mobileTab = 'chat'"
      >
        {{ t('chatSearch.tabChat') }}
      </button>
      <button
        type="button"
        role="tab"
        class="rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
        :class="mobileTab === 'results' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'"
        :aria-selected="mobileTab === 'results'"
        @click="showResults"
      >
        {{ t('chatSearch.tabResults', { count: resultCount }) }}
      </button>
    </div>

    <div class="grid min-h-0 flex-1 grid-cols-1 gap-3 lg:grid-cols-[minmax(21rem,25rem)_minmax(0,1fr)] lg:gap-4">
      <!-- 对话 -->
      <section
        class="flex min-h-0 flex-col overflow-hidden rounded-2xl border border-slate-200/70 bg-white/75 shadow-sm backdrop-blur-md"
        :class="mobileTab === 'chat' ? '' : 'hidden lg:flex'"
      >
        <div ref="chatScroll" class="min-h-0 flex-1 overflow-y-auto px-4 py-4" role="log" aria-live="polite">
          <div v-if="!transcript.length" class="flex h-full flex-col justify-center">
            <div class="mx-auto flex h-11 w-11 items-center justify-center rounded-2xl bg-primary/10 text-primary">
              <MessageSquareText class="h-5 w-5" />
            </div>
            <h2 class="mt-4 text-center text-base font-semibold text-slate-900">{{ t('chatSearch.welcome.title') }}</h2>
            <p class="mx-auto mt-1.5 max-w-[16rem] text-center text-sm leading-relaxed text-slate-500">
              {{ t('chatSearch.welcome.body') }}
            </p>
            <div class="mt-5 grid gap-2">
              <button
                v-for="example in suggestions"
                :key="example"
                type="button"
                class="rounded-xl border border-slate-200/80 bg-white px-3 py-2.5 text-left text-sm text-slate-700 transition-colors hover:border-primary/40 hover:text-primary disabled:opacity-60"
                :disabled="isSending"
                @click="send(example)"
              >
                {{ example }}
              </button>
            </div>
          </div>

          <div v-else class="space-y-4">
            <template v-for="message in transcript" :key="message.id">
              <div v-if="message.role === 'user'" class="flex justify-end">
                <p class="max-w-[85%] rounded-2xl rounded-br-md bg-primary px-3.5 py-2 text-sm leading-relaxed text-white">
                  {{ message.text }}
                </p>
              </div>

              <div v-else class="max-w-[95%]">
                <p v-if="message.status === 'needs_clarification'" class="rounded-2xl rounded-bl-md bg-amber-50 px-3.5 py-2.5 text-sm leading-relaxed text-amber-800">
                  {{ message.text }}
                </p>

                <div v-else-if="message.status === 'error'" class="space-y-2">
                  <p class="app-alert-error !my-0" role="alert">{{ message.text }}</p>
                  <Button v-if="message.retryText" variant="outline" size="sm" :disabled="isSending" @click="retry(message)">
                    {{ t('chatSearch.retry') }}
                  </Button>
                </div>

                <div v-else class="space-y-2">
                  <ReasoningBlock
                    v-if="message.thinking || (message.isStreaming && message.stage !== 'searching')"
                    :text="message.thinking || ''"
                    :streaming="message.isStreaming === true && message.stage !== 'searching'"
                    :seconds="message.thinkingSeconds"
                  />
                  <p v-if="message.isStreaming" class="text-sm text-slate-500">
                    {{ stageText(message.stage) }}
                  </p>
                  <template v-else>
                    <p v-if="message.assistantNote" class="text-sm leading-relaxed text-slate-700">
                      {{ message.assistantNote }}
                    </p>
                    <p class="text-sm font-medium text-slate-800">{{ replySummary(message) }}</p>
                    <div v-if="message.conditionDiff?.length" class="flex flex-wrap gap-1">
                      <span
                        v-for="(diff, index) in message.conditionDiff"
                        :key="`${diff.op}-${diff.label}-${index}`"
                        class="rounded-full border px-2 py-0.5 text-[11px]"
                        :class="DIFF_TONE[diff.op]"
                      >
                        {{ DIFF_SYMBOL[diff.op] }} {{ diff.label }}
                      </span>
                    </div>
                    <p v-if="message.totalItems === 0" class="text-xs leading-relaxed text-slate-500">
                      {{ t('chatSearch.noMatchHint') }}
                    </p>
                  </template>
                </div>
              </div>
            </template>
          </div>
        </div>

        <div class="border-t border-slate-200/70 bg-white/90 p-3">
          <button
            v-if="pendingResultCount !== null && mobileTab === 'chat'"
            type="button"
            class="mb-2 flex w-full items-center justify-between rounded-xl border border-primary/20 bg-primary/5 px-3 py-2 text-xs text-primary lg:hidden"
            @click="showResults"
          >
            <span>{{ t('chatSearch.newResultsBanner', { count: pendingResultCount }) }}</span>
            <span aria-hidden="true">→</span>
          </button>

          <div v-if="transcript.length" class="mb-2 flex gap-1.5 overflow-x-auto">
            <button
              v-for="example in suggestions"
              :key="example"
              type="button"
              class="shrink-0 rounded-full border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs text-slate-600 transition-colors hover:border-primary/40 hover:text-primary disabled:opacity-60"
              :disabled="isSending"
              @click="send(example)"
            >
              {{ example }}
            </button>
          </div>
          <form class="rounded-xl border border-slate-200 bg-white p-1.5 shadow-sm" @submit.prevent="submit">
            <Textarea
              v-model="draft"
              rows="1"
              class="min-h-10 resize-none border-0 bg-transparent px-2 py-1.5 shadow-none focus-visible:ring-0 focus-visible:ring-offset-0"
              :placeholder="t('chatSearch.inputPlaceholder')"
              :disabled="isSending"
              @keydown="onKeydown"
            />
            <div class="flex items-center justify-between gap-2 px-1 pb-0.5">
              <p class="text-[11px] text-slate-400">{{ t('chatSearch.inputHint') }}</p>
              <Button type="submit" size="sm" class="h-8 rounded-lg px-3" :disabled="isSending || !draft.trim()">
                <Send class="mr-1.5 h-3.5 w-3.5" />
                {{ t('chatSearch.send') }}
              </Button>
            </div>
          </form>
        </div>
      </section>

      <!-- 结果货架：商品卡片不塞进对话气泡 -->
      <section
        class="flex min-h-0 flex-col overflow-hidden rounded-2xl border border-slate-200/70 bg-white/80 shadow-sm backdrop-blur-md"
        :class="mobileTab === 'results' ? '' : 'hidden lg:flex'"
        :aria-label="t('chatSearch.shelf.title')"
      >
        <header class="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200/70 px-4 py-3">
          <div class="min-w-0">
            <h2 class="text-sm font-semibold text-slate-900">{{ t('chatSearch.shelf.title') }}</h2>
            <p class="mt-0.5 text-xs text-slate-500">{{ shelfSummary }}</p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <div class="inline-flex rounded-lg bg-slate-100 p-0.5" role="group" :aria-label="t('chatSearch.viewMode.label')">
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium transition-colors"
                :class="viewMode === 'grid' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
                :aria-pressed="viewMode === 'grid'"
                :title="t('chatSearch.viewGrid')"
                @click="viewMode = 'grid'"
              >
                <LayoutGrid class="h-3.5 w-3.5" aria-hidden="true" />
                <span class="hidden sm:inline">{{ t('chatSearch.viewGrid') }}</span>
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium transition-colors"
                :class="viewMode === 'list' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
                :aria-pressed="viewMode === 'list'"
                :title="t('chatSearch.viewList')"
                @click="viewMode = 'list'"
              >
                <List class="h-3.5 w-3.5" aria-hidden="true" />
                <span class="hidden sm:inline">{{ t('chatSearch.viewList') }}</span>
              </button>
            </div>

            <div class="inline-flex max-w-full flex-wrap rounded-lg bg-slate-100 p-0.5" role="group" :aria-label="t('chatSearch.sort.label')">
              <button
                v-for="option in sortOptions"
                :key="option.value"
                type="button"
                class="rounded-md px-2.5 py-1 text-xs font-medium transition-colors disabled:opacity-50"
                :class="sortOption === option.value ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
                :aria-pressed="sortOption === option.value"
                :disabled="isSending || !resultReply"
                @click="applySort(option.value)"
              >
                {{ option.label }}
              </button>
            </div>
          </div>
        </header>

        <div class="flex flex-wrap items-center gap-1.5 border-b border-slate-200/60 px-4 py-2.5" :aria-label="t('chatSearch.currentConditions')">
          <span class="mr-1 text-xs text-slate-400">{{ t('chatSearch.currentConditions') }}</span>
          <template v-if="activeConditionChips.length">
            <span
              v-for="chip in activeConditionChips"
              :key="chip.id"
              class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium"
              :class="CHIP_TONE[chip.kind]"
            >
              {{ chip.label }}
              <button
                type="button"
                class="rounded-full p-0.5 transition-colors hover:bg-black/5 disabled:opacity-50"
                :disabled="isSending || isLoadingMore"
                :aria-label="t('chatSearch.removeCondition', { label: chip.label })"
                :title="t('chatSearch.removeCondition', { label: chip.label })"
                @click="onRemoveChip(chip)"
              >
                <X class="h-3 w-3" aria-hidden="true" />
              </button>
            </span>
            <button
              type="button"
              class="ml-1 text-xs text-slate-500 underline-offset-2 transition-colors hover:text-primary hover:underline disabled:opacity-50"
              :disabled="isSending || isLoadingMore"
              @click="clearAllConditions"
            >
              {{ t('chatSearch.clearConditions') }}
            </button>
          </template>
          <span v-else class="text-xs text-slate-500">{{ t('chatSearch.defaultScope') }}</span>
        </div>

        <p v-if="isSending && resultReply" class="border-b border-primary/10 bg-primary/5 px-4 py-2 text-xs text-primary">
          {{ t('chatSearch.shelf.searching') }}
        </p>

        <div class="min-h-0 flex-1 overflow-y-auto px-3 py-3">
          <div v-if="shelfLoading" class="space-y-2" aria-hidden="true">
            <div v-for="n in 4" :key="n" class="flex gap-3 rounded-2xl border border-slate-200/70 bg-white p-2.5">
              <div class="h-[5.5rem] w-[5.5rem] animate-pulse rounded-xl bg-slate-100" />
              <div class="flex-1 space-y-2 py-1">
                <div class="h-3.5 w-4/5 animate-pulse rounded bg-slate-100" />
                <div class="h-3.5 w-1/4 animate-pulse rounded bg-slate-100" />
                <div class="h-3 w-1/2 animate-pulse rounded bg-slate-100" />
              </div>
            </div>
          </div>

          <div v-else-if="resultReply && resultReply.totalItems === 0" class="flex h-full min-h-40 flex-col items-center justify-center px-6 text-center">
            <p class="text-sm font-medium text-slate-700">{{ t('chatSearch.noMatch') }}</p>
            <p class="mt-1 max-w-xs text-xs leading-relaxed text-slate-500">{{ t('chatSearch.noMatchHint') }}</p>
          </div>

          <div v-else-if="!resultReply" class="flex h-full min-h-40 items-center justify-center px-6 text-center text-sm text-slate-500">
            {{ t('chatSearch.emptyHint') }}
          </div>

          <template v-else>
            <ul
              :class="[
                viewMode === 'grid' ? 'grid grid-cols-1 gap-2.5 xl:grid-cols-2' : 'space-y-2',
                isSending ? 'opacity-60' : '',
              ]"
            >
              <li v-for="item in resultReply.items" :key="`${item.result_filename}:${item.item_id}`">
                <RecommendationCard :item="item" :layout="viewMode" />
              </li>
            </ul>
            <Button
              v-if="hasMore(resultReply)"
              variant="outline"
              size="sm"
              class="mt-3 w-full bg-white"
              :disabled="isLoadingMore || isSending"
              @click="loadMore(resultReply)"
            >
              {{ isLoadingMore ? t('chatSearch.loading') : t('chatSearch.loadMore') }}
            </Button>
          </template>
        </div>
      </section>
    </div>
  </div>
</template>
