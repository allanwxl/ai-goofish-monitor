<script setup lang="ts">
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { EyeOff, ExternalLink } from 'lucide-vue-next'
import type { ChatItem } from '@/types/chat.d'

/**
 * 推荐商品卡片：整张卡片就是商品原链接，点击或回车在新标签页打开。
 * 标题、价格、任务来源和匹配依据都来自已保存的商品记录。
 */
const props = defineProps<{ item: ChatItem }>()
const { t } = useI18n()
const imageFailed = ref(false)

function hiddenLabel(item: ChatItem) {
  if (item.hidden_reason === 'rule') return t('chatSearch.item.blacklisted')
  if (item.hidden_reason === 'expired') return t('chatSearch.item.expired')
  return t('chatSearch.item.hidden')
}

function priceLabel(item: ChatItem) {
  if (item.price_display) return item.price_display
  return item.price !== null ? `¥${item.price}` : t('common.unknown')
}
</script>

<template>
  <a
    :href="props.item.link"
    target="_blank"
    rel="noopener noreferrer"
    class="group flex gap-3 rounded-xl border border-slate-200/80 bg-white p-3 transition-colors hover:border-primary/40 hover:bg-primary/[0.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
    :title="t('chatSearch.card.open')"
  >
    <div v-show="!imageFailed" class="h-20 w-20 shrink-0 overflow-hidden rounded-lg bg-slate-100">
      <img
        v-if="props.item.image_url && !imageFailed"
        :src="props.item.image_url"
        :alt="props.item.title"
        loading="lazy"
        referrerpolicy="no-referrer"
        class="h-full w-full object-cover"
        @error="imageFailed = true"
      />
    </div>

    <div class="min-w-0 flex-1">
      <div class="flex items-start justify-between gap-3">
        <p class="line-clamp-2 text-sm font-semibold leading-snug text-slate-800 group-hover:text-primary">
          {{ props.item.title || t('common.unknown') }}
        </p>
        <span class="shrink-0 text-base font-bold text-emerald-700">{{ priceLabel(props.item) }}</span>
      </div>

      <div class="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
        <span>{{ props.item.task_name ? t('chatSearch.item.task', { task: props.item.task_name }) : t('chatSearch.item.noTask') }}</span>
        <span
          v-if="props.item.is_hidden"
          class="inline-flex items-center gap-1 rounded-md bg-amber-50 px-1.5 py-0.5 font-semibold text-amber-700"
        >
          <EyeOff class="h-3 w-3" />
          {{ hiddenLabel(props.item) }}
        </span>
        <span class="ml-auto inline-flex items-center gap-1 text-primary opacity-0 transition-opacity group-hover:opacity-100">
          {{ t('chatSearch.card.open') }}
          <ExternalLink class="h-3 w-3" />
        </span>
      </div>

      <ul v-if="props.item.evidence.length" class="mt-2 flex flex-wrap gap-1.5">
        <li
          v-for="(entry, index) in props.item.evidence"
          :key="`${entry.condition}-${index}`"
          class="rounded border border-slate-200 bg-slate-50 px-2 py-0.5 text-xs text-slate-600"
          :title="t('chatSearch.evidence.title', { condition: entry.condition })"
        >
          <span class="text-slate-400">{{ entry.condition }} · {{ entry.field }}：</span>{{ entry.text }}
        </li>
      </ul>
    </div>
  </a>
</template>
