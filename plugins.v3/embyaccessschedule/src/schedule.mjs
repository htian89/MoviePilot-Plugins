export const weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

export function accountKey(account) {
  return JSON.stringify([account.server_id, account.user_id])
}

export function accountOptions(accounts, rules) {
  const used = new Set(rules.map(accountKey))
  return accounts.filter(account => !used.has(accountKey(account))).map(account => ({
    title: account.name + ' · ' + account.server,
    value: account,
  }))
}

function identity(account) {
  const fields = ['server', 'server_id', 'user_id', 'name']
  if (!fields.every(field => typeof account?.[field] === 'string' && account[field].trim())) {
    throw new Error('受管账号资料不完整，请重新打开配置。')
  }
  return Object.fromEntries(fields.map(field => [field, account[field]]))
}

export function newRule(account) {
  return { ...identity(account), week: Array.from({ length: 7 }, () => [[0, 1440]]) }
}

function validRange(start, end) {
  return Number.isInteger(start) && Number.isInteger(end) && 0 <= start && start < end && end <= 1440
}

function mergeIntervals(intervals) {
  const merged = []
  for (const [start, end] of [...intervals].sort((a, b) => a[0] - b[0])) {
    const last = merged[merged.length - 1]
    if (last && start <= last[1]) last[1] = Math.max(last[1], end)
    else merged.push([start, end])
  }
  return merged
}

function normalizeWeek(week) {
  const error = '已保存的时段格式无效，请核对原配置。'
  if (!Array.isArray(week) || week.length !== 7) throw new Error(error)
  const legacy = typeof week[0] === 'string'
  return Array.from(week, row => {
    if (legacy) {
      if (typeof row !== 'string' || !/^[01]{48}$/.test(row)) throw new Error(error)
      return Array.from(row.matchAll(/1+/g), match =>
        [match.index * 30, (match.index + match[0].length) * 30])
    }
    if (!Array.isArray(row)) throw new Error(error)
    for (const interval of row) {
      if (!Array.isArray(interval) || interval.length !== 2 || !validRange(...interval)) throw new Error(error)
    }
    return mergeIntervals(row)
  })
}

export function configPayload(config) {
  if (typeof config?.enabled !== 'boolean' || !Array.isArray(config.rules)) {
    throw new Error('未能读取完整配置，请关闭后重新打开。')
  }
  const keys = new Set()
  const rules = config.rules.map(rule => {
    const account = identity(rule)
    const key = accountKey(account)
    if (keys.has(key)) throw new Error('配置中有重复账号，请核对原配置。')
    keys.add(key)
    return { ...account, week: normalizeWeek(rule.week) }
  })
  return { enabled: config.enabled, rules }
}

function bound(index, max) {
  return Math.max(0, Math.min(max, index))
}

export function cellAt(bounds, x, y) {
  return {
    day: bound(Math.floor((y - bounds.top) * 7 / bounds.height), 6),
    slot: bound(Math.floor((x - bounds.left) * 48 / bounds.width), 47),
  }
}

export function rectangleRange(start, end) {
  const top = Math.min(start.day, end.day)
  const bottom = Math.max(start.day, end.day)
  return {
    days: Array.from({ length: bottom - top + 1 }, (_, index) => top + index),
    start: Math.min(start.slot, end.slot) * 30,
    end: (Math.max(start.slot, end.slot) + 1) * 30,
  }
}

export function paintRectangle(week, start, end) {
  const range = rectangleRange(start, end)
  const draft = normalizeWeek(week)
  const segments = cellSegments(draft[start.day], start.slot)
  const allow = segments.some(segment => !segment.allowed)
  return editRange(draft, range.days, range.start, range.end, allow)
}

export function setTimeRange(week, days, start, end, bit) {
  if (!validRange(start, end) || !Array.isArray(days) ||
    !days.every(day => Number.isInteger(day) && 0 <= day && day < 7) || !['1', '0'].includes(bit)) {
    throw new Error('时段设置无效，请核对星期和起止时间。')
  }
  return editRange(normalizeWeek(week), days, start, end, bit === '1')
}

function editRange(week, days, start, end, allow) {
  return week.map((row, day) => {
    if (!days.includes(day)) return row
    if (allow) return mergeIntervals([...row, [start, end]])
    const remaining = []
    for (const [from, to] of row) {
      if (from < start) remaining.push([from, Math.min(start, to)])
      if (end < to) remaining.push([Math.max(end, from), to])
    }
    return remaining
  })
}

export function cellSegments(dayIntervals, slot) {
  const start = slot * 30
  const end = start + 30
  const segments = []
  let cursor = start
  for (const [from, to] of dayIntervals) {
    if (to <= start) continue
    if (from >= end) break
    const clippedStart = Math.max(start, from)
    if (cursor < clippedStart) segments.push({ start: cursor, end: clippedStart, allowed: false })
    cursor = Math.min(end, to)
    segments.push({ start: clippedStart, end: cursor, allowed: true })
  }
  if (cursor < end) segments.push({ start: cursor, end, allowed: false })
  return segments
}

export function describeRange(days, start, end) {
  const names = weekdays.filter((_, day) => days.includes(day))
  const first = Math.min(...days)
  const last = Math.max(...days)
  const label = names.length > 1 && names.length === last - first + 1
    ? weekdays[first] + '至' + weekdays[last]
    : names.join('、')
  return label + ' ' + timeLabel(start) + '–' + timeLabel(end)
}

export function timeLabel(minute) {
  return String(Math.floor(minute / 60)).padStart(2, '0') + ':' + String(minute % 60).padStart(2, '0')
}

export function statusResult(response) {
  const data = response?.data ?? response
  const error = typeof data?.error === 'string' ? data.error : ''
  if (!Array.isArray(data?.rows)) throw new Error(error || '账号状态读取失败，请重试。')
  return { rows: data.rows, error }
}
