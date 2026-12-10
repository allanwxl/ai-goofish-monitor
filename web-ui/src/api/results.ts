import type { ResultInsights, ResultItem } from '@/types/result.d.ts'
import { http } from '@/lib/http'

export type ResultSortBy = 'crawl_time' | 'publish_time' | 'price' | 'keyword_hit_count' | 'value_score';

export interface GetResultContentParams {
  recommended_only?: boolean;
  ai_recommended_only?: boolean;
  keyword_recommended_only?: boolean;
  include_hidden?: boolean;
  listing_status?: string[];
  sort_by?: ResultSortBy;
  sort_order?: 'asc' | 'desc';
  page?: number;
  limit?: number;
}

export interface ResultArticle {
  keyword: string
  window_start: string | null
  window_end: string | null
  latest_snapshot_at: string | null
  daily_trend: { day: string; sample_count: number; median_price: number | null }[]
  latest_sample_count: number
  latest_median_price: number | null
  historical_day_count: number
  historical_baseline: number | null
  change_percent: number | null
  verdict: 'low' | 'typical' | 'high' | 'insufficient'
  insufficient_reason: 'no_snapshots' | 'stale' | 'latest_samples' | 'historical_days' | null
}

export async function getResultFiles(): Promise<string[]> {
  const data = await http('/api/results/files')
  return data.files || []
}

export async function deleteResultFile(filename: string): Promise<{ message: string }> {
  return await http(`/api/results/files/${filename}`, { method: 'DELETE' })
}

export async function getResultContent(
  filename: string,
  params: GetResultContentParams = {}
): Promise<{ total_items: number; items: ResultItem[] }> {
  return await http(`/api/results/${filename}`, { params: params as Record<string, any> })
}

export async function getResultInsights(filename: string): Promise<ResultInsights> {
  return await http(`/api/results/${filename}/insights`)
}

export async function getResultArticle(filename: string, signal: AbortSignal): Promise<ResultArticle> {
  return await http(`/api/results/${encodeURIComponent(filename)}/article`, { signal })
}

export async function getResultBlacklistRules(filename: string): Promise<{ keywords: string[] }> {
  return await http(`/api/results/${filename}/blacklist-rules`)
}

export async function updateResultBlacklistRules(filename: string, keywords: string[]): Promise<{ message: string; keywords: string[] }> {
  return await http(`/api/results/${filename}/blacklist-rules`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ keywords }),
  })
}

export function buildResultExportUrl(filename: string, params: GetResultContentParams = {}): string {
  const searchParams = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value === undefined || value === null) return
    if (Array.isArray(value)) {
      value.forEach((entry) => searchParams.append(key, String(entry)))
      return
    }
    searchParams.set(key, String(value))
  })
  const queryString = searchParams.toString()
  return `/api/results/${encodeURIComponent(filename)}/export${queryString ? `?${queryString}` : ''}`
}

export function downloadResultExport(filename: string, params: GetResultContentParams = {}) {
  const url = buildResultExportUrl(filename, params)
  const link = document.createElement('a')
  link.href = url
  link.download = ''
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
}

export async function updateItemStatus(filename: string, itemId: string, status: string): Promise<{ message: string; status: string }> {
  return await http(`/api/results/${filename}/items/${itemId}/status`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status }),
  })
}

/**
 * 人工标记 / 撤销商品在售状态（已售 / 已下架）。
 *
 * 注意与 updateItemStatus 是两套语义：这里改的是商品在闲鱼上的**在售状态**
 * （listing_status），不改记录的可见性（active/hidden/expired）。
 *
 * `unknown` = 撤销人工标记（已售与已下架都算），状态回落为未知。
 */
export async function updateItemListingStatus(
  filename: string,
  itemId: string,
  listingStatus: 'sold' | 'delisted' | 'unknown'
): Promise<{
  message: string
  listing_status: string
  sold_price: number | null
  sold_price_display: string
  sold_price_source: string
  changed: boolean
}> {
  return await http(`/api/results/${filename}/items/${itemId}/listing-status`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ listing_status: listingStatus }),
  })
}
