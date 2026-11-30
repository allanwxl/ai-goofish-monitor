import type { ResultArticle } from '@/api/results'
import { drawArticleComparison, drawArticleTrend, formatArticlePrice } from './resultArticleCharts'

const verdicts: Record<ResultArticle['verdict'], string> = {
  low: '价格偏低，可考虑入手',
  typical: '价格处于近期常见水平',
  high: '价格偏高，建议观望',
  insufficient: '数据不足，暂不判断',
}

const reasons: Record<NonNullable<ResultArticle['insufficient_reason']>, string> = {
  no_snapshots: '当前任务还没有可用的价格快照。',
  stale: '距离最近一次采样已超过 7 天，等下一次监控更新后再判断。',
  latest_samples: '最新一批的有效样本少于 5 条，暂时难以判断当前价位。',
  historical_days: '此前可用的采样日少于 3 天，暂时难以建立历史基准。',
}

const escapedCharacters: Record<string, string> = {
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}

function escapeHtml(text: string) {
  return text.replace(/[&<>"']/g, character => escapedCharacters[character]!)
}

function describeTrend(article: ResultArticle) {
  const points = article.daily_trend.flatMap(({ day, sample_count, median_price }) =>
    sample_count >= 3 && median_price !== null ? [{ day, price: median_price }] : [],
  )
  const first = points[0]
  const last = points[points.length - 1]
  if (!first || !last || first === last) return '目前可用于读趋势的采样日较少。图中保留已观测到的价格。'

  const direction = last.price === first.price ? '持平' : last.price < first.price ? '低于' : '高于'
  return `${last.day} 的挂牌中位价为 ${formatArticlePrice(last.price)}，${direction} ${first.day} 的 ${formatArticlePrice(first.price)}。图中空档为无有效样本的日期。`
}

function describeComparison(article: ResultArticle) {
  const change = article.change_percent
  if (change === null) return '最新挂牌中位价和历史基准齐备后，即可计算当前价位与历史的差幅。'
  if (change === 0) return '最新挂牌中位价与历史基准基本持平。'
  return `最新挂牌中位价比历史基准${change < 0 ? '低' : '高'}约 ${Math.abs(change)}%。`
}

export function buildArticleDocument(article: ResultArticle) {
  const topic = article.keyword.replace(/_/g, ' ').trim()
  const title = `${topic}二手行情，现在值得入手吗？`
  const safeTitle = escapeHtml(title)
  const verdict = verdicts[article.verdict]
  const range = article.window_start && article.window_end
    ? `${article.window_start} 至 ${article.window_end}`
    : '暂无采样日期'
  const latest = article.latest_snapshot_at?.replace('T', ' ') ?? '暂无采样'
  const latestPrice = article.latest_median_price === null ? '暂无价格' : formatArticlePrice(article.latest_median_price)
  const baseline = article.historical_baseline === null ? '样本不足' : formatArticlePrice(article.historical_baseline)
  const lead = article.latest_median_price === null
    ? '最近一批暂无可用的挂牌中位价。'
    : `最新一批的挂牌中位价为 <strong>${latestPrice}</strong>，有 ${article.latest_sample_count} 条有效样本。`
  const historyNote = article.historical_baseline === null
    ? `此前有 ${article.historical_day_count} 个采样日达到每日 3 条有效样本，暂时无法计算历史基准。`
    : `此前有 ${article.historical_day_count} 个采样日达到每日 3 条有效样本，历史基准为 ${baseline}。`
  const trend = drawArticleTrend(article)
  const comparison = drawArticleComparison(article)
  const detail = article.insufficient_reason ? reasons[article.insufficient_reason] : describeComparison(article)
  const trendAlt = '挂牌价格走势图，横轴为日期，纵轴为每天的挂牌中位价'
  const comparisonAlt = `当前价位对照图，最新挂牌中位价 ${latestPrice}，历史基准 ${baseline}`
  const fileBase = `${topic}-${article.window_end ?? '行情'}`.replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').slice(0, 110)

  const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
<title>${safeTitle}</title>
<style>
  :root { color-scheme: light; background: #faf8f1; color: #243b32; }
  body { margin: 0; font: 16px/1.85 "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif; overflow-wrap: anywhere; }
  main { box-sizing: border-box; max-width: 720px; margin: auto; padding: clamp(22px, 6vw, 52px); }
  header { border-top: 5px solid #a05232; padding-top: 20px; }
  h1, h2 { font-family: "Songti SC", SimSun, "Noto Serif CJK SC", serif; line-height: 1.35; text-wrap: balance; }
  h1 { font-size: clamp(28px, 6.5vw, 48px); letter-spacing: -.025em; margin: 12px 0 18px; }
  h2 { font-size: 24px; margin: 0 0 12px; }
  p { margin: 0 0 12px; }
  .meta, figcaption, footer { color: #52685e; font-size: 14px; }
  .decision { margin: 22px 0 0; padding: 18px 20px; background: #e9eee5; border-left: 4px solid #396453; }
  .decision p { margin: 4px 0 0; }
  section { margin: 30px 0; }
  figure { margin: 16px 0 0; }
  img { display: block; width: 100%; height: auto; }
  figcaption { margin-top: 8px; }
  footer { border-top: 1px solid #a8b3a8; padding-top: 14px; }
</style>
</head>
<body>
<main>
  <header>
    <p class="meta">闲鱼挂牌价 · ${range}</p>
    <h1>${safeTitle}</h1>
    <p>${lead}</p>
  </header>
  <aside class="decision" aria-label="入手判断">
    <strong>${verdict}</strong>
    <p>${detail}</p>
  </aside>
  <section>
    <h2>近期价格怎么走</h2>
    <p>${describeTrend(article)}</p>
    <figure>
      <img src="${trend}" width="900" height="480" alt="${trendAlt}">
      <figcaption>每个点代表一个采样日的挂牌中位价。</figcaption>
    </figure>
  </section>
  <section>
    <h2>当前价格处于什么水平</h2>
    <p>${historyNote}</p>
    <figure>
      <img src="${comparison}" width="900" height="480" alt="${comparisonAlt}">
      <figcaption>历史基准取此前有效采样日的每日中位价的中位数。</figcaption>
    </figure>
  </section>
  <footer>来源为闲鱼「${escapeHtml(article.keyword)}」监控样本。统计使用结果页可见样本的挂牌价。最近采样时间为 ${escapeHtml(latest)}。</footer>
</main>
</body>
</html>`

  return { html, trend, comparison, fileBase }
}
