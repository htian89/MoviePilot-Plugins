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

function notificationFlag(value, fallback) {
  if (value === undefined) return fallback
  if (typeof value !== 'boolean') throw new Error('通知开关格式有误。')
  return value
}

function notificationConfig(config) {
  return {
    notify: notificationFlag(config.notify, false),
    daily_notify: notificationFlag(config.daily_notify, false),
    daily_time: config.daily_time === undefined ? '10:00' : config.daily_time,
  }
}

export function dailyTimeError(value) {
  return typeof value === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value)
    ? '' : '请输入 00:00 至 23:59 之间的时间（HH:mm）。'
}

const pauseThresholdError = '请输入 0 至 8388607 之间的数字（GiB），可填小数。'

function pauseThreshold(value = 100) {
  if (typeof value === 'string') {
    const input = value.trim()
    if (!input) return 0
    if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(input)) return null
    value = Number(input)
  }
  return Number.isFinite(value) && value >= 0 && value <= 8388607 ? value : null
}

function readFeed(raw, index, legacyId) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('订阅记录格式有误。')
  const {
    id = legacyId, name = `RSS ${index + 1}`, url = '', enabled = true, proxy = false, use_site_ua = false,
    interval_minutes = 5, max_new_per_refresh = 0, auto_remove_hours = 0, remove_missing_content = false, retry_count = 1, retry_interval_minutes = 10,
    whitelist = [], blacklist = [], downloader = '', save_path = '', tags, category = '',
  } = raw
  if (!text(id, '原订阅标识')) throw new Error('无法读取原订阅标识。')
  if (typeof use_site_ua !== 'boolean') throw new Error('使用站点 UA 开关格式有误。')
  if (typeof enabled !== 'boolean' || typeof proxy !== 'boolean') throw new Error('订阅开关或代理设置格式有误。')
  if (typeof interval_minutes !== 'number' && typeof interval_minutes !== 'string') throw new Error('刷新周期格式有误。')
  if (!Number.isInteger(max_new_per_refresh) || max_new_per_refresh < 0 || max_new_per_refresh > 10000) throw new Error('单次新增上限格式有误。')
  const pause_over_gib = pauseThreshold(raw.pause_over_gib)
  if (pause_over_gib === null) throw new Error(pauseThresholdError)
  if (typeof remove_missing_content !== 'boolean') throw new Error('下载内容删除后的清理开关格式有误。')
  if (!Number.isInteger(auto_remove_hours) || auto_remove_hours < 0 || auto_remove_hours > 87600) throw new Error('自动删种时间必须为 0 至 87600 的整数小时。')
  if (typeof retry_count !== 'number' || typeof retry_interval_minutes !== 'number') throw new Error('重试设置格式有误。')
  return {
    id: id.trim(), name: text(name, '订阅名称'), url: text(url, 'RSS 地址'), enabled, proxy, use_site_ua, notify: notificationFlag(raw.notify, true),
    notify_failure: notificationFlag(raw.notify_failure, false),
    interval_minutes, max_new_per_refresh, pause_over_gib, auto_remove_hours, remove_missing_content, retry_count, retry_interval_minutes,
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
  return { enabled: model.enabled === true, ...notificationConfig(model), feeds, ...historyConfig(model) }
}

export function createFeed(downloader = '') {
  // getRandomValues also works when MoviePilot is served over HTTP on a LAN.
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 15) | 64
  bytes[8] = (bytes[8] & 63) | 128
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return readFeed({ id: `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`, name: '', downloader, max_new_per_refresh: 10 }, 0)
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

// Field order and weekday numbering follow MoviePilot's APScheduler.
const cronFields = [
  [0, 59], [0, 23], [1, 31], [1, 12, 'jan feb mar apr may jun jul aug sep oct nov dec'],
  [0, 6, 'mon tue wed thu fri sat sun'],
]

function validCronPart(part, index) {
  const [min, max, names] = cronFields[index]
  if (index === 2 && part === 'last') return true
  const named = /^([a-z]{3})(?:-([a-z]{3}))?$/.exec(part)
  if (named && names) {
    const values = names.split(' ')
    const start = values.indexOf(named[1])
    return start >= 0 && values.indexOf(named[2] ?? named[1]) >= start
  }
  const numeric = /^(?:\*|(\d+)(?:-(\d+))?)(?:\/(\d+))?$/.exec(part)
  if (!numeric) return false
  const start = numeric[1] === undefined ? min : Number(numeric[1])
  const end = numeric[2] === undefined ? max : Number(numeric[2])
  return start >= min && start <= end && end <= max
    && (numeric[3] === undefined || integerInRange(numeric[3], 1, end - start))
}

