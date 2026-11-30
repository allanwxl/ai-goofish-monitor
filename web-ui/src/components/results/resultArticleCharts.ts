import type { ResultArticle } from '@/api/results'

const width = 900
const height = 480
const ink = '#1e3e35'
const muted = '#52685e'
const accent = '#a05232'
const rule = '#cbd2c6'
const font = '"PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif'
const decimal = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })
const dayMs = 86_400_000

export function formatArticlePrice(value: number) {
  return `¥${decimal.format(value)}`
}

function chart(title: string, subtitle: string) {
  const canvas = document.createElement('canvas')
  canvas.width = width
  canvas.height = height
  const ctx = canvas.getContext('2d')
  if (!ctx) throw new Error('当前浏览器无法生成图表。')

  const label = (text: string, x: number, y: number, size: number, color = muted, bold = false) => {
    ctx.fillStyle = color
    ctx.font = `${bold ? '600' : '400'} ${size}px ${font}`
    ctx.fillText(text, x, y)
  }

  ctx.fillStyle = '#f4f1e7'
  ctx.fillRect(0, 0, width, height)
  ctx.fillStyle = accent
  ctx.fillRect(0, 0, width, 7)
  label(title, 42, 65, 42, ink, true)
  label(subtitle, 42, 107, 29)
  return { canvas, ctx, label }
}

export function drawArticleTrend(article: ResultArticle) {
  const { canvas, ctx, label } = chart('挂牌价格走势', '每日中位价 · 元')
  const start = article.window_start
  const end = article.window_end
  const points = article.daily_trend.flatMap(({ day, median_price }) =>
    median_price === null ? [] : [{ day, price: median_price }],
  )
  if (!start || !end || points.length === 0) {
    label('暂无有效的历史价格样本', 42, 266, 39, ink)
    return canvas.toDataURL('image/png')
  }

  const values = points.map(point => point.price)
  const min = Math.min(...values)
  const max = Math.max(...values)
  const padding = Math.max((max - min) * 0.12, max === min ? max * 0.05 : 0.01, 0.01)
  const floor = Math.max(0, min - padding)
  const ceiling = max + padding
  // Reserve room for the longest price label on the vertical axis.
  ctx.font = `400 28px ${font}`
  const left = Math.max(144, 70 + ctx.measureText(decimal.format(ceiling)).width)
  const right = width - 62
  const top = 148
  const bottom = 406
  const startTime = Date.parse(start)
  const daySpan = Math.max(1, (Date.parse(end) - startTime) / dayMs)
  const x = (time: number) => left + (time - startTime) / dayMs / daySpan * (right - left)
  const y = (price: number) => bottom - (price - floor) / (ceiling - floor) * (bottom - top)

  ctx.lineWidth = 2
  ctx.textAlign = 'right'
  for (let tick = 0; tick <= 3; tick++) {
    const price = floor + (ceiling - floor) * tick / 3
    const row = y(price)
    ctx.strokeStyle = rule
    ctx.beginPath()
    ctx.moveTo(left, row)
    ctx.lineTo(right, row)
    ctx.stroke()
    label(decimal.format(price), left - 18, row + 9, 28)
  }

  ctx.textAlign = 'center'
  for (let tick = 0; tick <= 4; tick++) {
    const time = startTime + Math.round(daySpan * tick / 4) * dayMs
    label(new Date(time).toISOString().slice(5, 10), x(time), 450, 28)
  }

  ctx.beginPath()
  ctx.strokeStyle = ink
  ctx.lineWidth = 5
  let previousTime = -Infinity
  for (const point of points) {
    const time = Date.parse(point.day)
    if (time - previousTime === dayMs) ctx.lineTo(x(time), y(point.price))
    else ctx.moveTo(x(time), y(point.price))
    previousTime = time
  }
  ctx.stroke()

  for (const point of points) {
    ctx.fillStyle = ink
    ctx.beginPath()
    ctx.arc(x(Date.parse(point.day)), y(point.price), 6, 0, 2 * Math.PI)
    ctx.fill()
  }
  return canvas.toDataURL('image/png')
}

export function drawArticleComparison(article: ResultArticle) {
  const { canvas, ctx, label } = chart('当前价位对照', '最新一批挂牌中位价与历史基准')
  const rows = [
    { name: '最新挂牌中位价', value: article.latest_median_price, color: ink },
    { name: '历史基准', value: article.historical_baseline, color: accent },
  ]
  const max = Math.max(1, ...rows.map(({ value }) => value ?? 0))
  rows.forEach(({ name, value, color }, index) => {
    const y = 200 + index * 145
    label(name, 42, y, 35, ink, true)
    ctx.textAlign = 'right'
    label(value === null ? '样本不足' : formatArticlePrice(value), width - 42, y, 35, color, true)
    ctx.textAlign = 'left'
    ctx.fillStyle = '#e2e5d9'
    ctx.fillRect(42, y + 26, width - 84, 24)
    if (value !== null) {
      ctx.fillStyle = color
      ctx.fillRect(42, y + 26, (width - 84) * value / max, 24)
    }
  })
  return canvas.toDataURL('image/png')
}
