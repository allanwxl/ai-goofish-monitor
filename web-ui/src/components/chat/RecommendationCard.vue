<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { ExternalLink, ImageOff, Sparkles } from 'lucide-vue-next'
import { formatRelativeTimeFromNow } from '@/i18n'
import type { ChatItem } from '@/types/chat.d'

/**
 * 推荐商品卡片：整张卡片就是商品原链接，点击或回车在新标签页打开。
 * 任务名和价格已经在结果栏的条件里，卡片上的依据只保留商品原文。
 */
const props = withDefaults(
  defineProps<{ item: ChatItem; layout?: 'grid' | 'list' }>(),
  { layout: 'list' },
)
const { t } = useI18n()
const imageFailed = ref(false)

const MAX_VISIBLE_EVIDENCE = 2

function hiddenLabel(item: ChatItem) {
  if (item.hidden_reason === 'rule') return t('chatSearch.item.blacklisted')
  if (item.hidden_reason === 'expired') return t('chatSearch.item.expired')
  return t('chatSearch.item.hidden')
}

function priceLabel(item: ChatItem) {
  if (item.price_display) return item.price_display
  return item.price !== null ? `¥${item.price}` : t('common.unknown')
}

/** 底部遮罩优先展示在售状态，其次才是被隐藏的原因。 */
const overlay = computed(() => {
  if (props.item.listing_status === 'sold') {
    return { text: t('chatSearch.item.sold'), tone: 'bg-rose-600/90' }
  }
  if (props.item.listing_status === 'delisted') {
    return { text: t('chatSearch.item.delisted'), tone: 'bg-slate-700/90' }
  }
  if (props.item.is_hidden) {
    return { text: hiddenLabel(props.item), tone: 'bg-amber-700/90' }
  }
  return null
})

const isUnavailable = computed(
  () => props.item.listing_status === 'sold' || props.item.listing_status === 'delisted',
)

const matchEvidence = computed(() =>
  props.item.evidence.filter((entry) => entry.field !== '任务名称' && entry.field !== '当前售价'),
)

const visibleEvidence = computed(() => matchEvidence.value.slice(0, MAX_VISIBLE_EVIDENCE))
const hiddenEvidenceCount = computed(() =>
  Math.max(matchEvidence.value.length - MAX_VISIBLE_EVIDENCE, 0),
)

const crawledAt = computed(() => formatRelativeTimeFromNow(props.item.crawl_time))
</script>

<template>
  <a
    :href="props.item.link"
    target="_blank"
    rel="noopener noreferrer"
    class="group flex gap-3 rounded-2xl border border-slate-200/80 bg-white p-2.5 shadow-sm transition-colors hover:border-primary/35 hover:bg-primary/[0.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
    :class="isUnavailable ? 'opacity-75' : ''"
    :title="t('chatSearch.card.open')"
  >
    <div
      class="relative shrink-0 overflow-hidden rounded-xl bg-slate-100"
      :class="props.layout === 'grid' ? 'h-24 w-24' : 'h-[5.5rem] w-[5.5rem]'"
    >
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
        v-if="props.item.is_recommended"
        class="absolute left-1 top-1 inline-flex items-center gap-0.5 rounded bg-primary/90 px-1 py-0.5 text-[10px] font-medium text-white"
      >
        <Sparkles class="h-2.5 w-2.5" aria-hidden="true" />
        {{ t('chatSearch.item.recommended') }}
      </span>

      <span
        v-if="overlay"
        class="absolute inset-x-1 bottom-1 truncate rounded px-1 py-0.5 text-center text-[10px] font-medium text-white"
        :class="overlay.tone"
      >
        {{ overlay.text }}
      </span>
    </div>

    <div class="flex min-w-0 flex-1 flex-col py-0.5 pr-1">
      <div class="flex items-start gap-2">
        <p class="line-clamp-2 flex-1 text-sm font-medium leading-5 text-slate-800 group-hover:text-primary">
          {{ props.item.title || t('common.unknown') }}
        </p>
        <ExternalLink class="mt-0.5 h-3.5 w-3.5 shrink-0 text-slate-300 transition-colors group-hover:text-primary" aria-hidden="true" />
      </div>

      <p class="mt-1 text-base font-bold tabular-nums tracking-tight text-emerald-700">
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

      <div v-if="visibleEvidence.length" class="mt-1.5 flex flex-wrap items-center gap-1">
        <span
          v-for="(entry, index) in visibleEvidence"
          :key="`${entry.condition}-${index}`"
          class="line-clamp-1 max-w-full rounded-md border border-slate-200/60 bg-slate-50 px-2 py-0.5 text-xs"
          :title="t('chatSearch.evidence.title', { condition: entry.condition })"
        >
          <span class="text-slate-400">{{ entry.condition }}</span>
          <span class="mx-1 text-slate-300">·</span>
          <span class="text-slate-600">{{ entry.text }}</span>
        </span>
        <span
          v-if="hiddenEvidenceCount > 0"
          class="shrink-0 rounded-md border border-slate-200/60 bg-slate-50 px-1.5 py-0.5 text-[11px] text-slate-500"
        >
          +{{ hiddenEvidenceCount }}
        </span>
      </div>
    </div>
  </a>
</template>
