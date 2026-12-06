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
  return { ...identity(account), week: Array(7).fill('1'.repeat(48)) }
}

export function configPayload(config) {
  if (typeof config?.enabled !== 'boolean' || !Array.isArray(config.rules)) {
    throw new Error('未能读取完整配置，请关闭后重新打开。')
  }
  const keys = new Set()
  const rules = config.rules.map(rule => {
    const account = identity(rule)
    if (!Array.isArray(rule.week) || rule.week.length !== 7 ||
      !rule.week.every(row => typeof row === 'string' && /^[01]{48}$/.test(row))) {
      throw new Error('已保存的时段格式无效，请核对原配置。')
    }
    const key = accountKey(account)
    if (keys.has(key)) throw new Error('配置中有重复账号，请核对原配置。')
    keys.add(key)
    return { ...account, week: [...rule.week] }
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
    start: Math.min(start.slot, end.slot),
    end: Math.max(start.slot, end.slot) + 1,
  }
}

export function paintRectangle(week, start, end) {
  const range = rectangleRange(start, end)
  const bit = week[start.day][start.slot] === '1' ? '0' : '1'
  return setTimeRange(week, range.days, range.start, range.end, bit)
}

export function setTimeRange(week, days, start, end, bit) {
  return week.map((row, day) => days.includes(day)
    ? row.slice(0, start) + bit.repeat(end - start) + row.slice(end)
    : row)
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

export function timeLabel(slot) {
  return String(Math.floor(slot / 2)).padStart(2, '0') + (slot % 2 ? ':30' : ':00')
}

export function statusResult(response) {
  const data = response?.data ?? response
  const error = typeof data?.error === 'string' ? data.error : ''
  if (!Array.isArray(data?.rows)) throw new Error(error || '账号状态读取失败，请重试。')
  return { rows: data.rows, error }
}
