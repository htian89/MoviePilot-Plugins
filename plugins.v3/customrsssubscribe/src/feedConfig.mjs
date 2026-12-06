const historyDefaults = {
  history_search: '', history_status: '', history_feed_id: '', history_page: 1, history_page_size: 50,
}

function historyConfig(config) {
  return Object.fromEntries(Object.entries(historyDefaults).map(([key, fallback]) => [key, config[key] ?? fallback]))
}

function text(value, field) {
  if (typeof value !== 'string' || value.includes('\0')) throw new Error(`${field} 格式有误。`)
  return value.trim()
}

function words(value, field, separator) {
  const items = typeof value === 'string' ? value.split(separator) : value
  if (!Array.isArray(items)) throw new Error(`${field} 格式有误。`)
  return [...new Set(items.map(item => text(item, field)).filter(Boolean))]
}

function readFeed(raw, index, legacyId) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('订阅记录格式有误。')
  const {
    id = legacyId, name = `RSS ${index + 1}`, url = '', enabled = true, proxy = false,
    interval_minutes = 30, retry_count = 3, retry_interval_minutes = 10,
    whitelist = [], blacklist = [], downloader = '', save_path = '', tags, category = '',
  } = raw
  if (!text(id, '原订阅标识')) throw new Error('无法读取原订阅标识。')
  if (typeof enabled !== 'boolean' || typeof proxy !== 'boolean') throw new Error('订阅开关或代理设置格式有误。')
  if (typeof interval_minutes !== 'number') throw new Error('刷新周期格式有误。')
  if (typeof retry_count !== 'number' || typeof retry_interval_minutes !== 'number') throw new Error('重试设置格式有误。')
  return {
    id: id.trim(), name: text(name, '订阅名称'), url: text(url, 'RSS 地址'), enabled, proxy,
    interval_minutes, retry_count, retry_interval_minutes,
    whitelist: words(whitelist, '白名单', '\n'), blacklist: words(blacklist, '黑名单', '\n'),
    downloader: text(downloader, '下载器'), save_path: text(save_path, '保存目录'),
    ...(tags == null ? {} : { tags: words(tags, '标签', ',').join(',') }), category: text(category, '分类'),
  }
}

export function readConfig(model) {
  if (!model || !Object.hasOwn(model, 'feeds')) throw new Error('未取得订阅配置，请关闭后重新打开。')
  let records = model.feeds
  if (typeof records === 'string') {
    try { records = JSON.parse(records || '[]') } catch { throw new Error('无法读取原订阅列表的 JSON 格式。') }
  }
  if (!Array.isArray(records)) throw new Error('原订阅列表格式有误。')
  const ids = new Set()
  const feeds = records.map((record, index) => {
    try {
      const feed = readFeed(record, index, model.legacy_feed_ids?.[index])
      if (ids.has(feed.id)) throw new Error('订阅标识重复。')
      ids.add(feed.id)
      return feed
    } catch (error) {
      throw new Error(`第 ${index + 1} 条订阅：${error.message}`)
    }
  })
  return { enabled: model.enabled === true, feeds, ...historyConfig(model) }
}

export function createFeed(downloader = '') {
  // getRandomValues also works when MoviePilot is served over HTTP on a LAN.
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 15) | 64
  bytes[8] = (bytes[8] & 63) | 128
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return readFeed({ id: `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`, name: '', downloader }, 0)
}

export function feedTags(feed, downloaderType) {
  return feed.tags ?? (downloaderType === 'qbittorrent' ? 'MoviePilot,RSS' : '')
}

export function feedHostname(value) {
  if (!/^https?:\/\/[^/?#\\\s]/i.test(String(value).trim())) return ''
  try { return new URL(value).hostname } catch { return '' }
}

function integerInRange(value, min, max) {
  if (typeof value === 'string' && value.trim()) value = Number(value)
  return Number.isInteger(value) && value >= min && value <= max
}

export function feedErrors(feed) {
  const errors = {}
  if (!feed.name?.trim()) errors.name = '请输入订阅名称'
  if (!feedHostname(feed.url)) errors.url = '请输入完整的 HTTP 或 HTTPS 地址'
  if (!integerInRange(feed.interval_minutes, 1, 525600)) errors.interval_minutes = '请输入 1 至 525600 的整数分钟'
  if (!integerInRange(feed.retry_count, 0, 100)) errors.retry_count = '请输入 0 至 100 的整数次数'
  if (!integerInRange(feed.retry_interval_minutes, 1, 525600)) errors.retry_interval_minutes = '请输入 1 至 525600 的整数分钟'
  if (!feed.downloader?.trim()) errors.downloader = '请选择下载器实例'
  const path = feed.save_path?.trim()
  if (path && !path.startsWith('/')) errors.save_path = '请输入以 / 开头的绝对目录'
  for (const [field, value] of Object.entries(feed)) {
    const values = Array.isArray(value) ? value : [value]
    if (values.some(item => typeof item === 'string' && item.includes('\0'))) errors[field] = '请移除无效的空字符'
  }
  return errors
}

export function saveConfig(draft) {
  const feeds = draft.feeds.map((feed, index) => {
    const [error] = Object.values(feedErrors(feed))
    if (error) throw new Error(`第 ${index + 1} 条订阅：${error}`)
    return readFeed({ ...feed, interval_minutes: Number(feed.interval_minutes),
      retry_count: Number(feed.retry_count), retry_interval_minutes: Number(feed.retry_interval_minutes) }, index)
  })
  return { enabled: draft.enabled, feeds, ...historyConfig(draft) }
}
