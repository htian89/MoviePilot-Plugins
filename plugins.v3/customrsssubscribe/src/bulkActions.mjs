const validId = id => Number.isSafeInteger(id) && id > 0
const validGeneration = value => Number.isSafeInteger(value) && value >= 0
const fullHash = hash => typeof hash === 'string' && /^(?:[a-f\d]{40}|[a-f\d]{64})$/i.test(hash.trim())
const skipped = message => ({ status: 'skipped', message })
const satisfied = message => ({ status: 'satisfied', message })

export function taskDeleteReason(item) {
  if (!item) return ''
  if (item.task_removed_at) return '该任务已自动移除，只能删除记录。'
  if (item.task_identity_unconfirmed) return '提交时未能确认下载器中的原任务，只能删除记录。'
  if (!fullHash(item.torrent_hash)) return '缺少完整种子哈希，只能删除记录。'
  if (typeof item.downloader !== 'string' || !item.downloader.trim() || !validGeneration(item.task_generation)) {
    return '缺少下载器或任务标识，只能删除记录。'
  }
  return ''
}

function validPreviewField(value) {
  return typeof value === 'string' && value.trim() && !/(?:\w+:\/\/|magnet:\?|[?&][^\s&=]+=|[\r\n])/i.test(value)
}

export function validTaskPreview(target) {
  if (typeof target?.confirmation !== 'string' || !target.confirmation.trim()) return false
  if (target.status === 'missing') return true
  return target.status === 'present' && validPreviewField(target.name) && validPreviewField(target.save_path) &&
    Number.isSafeInteger(target.added_at) && target.added_at > 0 && Number.isFinite(new Date(target.added_at * 1000).valueOf())
}

export function safeApiDetail(reason) {
  const body = reason?.response?.data ?? reason?.data ?? reason?.response ?? reason
  const detail = body?.detail
  // Plugin diagnostics are short Chinese sentences. Discard arbitrary host errors, URLs, tokens and paths.
  return typeof detail === 'string' && /^[\p{Script=Han}，。；、！？（）]{1,120}$/u.test(detail) ? detail : ''
}

function disposition(item, view, action, mode) {
  if (!validId(item.id)) return skipped('记录编号无效，请刷新列表。')
  if (view === 'history' && action === 'delete') {
    if (!validGeneration(item.task_generation)) return skipped('缺少任务版本，请刷新运行历史后重试。')
    if (mode === 'record') return { status: 'ready', message: '仅删除这条历史记录。' }
    const reason = taskDeleteReason(item)
    if (reason) return skipped(reason)
    if (item.needs_task_preview !== 0 && item.needs_task_preview !== false) {
      return { status: 'preview', message: '正在核对下载器中的任务…' }
    }
    return { status: 'ready', message: mode === 'task_files' ? '移除任务并请求删除下载文件。' : '移除任务，保留下载文件。' }
  }
  if (view === 'history' && action === 'remove' && !validGeneration(item.task_generation)) {
    return skipped('缺少任务版本，请刷新运行历史后重试。')
  }
  if (view === 'favorites' && action === 'redownload') {
    if (!fullHash(item.torrent_hash)) return skipped('缺少完整种子哈希，无法校验重新下载的资源。')
    if (['submitting', 'uncertain'].includes(item.replay_status)) return skipped('上次提交正在处理或结果待确认，请先核对下载器中的任务。')
  }
  return { status: 'ready', message: '' }
}

export function buildBulkPlan(items, view, action, mode) {
  return items.map(row => {
    const item = { ...row }
    return { item, reviewed: false, preview: null, ...disposition(item, view, action, mode) }
  })
}

