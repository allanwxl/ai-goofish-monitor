<script setup lang="ts">
import { computed, ref, useTemplateRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { MessageSquareText, RotateCcw, Send } from 'lucide-vue-next'
import Badge from '@/components/ui/badge/Badge.vue'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { useChatSearch } from '@/composables/useChatSearch'
import type { AssistantChatMessage, ChatSortOption } from '@/composables/useChatSearch'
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
  <div class="flex h-[calc(100vh-6rem)] min-h-[560px] flex-col">
    <div class="mb-4 flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 class="flex items-center gap-2 text-2xl font-bold text-gray-800">
          <MessageSquareText class="h-6 w-6 text-primary" />
          {{ t('chatSearch.title') }}
        </h1>
        <p class="mt-1 text-sm text-slate-500">{{ t('chatSearch.subtitle') }}</p>
      </div>
      <div class="flex items-center gap-2">
        <label class="sr-only" for="chat-sort">{{ t('chatSearch.sort.label') }}</label>
        <select
          id="chat-sort"
          v-model="sortOption"
          class="h-9 rounded-md border border-slate-200 bg-white px-3 text-sm text-slate-700 focus:outline-none focus:ring-2 focus:ring-primary/20"
          @change="applySort(sortOption)"
        >
          <option v-for="option in sortOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
        </select>
        <Button variant="outline" size="sm" :disabled="isSending" @click="resetConversation">
          <RotateCcw class="mr-2 h-4 w-4" />
          {{ t('chatSearch.newConversation') }}
        </Button>
      </div>
    </div>

    <!-- 当前条件 -->
    <section
      class="mb-4 rounded-xl border border-slate-200/70 bg-white/70 px-4 py-3"
      :aria-label="t('chatSearch.currentConditions')"
    >
      <p class="text-xs font-bold uppercase tracking-wider text-slate-400">{{ t('chatSearch.currentConditions') }}</p>
      <div class="mt-2 flex flex-wrap gap-2">
        <template v-if="hasActiveConditions">
          <Badge
            v-for="label in conditionLabels"
            :key="label"
            variant="secondary"
            class="bg-primary/10 text-primary"
          >
            {{ label }}
          </Badge>
        </template>
        <span v-else class="text-sm text-slate-500">{{ t('chatSearch.defaultScope') }}</span>
      </div>
    </section>

    <!-- 对话记录 -->
    <div
      ref="chatScroll"
      class="flex-grow space-y-5 overflow-y-auto rounded-xl border border-slate-200/60 bg-white/50 p-4"
    >
      <template v-for="message in messages" :key="message.id">
        <div v-if="message.role === 'user'" class="flex justify-end">
          <p class="max-w-[80%] rounded-2xl rounded-br-sm bg-primary px-4 py-2 text-sm text-white">
            {{ message.text }}
          </p>
        </div>

        <div v-else class="max-w-[95%] rounded-2xl rounded-bl-sm border border-slate-200/70 bg-white px-4 py-3 shadow-sm">
          <!-- 需要澄清 -->
          <p v-if="message.status === 'needs_clarification'" class="text-sm text-amber-700">
            {{ message.text }}
          </p>

          <!-- 请求失败 -->
          <div v-else-if="message.status === 'error'" class="flex flex-wrap items-center gap-3">
            <p class="app-alert-error flex-grow !mt-0 !mb-0" role="alert">{{ message.text }}</p>
            <Button v-if="message.retryText" variant="outline" size="sm" :disabled="isSending" @click="retry(message)">
              {{ t('chatSearch.retry') }}
            </Button>
          </div>

          <!-- 思考过程与匹配结果 -->
          <template v-else>
            <ReasoningBlock
              v-if="message.thinking || (message.isStreaming && message.stage !== 'searching')"
              :text="message.thinking || ''"
              :streaming="message.isStreaming === true && message.stage !== 'searching'"
              :seconds="message.thinkingSeconds"
              class="mb-2"
            />
            <p v-if="message.isStreaming" class="text-sm text-slate-500">
              {{ stageText(message.stage) }}
            </p>

            <template v-else>
              <p class="text-sm font-semibold text-slate-700">{{ replySummary(message) }}</p>
              <p v-if="message.totalItems === 0" class="mt-1 text-xs text-slate-500">
                {{ t('chatSearch.noMatchHint') }}
              </p>

              <ul v-if="message.items.length" class="mt-3 space-y-2">
                <li v-for="item in message.items" :key="`${item.result_filename}:${item.item_id}`">
                  <RecommendationCard :item="item" />
                </li>
              </ul>

              <Button
                v-if="hasMore(message)"
                variant="ghost"
                size="sm"
                class="mt-2"
                :disabled="isLoadingMore"
                @click="loadMore(message)"
              >
                {{ isLoadingMore ? t('chatSearch.loading') : t('chatSearch.loadMore') }}
              </Button>
            </template>
          </template>
        </div>
      </template>

      <div v-if="!messages.length" class="py-10 text-center text-sm text-slate-500">
        {{ t('chatSearch.emptyHint') }}
      </div>
    </div>

    <!-- 示例与输入 -->
    <div class="mt-3 flex flex-wrap gap-2">
      <button
        v-for="example in suggestions"
        :key="example"
        type="button"
        class="rounded-full border border-slate-200 bg-white px-3 py-1 text-xs text-slate-600 transition-colors hover:border-primary/40 hover:text-primary disabled:opacity-60"
        :disabled="isSending"
        @click="send(example)"
      >
        {{ example }}
      </button>
    </div>
    <form class="mt-2 flex items-end gap-2" @submit.prevent="submit">
      <Textarea
        v-model="draft"
        rows="1"
        class="min-h-10 max-h-40 resize-none bg-white"
        :placeholder="t('chatSearch.inputPlaceholder')"
        :disabled="isSending"
        @keydown="onKeydown"
      />
      <Button type="submit" size="icon" class="h-10 w-10 shrink-0" :disabled="isSending || !draft.trim()">
        <Send class="h-4 w-4" />
        <span class="sr-only">{{ t('chatSearch.send') }}</span>
      </Button>
    </form>
  </div>
</template>
