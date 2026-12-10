<script setup lang="ts">
import { computed, ref, useTemplateRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { MessageSquareText, RotateCcw, Send } from 'lucide-vue-next'
import Badge from '@/components/ui/badge/Badge.vue'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { useChatSearch } from '@/composables/useChatSearch'
import type { AssistantChatMessage, ChatMessage, ChatSortOption } from '@/composables/useChatSearch'
import ReasoningBlock from '@/components/chat/ReasoningBlock.vue'
import RecommendationCard from '@/components/chat/RecommendationCard.vue'

const { t } = useI18n()
const {
  messages,
  conditionLabels,
  hasActiveConditions,
  isSending,
  isLoadingMore,
  sortOption,
  scrollEl,
  send,
  retry,
  loadMore,
  hasMore,
  applySort,
  resetConversation,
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

const suggestions = computed(() => [
  t('chatSearch.examples.budget'),
  t('chatSearch.examples.memory'),
  t('chatSearch.examples.hidden'),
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
  if (stage === 'retrying') return t('chatSearch.stage.retrying')
  return t('chatSearch.stage.interpreting')
}

function replySummary(message: AssistantChatMessage) {
  if (message.status === 'ok') {
    return message.totalItems === 0 ? t('chatSearch.noMatch') : t('chatSearch.matchCount', { count: message.totalItems ?? 0 })
  }
  return message.text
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

    <div class="grid min-h-0 flex-1 grid-rows-[minmax(15rem,0.9fr)_minmax(0,1.2fr)] gap-3 lg:grid-cols-[minmax(20rem,23.5rem)_minmax(0,1fr)] lg:grid-rows-1 lg:gap-4">
      <!-- 对话 -->
      <section class="flex min-h-0 flex-col overflow-hidden rounded-2xl border border-slate-200/70 bg-white/75 shadow-sm backdrop-blur-md">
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
                    <p class="text-sm font-medium text-slate-800">{{ replySummary(message) }}</p>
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
        :aria-label="t('chatSearch.shelf.title')"
      >
        <header class="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200/70 px-4 py-3">
          <div class="min-w-0">
            <h2 class="text-sm font-semibold text-slate-900">{{ t('chatSearch.shelf.title') }}</h2>
            <p class="mt-0.5 text-xs text-slate-500">{{ shelfSummary }}</p>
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
        </header>

        <div class="flex flex-wrap items-center gap-1.5 border-b border-slate-200/60 px-4 py-2.5" :aria-label="t('chatSearch.currentConditions')">
          <span class="mr-1 text-xs text-slate-400">{{ t('chatSearch.currentConditions') }}</span>
          <template v-if="hasActiveConditions">
            <Badge
              v-for="label in conditionLabels"
              :key="label"
              variant="secondary"
              class="bg-primary/10 font-medium text-primary"
            >
              {{ label }}
            </Badge>
          </template>
          <span v-else class="text-xs text-slate-500">{{ t('chatSearch.defaultScope') }}</span>
        </div>

        <p v-if="isSending && resultReply" class="border-b border-primary/10 bg-primary/5 px-4 py-2 text-xs text-primary">
          {{ t('chatSearch.shelf.searching') }}
        </p>

        <div class="min-h-0 flex-1 overflow-y-auto px-3 py-3">
          <div v-if="shelfLoading" class="space-y-2" aria-hidden="true">
            <div v-for="n in 4" :key="n" class="flex gap-3 rounded-2xl border border-slate-200/70 bg-white p-2.5">
              <div class="h-[4.75rem] w-[4.75rem] animate-pulse rounded-xl bg-slate-100" />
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
            <ul class="space-y-2" :class="isSending ? 'opacity-60' : ''">
              <li v-for="item in resultReply.items" :key="`${item.result_filename}:${item.item_id}`">
                <RecommendationCard :item="item" />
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