export async function readTaskPreview(api, pluginId, item, mode) {
  try {
    const response = await api.get(`plugin/${pluginId}/history/${item.id}/task`, {
      params: { generation: item.task_generation }, feedback: 'silent',
    })
    const target = response?.data ?? response
    if (response?.success === false || !validTaskPreview(target)) throw response
    if (target.status === 'missing' && mode === 'task_files') return skipped('下载器中没有该任务，无法通过下载器删除文件。')
    return { status: 'review', reviewed: false, preview: { ...target, id: item.id, generation: item.task_generation },
      message: target.status === 'missing' ? '下载器中未找到任务，确认后仅清除所选记录。' : '旧记录需要核对当前任务。' }
  } catch (error) {
    return skipped(safeApiDetail(error) || '无法核对原任务，请检查下载器后重试。')
  }
}

function confirmed(entry) {
  return entry.reviewed && entry.preview?.id === entry.item.id && entry.preview.generation === entry.item.task_generation
}

async function mutate(api, pluginId, view, action, mode, entry) {
  const { item, preview } = entry
  const base = `plugin/${pluginId}`
  const options = { feedback: 'silent' }
  let response
  if (action === 'save') {
    response = await api.put(`${base}/history/${item.id}/favorite`, null, options)
  } else if (action === 'remove') {
    const path = view === 'history' ? `history/${item.id}/favorite?generation=${item.task_generation}` : `favorites/${item.id}`
    response = await api.delete(`${base}/${path}`, options)
  } else if (action === 'redownload') {
    response = await api.post(`${base}/favorites/${item.id}/redownload`, null, options)
  } else if (action === 'delete') {
    const query = new URLSearchParams({ mode, generation: String(item.task_generation) })
    if (entry.status === 'review') query.set('confirmation', preview.confirmation)
    response = await api.delete(`${base}/history/${item.id}/selected?${query}`, options)
  }
  const data = response?.data ?? response
  if (response?.success === false || data?.success !== true) throw response
  if (action === 'save' && !validId(data.favorite_id)) throw response
  if (view === 'history' && action === 'remove') {
    if (data.deleted === 0) return satisfied('当前未收藏。')
    if (data.deleted !== 1) throw response
  }
  if (action === 'delete') {
    if (![0, 1].includes(data.deleted)) throw response
    if (mode !== 'record' && !(data.deleted ? ['removed', 'missing'] : ['record_missing']).includes(data.task_status)) throw response
    if (!data.deleted) return satisfied('历史记录已不存在。')
    if (data.task_status === 'missing' && mode === 'task_files') throw response
    if (data.task_status === 'missing') return { status: 'success', message: '已删除记录，下载器中未找到该任务。' }
  }
  const message = action === 'save' ? '已收藏。' : action === 'remove' ? '已取消收藏。'
    : action === 'redownload' ? (data.reused ? '已复用下载器中的现有任务。' : '已提交重新下载。')
    : mode === 'record' ? '已删除所选记录。' : mode === 'task' ? '已删除记录并移除任务，保留下载文件。' : '已删除记录并请求下载器移除任务和文件。'
  return { status: 'success', message }
}

function failureMessage(error, action, mode) {
  const detail = safeApiDetail(error)
  if (detail) return detail
  if (action === 'redownload') return '未能确认重新下载结果，请先核对下载器中的任务。'
  if (action === 'delete' && mode !== 'record') return '未能确认删除结果，请先核对下载器中的任务和文件。'
  if (action === 'delete' && (error?.response?.status ?? error?.status) === 404) return '服务未找到所选记录的删除接口或记录，请检查插件版本并刷新。'
  return '操作未能确认，请刷新后重试。'
}

export async function runBulkAction({ api, pluginId, view, action, mode, entries, stopped, onStart, onResult }) {
  for (const entry of entries) {
    let result
    if (stopped()) result = skipped('已停止，未发送请求。')
    else if (entry.status === 'skipped') result = entry
    else if (entry.status === 'preview' || (entry.status === 'review' && !confirmed(entry))) result = skipped('尚未核对确认该任务。')
    else {
      onStart?.(entry.item)
      try {
        result = await mutate(api, pluginId, view, action, mode, entry)
      } catch (error) {
        result = { status: 'failed', message: failureMessage(error, action, mode) }
      }
    }
    onResult({ id: entry.item.id, title: entry.item.title, status: result.status, message: result.message })
  }
}