function refreshPeriod(value) {
  const input = typeof value === 'string' ? value.trim() : value
  if (typeof input === 'number' || (typeof input === 'string' && /^\d+$/.test(input))) {
    return integerInRange(input, 1, 525600) ? Number(input) : null
  }
  if (typeof input !== 'string') return null
  const fields = input.split(/\s+/)
  return fields.length === 5 && fields.every((field, i) =>
    field.toLowerCase().split(',').every(part => validCronPart(part, i))) ? fields.join(' ') : null
}

export function refreshLabel(value) {
  const period = refreshPeriod(value)
  if (typeof period === 'number') return `每 ${period} 分钟`
  return period ? `Cron · ${period}` : '刷新周期待填写'
}

export function runFeedback(response, feedId) {
  const data = response?.data ?? response
  if (response?.success === false || data?.success === false) {
    return { type: 'error', text: '订阅未能执行，请确认已开启自动下载，并已保存此订阅。' }
  }
  const result = data?.results && Object.hasOwn(data.results, feedId) ? data.results[feedId] : null
  if (data?.success !== true || !result || typeof result !== 'object') {
    return { type: 'error', text: '未收到此订阅的执行结果，请查看插件日志。' }
  }
  if (result.skipped) return { type: 'warning', text: '本次未执行，订阅正在读取或配置已变更。' }
  if (result.fetch_failed) return { type: 'error', text: 'RSS 读取失败，请检查订阅地址或插件日志。' }
  if (!Number.isInteger(result.seen) || !Number.isInteger(result.downloaded)) {
    return { type: 'error', text: '未能确认刷新结果，请查看插件日志。' }
  }
  const parts = [`读取 ${result.seen} 条`, `新增下载 ${result.downloaded} 条`]
  for (const [key, label] of [['duplicate', '重复'], ['filtered', '过滤'], ['invalid', '无效'],
    ['held', '超限暂缓'], ['failed', '失败'], ['uncertain', '待确认']]) {
    if (Number.isSafeInteger(result[key]) && result[key] > 0) parts.push(`${label} ${result[key]} 条`)
  }
  return { type: result.held || result.failed || result.uncertain ? 'warning' : 'success', text: parts.join('，') + '。' }
}

export function feedErrors(feed) {
  const errors = {}
  if (!feed.name?.trim()) errors.name = '请输入订阅名称'
  if (!feedHostname(feed.url)) errors.url = '请输入完整的 HTTP 或 HTTPS 地址'
  if (refreshPeriod(feed.interval_minutes) === null) errors.interval_minutes = '请输入 1 至 525600 的整数分钟，或有效的五段 Cron 表达式'
  if (!integerInRange(feed.max_new_per_refresh, 0, 10000)) errors.max_new_per_refresh = '请输入 0 至 10000 的整数条数'
  if (pauseThreshold(feed.pause_over_gib) === null) errors.pause_over_gib = pauseThresholdError
  if (!integerInRange(feed.auto_remove_hours, 0, 87600)) errors.auto_remove_hours = '请输入 0 至 87600 的整数小时'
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
  const notifications = notificationConfig(draft)
  const timeError = dailyTimeError(notifications.daily_time)
  if (timeError) throw new Error(timeError)
  const feeds = draft.feeds.map((feed, index) => {
    const [error] = Object.values(feedErrors(feed))
    if (error) throw new Error(`第 ${index + 1} 条订阅：${error}`)
    return readFeed({ ...feed, interval_minutes: refreshPeriod(feed.interval_minutes),
      auto_remove_hours: Number(feed.auto_remove_hours), max_new_per_refresh: Number(feed.max_new_per_refresh), retry_count: Number(feed.retry_count), retry_interval_minutes: Number(feed.retry_interval_minutes) }, index)
  })
  return { enabled: draft.enabled, ...notifications, feeds, ...historyConfig(draft) }
}
