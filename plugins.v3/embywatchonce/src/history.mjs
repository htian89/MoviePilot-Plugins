// Records are newest first. A renamed Emby user keeps the ID embedded in the tag.
function userId(record) {
  const prefix = 'MP-WatchOnce-'
  return record.tag?.startsWith(prefix) ? record.tag.slice(prefix.length) : ''
}

export function accountKey(record) {
  return JSON.stringify([record.server, userId(record)])
}

export function accountOptions(records) {
  const accounts = new Map()
  for (const row of records) {
    const key = accountKey(row)
    if (!accounts.has(key)) accounts.set(key, row)
  }
  const choices = Array.from(accounts, ([value, row]) => ({ value, title: `${row.server} / ${row.account}`, id: userId(row) }))
  const labels = new Set()
  const ambiguous = new Set()
  for (const { title } of choices) {
    if (labels.has(title)) ambiguous.add(title)
    labels.add(title)
  }
  return choices.map(({ value, title, id }) => ({ value, title: ambiguous.has(title) ? `${title} · ${id}` : title }))
}

export function filterRecords(records, account, search) {
  const terms = (search || '').trim().toLowerCase().split(/\s+/).filter(Boolean)
  return records.filter(row => {
    if (account && accountKey(row) !== account) return false
    const text = [row.title, row.item_id, row.server, row.account, row.tag, row.type, row.mode, row.time_display]
      .join(' ').toLowerCase()
    return terms.every(term => text.includes(term))
  })
}

export function readRecords(result) {
  if (!result?.success || !Array.isArray(result.data)) {
    throw new Error(result?.message || '无法读取打标记录。')
  }
  const seen = new Set()
  for (const row of result.data) {
    if (typeof row?.record_id !== 'string' || !row.record_id || seen.has(row.record_id) ||
        typeof row.title !== 'string' || typeof row.tag !== 'string') {
      throw new Error('打标记录格式异常，请刷新列表。')
    }
    seen.add(row.record_id)
  }
  return result.data
}

export function readReplayResult(response, submitted) {
  const { succeeded, failed } = response?.data || {}
  if (response?.success !== true || !Array.isArray(succeeded) || !Array.isArray(failed)) {
    throw new Error(response?.message || '未收到完整的重播结果。')
  }
  const ids = [...succeeded, ...failed.map(failure => failure?.record_id)]
  const requested = new Map(submitted.map(row => [row.record_id, row]))
  if (ids.length !== requested.size || ids.some(id => !requested.has(id)) || new Set(ids).size !== ids.length) {
    throw new Error('返回的重播结果与所选记录不一致。')
  }
  return {
    succeeded: new Set(succeeded),
    failed: failed.map(({ record_id, message }) => ({
      row: requested.get(record_id), message: typeof message === 'string' && message ? message : '恢复播放失败。',
    })),
  }
}
