<script setup lang="ts">
import { ref, shallowRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { FileText } from 'lucide-vue-next'
import { getResultArticle } from '@/api/results'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import { buildArticleDocument } from './resultArticleDocument'

const props = defineProps<{ filename: string | null }>()
const { t } = useI18n()
const open = ref(false)
const error = ref('')
const article = shallowRef<ReturnType<typeof buildArticleDocument> | null>(null)

watch([open, () => props.filename], async ([isOpen, filename], _, onCleanup) => {
  article.value = null
  error.value = ''
  if (!isOpen || !filename) return

  const abort = new AbortController()
  onCleanup(() => abort.abort())
  try {
    const data = await getResultArticle(filename, abort.signal)
    if (!abort.signal.aborted) article.value = buildArticleDocument(data)
  } catch (cause) {
    if (!abort.signal.aborted) error.value = cause instanceof Error ? cause.message : t('common.error')
  }
})

function downloadHtml() {
  if (!article.value) return
  const url = URL.createObjectURL(new Blob([article.value.html], { type: 'text/html;charset=UTF-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `${article.value.fileBase}.html`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
</script>

<template>
  <Dialog v-model:open="open">
    <DialogTrigger as-child>
      <Button :disabled="!filename" class="gap-2">
        <FileText aria-hidden="true" class="size-4" />
        {{ t('results.article.generate') }}
      </Button>
    </DialogTrigger>
    <DialogContent class="max-h-[calc(100dvh-1rem)] w-[calc(100%-1rem)] max-w-[790px] overflow-auto rounded-lg p-4 sm:p-6">
      <DialogHeader class="pr-7 text-left">
        <DialogTitle>{{ t('results.article.preview') }}</DialogTitle>
        <DialogDescription>{{ t('results.article.description') }}</DialogDescription>
      </DialogHeader>
      <p v-if="error" role="alert" class="app-alert-error rounded-md p-3 text-sm">{{ error }}</p>
      <template v-else-if="article">
        <iframe
          :title="t('results.article.preview')"
          :srcdoc="article.html"
          sandbox=""
          class="h-[min(62dvh,680px)] min-h-48 w-full rounded-md border bg-[#faf8f1]"
        />
        <div class="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:justify-end">
          <Button as="a" variant="outline" size="sm" :href="article.trend" :download="`${article.fileBase}-价格走势.png`">
            {{ t('results.article.downloadTrend') }}
          </Button>
          <Button as="a" variant="outline" size="sm" :href="article.comparison" :download="`${article.fileBase}-价位对照.png`">
            {{ t('results.article.downloadComparison') }}
          </Button>
          <Button size="sm" class="col-span-2" @click="downloadHtml">
            {{ t('results.article.downloadHtml') }}
          </Button>
        </div>
      </template>
      <p v-else role="status" class="py-6 text-center text-sm text-muted-foreground">
        {{ t('results.article.loading') }}
      </p>
    </DialogContent>
  </Dialog>
</template>
