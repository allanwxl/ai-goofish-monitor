<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { Brain, ChevronDown } from 'lucide-vue-next'

/**
 * 模型的思考过程：流式输出期间自动展开、逐字显示，结果到达后折叠成一行，
 * 用户可以随时点开查看。参考 shadcn-vue AI Elements 的 Reasoning 模式。
 */
const props = defineProps<{
  text: string
  streaming: boolean
  seconds?: number
}>()

const { t } = useI18n()
const open = ref(true)

watch(
  () => props.streaming,
  (streaming) => {
    open.value = streaming
  },
)

const title = computed(() =>
  props.streaming
    ? t('chatSearch.thinking.streaming')
    : t('chatSearch.thinking.done', { seconds: props.seconds ?? 0 }),
)
</script>

<template>
  <div class="rounded-lg border border-slate-200/80 bg-slate-50/70 text-xs">
    <button
      type="button"
      class="flex w-full items-center gap-2 px-3 py-2 text-left text-slate-500 hover:text-slate-700"
      :aria-expanded="open"
      @click="open = !open"
    >
      <Brain class="h-3.5 w-3.5 shrink-0" :class="streaming ? 'animate-pulse text-primary' : ''" />
      <span class="font-medium">{{ title }}</span>
      <ChevronDown class="ml-auto h-3.5 w-3.5 transition-transform" :class="open ? 'rotate-180' : ''" />
    </button>
    <div v-if="open" class="px-3 pb-3">
      <p v-if="text" class="whitespace-pre-wrap break-words leading-relaxed text-slate-500">{{ text }}</p>
      <p v-else-if="streaming" class="chat-shimmer text-slate-400">{{ t('chatSearch.thinking.waiting') }}</p>
    </div>
  </div>
</template>

<style scoped>
/* 等待第一段思考文字时的微光效果 */
.chat-shimmer {
  background: linear-gradient(90deg, #94a3b8 0%, #cbd5e1 50%, #94a3b8 100%);
  background-size: 200% 100%;
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
  animation: chat-shimmer 1.6s linear infinite;
}

@keyframes chat-shimmer {
  from {
    background-position: 200% 0;
  }
  to {
    background-position: -200% 0;
  }
}
</style>
