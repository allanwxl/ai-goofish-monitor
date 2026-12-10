<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ExternalLink, ImageOff } from 'lucide-vue-next'
import { formatRelativeTimeFromNow } from '@/i18n'
import type { ChatItem } from '@/types/chat.d'

/**
 * 推荐商品卡片：整张卡片就是商品原链接，点击或回车在新标签页打开。
 * 任务名和价格已经在结果栏的条件里，卡片上的依据只保留商品原文。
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

const matchEvidence = computed(() =>
  props.item.evidence.filter((entry) => entry.field !== '任务名称' && entry.field !== '当前售价'),
)

const crawledAt = computed(() => formatRelativeTimeFromNow(props.item.crawl_time))
</script>

<template>
  <a
    :href="props.item.link"
    target="_blank"
    rel="noopener noreferrer"
    class="group flex gap-3 rounded-2xl border border-slate-200/80 bg-white p-2.5 shadow-sm transition-colors hover:border-primary/35 hover:bg-primary/[0.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
    :title="t('chatSearch.card.open')"
  >
    <div class="relative h-[4.75rem] w-[4.75rem] shrink-0 overflow-hidden rounded-xl bg-slate-100">
      <img
        v-if="props.item.image_url && !imageFailed"
        :src="props.item.image_url"
        :alt="props.item.title"
        loading="lazy"
        referrerpolicy="no-referrer"
        class="h-full w-full object-cover"
        @error="imageFailed = true"
      />
      <div v-else class="flex h-full w-full items-center justify-center text-slate-300">
        <ImageOff class="h-5 w-5" aria-hidden="true" />
      </div>
      <span
        v-if="props.item.is_hidden"
        class="absolute inset-x-1 bottom-1 truncate rounded bg-amber-700/90 px-1 py-0.5 text-center text-[10px] font-medium text-white"
      >
        {{ hiddenLabel(props.item) }}
      </span>
    </div>

    <div class="flex min-w-0 flex-1 flex-col py-0.5 pr-1">
      <div class="flex items-start gap-2">
        <p class="line-clamp-2 flex-1 text-sm font-medium leading-5 text-slate-800 group-hover:text-primary">
          {{ props.item.title || t('common.unknown') }}
        </p>
        <ExternalLink class="mt-0.5 h-3.5 w-3.5 shrink-0 text-slate-300 transition-colors group-hover:text-primary" aria-hidden="true" />
      </div>

      <p class="mt-1 text-base font-semibold tabular-nums tracking-tight text-emerald-700">
        {{ priceLabel(props.item) }}
      </p>

      <p class="mt-1 flex min-w-0 items-center gap-1.5 text-xs text-slate-500">
        <span class="truncate">
          {{ props.item.task_name ? t('chatSearch.item.task', { task: props.item.task_name }) : t('chatSearch.item.noTask') }}
        </span>
        <span v-if="props.item.seller_nickname" class="shrink-0 text-slate-300">·</span>
        <span v-if="props.item.seller_nickname" class="truncate">{{ props.item.seller_nickname }}</span>
        <span class="shrink-0 text-slate-300">·</span>
        <span class="shrink-0">{{ crawledAt }}</span>
      </p>

      <ul v-if="matchEvidence.length" class="mt-1.5 space-y-0.5">
        <li
          v-for="(entry, index) in matchEvidence"
          :key="`${entry.condition}-${index}`"
          class="line-clamp-1 text-xs text-slate-500"
          :title="t('chatSearch.evidence.title', { condition: entry.condition })"
        >
          <span class="text-slate-400">{{ entry.condition }}</span>
          <span class="mx-1 text-slate-300">·</span>
          <span class="text-slate-600">{{ entry.text }}</span>
        </li>
      </ul>
    </div>
  </a>
</template>
