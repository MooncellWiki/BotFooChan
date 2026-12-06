const BYTE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB']

export function formatBytes(bytes: number): string {
  let value = bytes
  let unit = 0
  while (value >= 1024 && unit < BYTE_UNITS.length - 1) {
    value /= 1024
    unit++
  }
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${BYTE_UNITS[unit]}`
}

/** 紧凑数字格式，如 12.4K / 1.8M，便于指标卡与图表纵轴显示 */
export function formatCompactNumber(value: number): string {
  const abs = Math.abs(value)
  if (abs >= 1_000_000_000) return `${(value / 1_000_000_000).toFixed(1).replace(/\.0$/, '')}B`
  if (abs >= 1_000_000) return `${(value / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`
  if (abs >= 10_000) return `${(value / 1_000).toFixed(1).replace(/\.0$/, '')}K`
  return value.toLocaleString()
}

/** 耗时格式：1 秒以内显示 ms，以上显示秒 */
export function formatLatency(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)} 秒`
}

/** 时长，精确到分钟：「3 天 4 小时」「2 小时 5 分」「12 分钟」 */
export function formatDuration(milliseconds: number): string {
  const minutes = Math.max(0, Math.floor(milliseconds / 60_000))
  const days = Math.floor(minutes / 1440)
  const hours = Math.floor((minutes % 1440) / 60)
  if (days) return `${days} 天 ${hours} 小时`
  if (hours) return `${hours} 小时 ${minutes % 60} 分`
  return `${minutes} 分钟`
}

/** 相对当前时间的口语化描述（过去/未来皆支持），用于定时任务和更新提示 */
export function formatRelativeTime(value: string | number | Date, nowMs = Date.now()): string {
  const diffSec = Math.round((new Date(value).getTime() - nowMs) / 1000)
  const abs = Math.abs(diffSec)
  if (abs < 45) return diffSec >= 0 ? '即将' : '刚刚'
  const suffix = diffSec >= 0 ? '后' : '前'
  if (abs < 3600) return `${Math.round(abs / 60)} 分钟${suffix}`
  if (abs < 86_400) return `${Math.round(abs / 3600)} 小时${suffix}`
  return `${Math.round(abs / 86_400)} 天${suffix}`
}

const dateTimeFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium' })
const timeFormat = new Intl.DateTimeFormat('zh-CN', { timeStyle: 'medium' })

export function formatDateTime(value: string | number | Date): string {
  return dateTimeFormat.format(new Date(value))
}

export function formatTime(value: string | number | Date): string {
  return timeFormat.format(new Date(value))
}

/** 尝试将 JSON 文本格式化为易读缩进，解析失败则原样返回 */
export function prettyJson(text: string): string {
  const trimmed = text.trim()
  if (!trimmed || (trimmed[0] !== '{' && trimmed[0] !== '[')) return text
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2)
  }
  catch {
    return text
  }
}

/** 外部来的链接（模型抓的网页之类）只放行 http(s)，免得 javascript: 链接被点开 */
export function safeUrl(url: string): string | undefined {
  return /^https?:\/\//i.test(url) ? url : undefined
}
