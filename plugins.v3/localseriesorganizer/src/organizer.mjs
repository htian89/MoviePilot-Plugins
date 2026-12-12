export const MASK = '••••••••'
const taskDefaults = {
  name: '', source: '', target: '', transfer: 'link', compat: 'original', extensions: [],
  root_show: '', interval: 0, backup_days: 30, ordering:'rules', art: 'local', ai_theme: '', ai_episodes: false, ai_limit: 3, art_locked: false,
}

export function newTask() {
  const id = globalThis.crypto?.randomUUID?.() || 'task-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2)
  return { id, ...taskDefaults, extensions: '' }
}

export function readConfig(model = {}) {
  if (!model || typeof model !== 'object' || Array.isArray(model) || ('tasks' in model && !Array.isArray(model.tasks))) {
    throw Error('任务配置格式异常，请重新打开配置并检查插件版本。')
  }
  const seen = new Set()
  const tasks = (model.tasks || []).map(task => {
    if (!task?.id || seen.has(task.id) || (task.extensions != null && !Array.isArray(task.extensions))) {
      throw Error('任务配置缺少有效标识，或扩展名格式异常。')
    }
    seen.add(task.id)
    return { ...taskDefaults, ...task, extensions: (task.extensions || []).join(', ') }
  })
  return {
    tasks, ai_url: model.ai_url || '', ai_model: model.ai_model || '', ai_key: model.ai_key ? MASK : '',
    order_ai_url: model.order_ai_url || '', order_ai_model: model.order_ai_model || '', order_ai_key: model.order_ai_key ? MASK : '',
  }
}

function extensionList(value) {
  const tokens = (Array.isArray(value) ? value.join(',') : String(value || '')).toLowerCase().split(/[\s,，、;；]+/)
  return [...new Set(tokens.filter(Boolean).map(s => '.' + s.replace(/^\.+/, '')))]
}

export const usesAI = config => Boolean(config?.tasks?.some(task => task.art === 'ai'))
export const usesOrderAI = config => Boolean(config?.tasks?.some(task => task.ordering === 'ai'))
const validLimit = n => Number.isInteger(Number(n)) && Number(n) >= 0

export function configPayload(draft, saved = draft) {
  const provider = usesAI(draft) ? draft : saved
  const orderProvider = usesOrderAI(draft) ? draft : saved
  return {
    tasks: draft.tasks.map(task => ({
      ...task, name: task.name.trim(), source: task.source.trim(), target: task.target.trim(),
      root_show: task.root_show.trim(), ai_theme: task.ai_theme.trim(), interval: Number(task.interval), backup_days: Number(task.backup_days ?? 30),
      ai_limit: Number(task.art !== 'ai' && !validLimit(task.ai_limit)
        ? (saved.tasks || []).find(old => old.id === task.id && validLimit(old.ai_limit))?.ai_limit ?? taskDefaults.ai_limit
        : task.ai_limit), extensions: extensionList(task.extensions),
    })),
    ai_url: provider.ai_url.trim(), ai_model: provider.ai_model.trim(), ai_key: provider.ai_key,
    order_ai_url: (orderProvider.order_ai_url || '').trim(), order_ai_model: (orderProvider.order_ai_model || '').trim(),
    order_ai_key: orderProvider.order_ai_key || '',
  }
}

function directory(path) {
  const parts = []
  for (const part of path.trim().split('/')) {
    if (part === '..') parts.pop()
    else if (part && part !== '.') parts.push(part)
  }
  return '/' + parts.join('/')
}
const overlaps = (a,b) => a === b || a.startsWith(b + '/') || b.startsWith(a + '/')
export function configIssue(draft, previousUrl, previousOrderUrl = '') {
  const paths = []
  for (const task of draft.tasks) {
    const issue = (field, text) => ({ id: task.id, field, text })
    if (!task.name.trim()) return issue('name', '请填写任务名称。')
    for (const [field, label] of [['source', '源目录'], ['target', '目标目录']]) {
      if (!task[field].trim().startsWith('/')) return issue(field, '请填写' + label + '在 MoviePilot 容器内的绝对路径。')
    }
    const source = directory(task.source)
    const target = directory(task.target)
    if (source === '/') return issue('source', '源目录须为具体的资料目录。')
    if (target === '/' || overlaps(source, target)) return issue('target', '请选择与源目录分开的具体目标目录。')
    if (paths.some(p => overlaps(source, p.target))) return issue('source', '源目录与其他任务的目标目录重叠。')
    if (paths.some(p => overlaps(target, p.source))) return issue('target', '目标目录与其他任务的源目录重叠。')
    paths.push({source,target})
    if (!validLimit(task.backup_days ?? 30)) return issue('backup_days','备份保留天数须为非负整数。')
    if (!Number.isInteger(Number(task.interval)) || Number(task.interval) < 0) return issue('interval','定时间隔须为 0 或正整数。')
    if (task.art === 'ai') {
      if (!task.ai_theme.trim()) return issue('ai_theme','请填写 AI 出图主题词。')
      if (!validLimit(task.ai_limit)) return issue('ai_limit','出图上限须为非负整数。')
    }
    if (!extensionList(task.extensions).every(ext => /^\.[a-z0-9]+$/.test(ext))) return issue('extensions','扩展名仅包含字母或数字，用逗号分隔。')
  }
  if (usesAI(draft)) {
    if (!/^https?:\/\/[^\s]+$/i.test(draft.ai_url.trim())) return {field:'ai_url', text:'请输入完整的 HTTP 或 HTTPS 图像服务地址。'}
    if (!draft.ai_model?.trim()) return {field:'ai_model', text:'请输入图像模型。'}
    if (draft.ai_key === MASK && draft.ai_url.trim() !== (previousUrl || '').trim()) {
      return {field:'ai_key', text:'服务地址已更改，请输入新地址使用的密钥，或清除已保存的密钥。'}
    }
  }
  if (usesOrderAI(draft)) {
    if (!/^https?:\/\/[^\s]+$/i.test((draft.order_ai_url || '').trim())) return {field:'order_ai_url', text:'请输入完整的 HTTP 或 HTTPS 排序文本服务地址。'}
    if (!draft.order_ai_model?.trim()) return {field:'order_ai_model', text:'请输入排序文本模型。'}
    if (draft.order_ai_key === MASK && draft.order_ai_url.trim() !== (previousOrderUrl || '').trim()) {
      return {field:'order_ai_key', text:'排序服务地址已更改，请输入新地址使用的密钥，或清除已保存的密钥。'}
    }
  }
  return null
}

const states = {
  ready:['待整理','ready'], new:['待整理','ready'], renamed:['已识别改名','ready'], repair:['待修复','ready'],
  changed:['待更新','ready'], review:['待确认','review'], conflict:['冲突','review'], ambiguous:['待确认','review'],
  existing:['已整理','existing'], unchanged:['已整理','existing'], missing:['源文件缺失','other'],
  skip:['已跳过','other'], skipped:['已跳过','other'], blocked:['无法整理','other'], error:['失败','other'],
}
export function rowState(row) {
  if (row.status === 'duplicate') {
    const label = row.duplicate_blocked === true ? '重复待核对' : row.duplicate_registered === true ? '重复已登记' : row.duplicate_registered === false ? '重复待登记' : '重复状态未确认'
    return {label,category:'duplicate'}
  }
  if (row.status === 'existing' && row.retry_reason) return {label:'待补齐',category:'ready'}
  if (row.status === 'ready' && row.previous_dest && row.previous_dest !== row.dest) return {label:'待改名',category:'ready'}
  const [label, category] = states[row.status] || [row.status || '未识别', 'other']
  return { label, category }
}

export const directoryStateLabels = {done:'已整理',pending:'待整理',conflict:'冲突',review:'待核对',missing:'源文件缺失',
    skipped:'已跳过',error:'失败',duplicate_done:'重复已登记',duplicate_pending:'重复待登记',
    duplicate_review:'重复待核对',unassigned:'未归属附件'}

export function directorySummary(summary) {
  if (!summary) return {label:'未扫描',detail:'',complete:false}
  const entries = Object.entries(summary.counts).filter(([,count]) => count > 0)
  const complete = !summary.stale && entries.length > 0 && entries.every(([key]) => key === 'done' || key === 'duplicate_done')
  const label = summary.stale ? '待复查' : complete ? '全部已整理' : entries.length ? '' : '无可整理项目'
  const detail = entries.map(([key,count]) => (directoryStateLabels[key] || key) + ' ' + count).join(' · ')
  return {label,detail,complete}
}
export const rowNeedsReview = row => rowState(row).category === 'review' || (row.status === 'duplicate' && row.duplicate_blocked === true)
export const canPublish = row => row.status === 'ready' || row.status === 'existing' || (row.status === 'duplicate' && row.duplicate_registered === false && row.duplicate_blocked !== true)
export const actionLabels = { link: '硬链接', hardlink:'硬链接', link_copy:'硬链接，失败时复制', copy:'复制', remux:'换封装', transcode:'转换编码', original:'原封装', skip:'跳过', duplicate:'重复忽略（仅登记）', existing:'复用已有文件' }
export const runKinds = { preview:'扫描预览', retry_preview:'重试预览', execute:'执行整理', prepare_covers:'生成封面预览', rollback:'撤销整理', test_image:'测试图像服务', artwork:'生成图片', art_replace:'更换图片', scheduled:'定时整理' }
export const runStates = {running:'进行中', done:'已完成', error:'失败', cancelled:'已取消', queued:'等待中', interrupted:'已中断'}
export function numbered(row) {
  const pad = n => String(n).padStart(2, '0')
  return row.season != null && row.episode > 0 ? 'S' + pad(row.season) + 'E' + pad(row.episode) : '待分配'
}
export function byteSize(bytes) {
  if (!Number.isFinite(Number(bytes))) return '—'
  const n = Math.max(0, Number(bytes))
  const i = n < 1 ? 0 : Math.min(5, Math.floor(Math.log(n)/Math.log(1024)))
  return Number((n / 1024 ** i).toFixed(1)) + ' ' + ['B','KiB','MiB','GiB','TiB','PiB'][i]
}
export function groupRows(rows) {
  const shows = new Map()
  for (const row of rows) {
    if (!shows.has(row.show)) shows.set(row.show, new Map())
    const seasons = shows.get(row.show)
    if (!seasons.has(row.season)) seasons.set(row.season, [])
    seasons.get(row.season).push(row)
  }
  return Array.from(shows, ([name, groups]) => {
    const seasons = Array.from(groups, ([number, rows]) => ({number,rows})).sort((a,b) => a.number-b.number)
    const states = new Map()
    let complete = true
    let count = 0
    for (const season of seasons) {
      for (const row of season.rows) {
        const {label,category} = rowState(row)
        if (!states.has(label)) states.set(label,{label,category,count:0})
        states.get(label).count++
        count++
        const registered = row.status === 'duplicate' && row.duplicate_registered === true && row.duplicate_blocked !== true
        if (category !== 'existing' && !registered) complete = false
      }
    }
    return {name,seasons,count,seasonCount:seasons.filter(s => s.number != null).length,states:[...states.values()],complete}
  })
}
export function apiData(response) {
  const data = response?.data ?? response
  if (response?.success === false || data?.ok === false || data?.error) throw Error(data?.error || response?.message || '请求失败，请重试。')
  return data
}
export function displayValue(item) {
  if (item == null || item === '') return '—'
  if (Array.isArray(item)) return item.map(displayValue).join('、')
  if (typeof item === 'object') return Object.entries(item).map(([key, value]) => key + ' ' + displayValue(value)).join(' · ')
  return String(item)
}

const resultLabels = { renamed_directories:'已按剧名整理目录', downloading:'未下载完成，已跳过', paused_directories:'旧版暂停目录', written:'已写入', existing:'已存在', skipped:'跳过', failed:'失败', generated:'已生成', removed:'已撤销', restored:'已恢复', kept:'保留', processed:'已处理', attachments_planned:'附件计划', attachments_written:'附件已写入', attachments_existing:'附件已存在', attachments_failed:'附件失败', standalone_planned:'独立资料计划', standalone_written:'独立资料已写入', standalone_existing:'独立资料已存在', standalone_failed:'独立资料失败', duplicates_planned:'重复计划', duplicates_recorded:'重复已登记', duplicates_existing:'重复已有', duplicates_failed:'重复登记失败' }
export function resultSummary(result) {
  return Object.entries(result || {}).filter(([key,n]) => resultLabels[key] && Number.isFinite(n)).map(([key,n]) => resultLabels[key] + ' ' + n).join(' · ')
}

export function coverRefreshScope(show, season) {
  show = show.trim()
  if (season === '') return show ? {show} : {}
  const n = Number(season)
  return show && Number.isInteger(n) && n >= 0 ? {show,season:n} : null
}

export const mappingKinds = {media:'视频',duplicate:'重复忽略',attachment:'资料',standalone:'独立资料',subtitle:'字幕',nfo:'分集 NFO',shared:'剧季 NFO',art:'图片'}
export function mappingQuery(taskId, filters, page = 1, pageSize = 50) {
  const payload = {task_id:taskId,page,page_size:pageSize}
  if (filters.show) payload.show = filters.show
  if (filters.season !== '' && filters.season != null) payload.season = Number(filters.season)
  if (filters.kind) payload.kind = filters.kind
  if (filters.query?.trim()) payload.query = filters.query.trim()
  return payload
}

function mappingPath(root, relative) {
  if (!relative) return ''
  return root ? root.replace(/\/+$/, '') + '/' + relative : relative
}
export function mappingPaths(row, roots) {
  const relation = {
    exact:row.source_root ? '已记录源文件' : '已登记相对路径', inferred:'推测源文件（未确认）',
    related:'关联视频（非直接来源）', none:'未记录来源或生成文件',
  }[row.source_kind] || '来源未知'
  const source = ['exact','inferred'].includes(row.source_kind) ? mappingPath(row.source_root || roots.source_root,row.source_rel) : ''
  const owner = mappingPath(row.owner_root || roots.source_root,row.owner_rel || (row.source_kind === 'related' ? row.source_rel : ''))
  const duplicate = row.kind === 'duplicate'
  return {
    source, owner, target:duplicate && row.duplicate_valid !== true ? '' : mappingPath(roots.target_root,row.dest), relation,
    ...(duplicate ? {canonicalTarget:mappingPath(roots.target_root,row.canonical_dest)} : {}),
    sourceNote:source && !row.source_root ? (roots.source_root ? '源目录按当前任务推算' : '历史源目录未记录') : '',
    ownerNote:owner && !row.owner_root ? (roots.source_root ? '关联视频源目录按当前任务推算' : '关联视频历史源目录未记录') : '',
  }
}

export function previewRows(preview) {
  return [...(preview.rows || []), ...(preview.standalone_files || []).map(row => ({...row,isStandalone:true}))]
}

export function executionCounts(preview, scope = {}) {
  const counts = {count:0,existing:0,standaloneCount:0,standaloneExisting:0,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:0}
  for (const row of previewRows(preview)) {
    if ((scope.show !== undefined && row.show !== scope.show)
      || (scope.season !== undefined && row.season !== scope.season)
      || (scope.episode !== undefined && (row.isStandalone || row.episode !== scope.episode))) continue
    if (row.status === 'duplicate') {
      if (row.duplicate_blocked === true) counts.duplicateBlocked++
      else if (row.duplicate_registered === true) counts.duplicateRegistered++
      else if (row.duplicate_registered === false) counts.duplicatePending++
      continue
    }
    if (!canPublish(row)) continue
    if (row.status === 'ready') {
      counts.count++
      if (row.isStandalone) counts.standaloneCount++
    } else {
      counts.existing++
      if (row.isStandalone) counts.standaloneExisting++
    }
  }
  return counts
}

export function previewRequest(taskId, options = {}, retryOnly = false) {
  return {
    route:retryOnly ? 'retry_preview' : 'preview',
    payload:{task_id:taskId,overrides:options.overrides || {},reorder:!retryOnly && Boolean(options.reorder),
      ...(options.source_dir != null && {source_dir:options.source_dir})},
  }
}

export function editOverride(edit) {
  if (edit.skip) return {skip:true}
  const show = edit.show.trim()
  const season = Number(edit.season)
  const episode = Number(edit.episode)
  if (!show || !Number.isInteger(season) || season < 0 || !Number.isInteger(episode) || episode < 1) return null
  const rawTitle = edit.title ?? ''
  if (typeof rawTitle !== 'string') return null
  const title = rawTitle.trim()
  if ([...title].length > 512 || /[\/\\\p{Cc}]/u.test(rawTitle) || title === '.' || title === '..') return null
  return {show,season,episode,skip:false,accept:true,...(title ? {title} : {})}
}

export function previewApproval(row, draft, original) {
  if (row.status !== 'conflict' || row.can_accept_current !== true || row.isStandalone || row.season == null) return null
  if (draft && JSON.stringify(draft) !== JSON.stringify(original)) return null
  return editOverride({show:row.show || '', season:row.season, episode:row.episode, title:row.decision?.title})
}

export function artworkScope(show, season, confirmed) {
  if (season !== '' && typeof season !== 'number') return null
  const scope = coverRefreshScope(show,season)
  if (!scope || !show) return scope
  if (confirmed?.show !== show || !confirmed.shows.some(item => item.show === show)) return null
  if (season !== '' && !confirmed.seasons.some(item => item.season === scope.season)) return null
  return {...scope,show}
}

export function artworkQuery(taskId, show = '') {
  return {...mappingQuery(taskId,{show,kind:'media'},1,1),facet_kind:'media'}
}

export function snapshotNotice(snapshot) {
  const date = typeof snapshot?.snapshot_at === 'string' ? new Date(snapshot.snapshot_at) : null
  const time = date && !Number.isNaN(date.valueOf()) ? date.toLocaleString('zh-CN',{hour12:false}) : ''
  if (snapshot?.stale === true) {
    return {stale:true,text:'整理清单正在写入；当前为'+(time ? ' '+time+' 的' : '')+'最近已提交快照，刷新可获取新记录。'}
  }
  return time ? {stale:false,text:'快照读取时间 '+time} : null
}

export function posterMutationBlocked({busy,locked,contextReadOnly,readFailed,snapshot,imageKind}) {
  return Boolean(imageKind === 'fanart' || busy || locked || contextReadOnly || readFailed || snapshot?.read_only === true || snapshot?.stale === true)
}

export function posterViewRequest(taskId, target) {
  const body = {task_id:taskId,...target}
  if (target.season == null && target.episode == null) body.pair = true
  return body
}

export function aiReviewBlockers(preview, scope = {}) {
  if (preview?.ai_review_required !== true) return []
  return previewRows(preview).filter(row => row.ai_unresolved === true
    && (!scope.show || !row.show || row.show === scope.show)
    && (scope.season == null || !row.show || row.ai_scope_unknown === true || row.season === scope.season)
    && (scope.episode == null || !row.isStandalone && (!row.episode || row.episode === scope.episode)))
}

export function aiReviewFilter(preview, scope = {}) {
  const blockers = aiReviewBlockers(preview,scope)
  if (blockers.some(row=>!row.show)) return {show:'',season:''}
  return {show:scope.show || '',season:blockers.some(row=>row.ai_scope_unknown === true) ? '' : scope.season ?? ''}
}

export function titleWarnings(name) {
  const warnings = []
  if ([...name].length > 10) warnings.push('超过 10 个字')
  if (/\p{Nd}/u.test(name)) warnings.push('含阿拉伯数字')
  if (/[^\p{L}\p{M}\p{N}]/u.test(name)) warnings.push('含空格或特殊字符')
  return warnings
}

export function executionDirectories(preview, scope) {
  const keys = new Set()
  for (const row of [...preview.rows, ...(preview.standalone_files || [])]) {
    if ((scope.show && scope.show !== row.show) || (scope.season != null && scope.season !== row.season)
      || (scope.episode != null && scope.episode !== row.episode)) continue
    keys.add(row.rel.includes('/') ? row.rel.split('/')[0] : '')
  }
  if (preview.source_dir && !scope.show) keys.add(preview.source_dir)
  return Object.entries(preview.directory_names || {}).filter(([key]) => keys.has(key))
    .map(([key,info]) => ({key,...info,name:info.current}))
}

export function reviewTitle(entry) {
  const name = entry.name.trim()
  const oldNames = entry.previous || []
  const reasons = [...new Set([...titleWarnings(entry.folder), ...titleWarnings(name)])]
  const rename = entry.organized && (name !== entry.current || oldNames.some(old => old !== name))
  const invalid = !name || name.startsWith('.') || /[\/\\\p{Cc}\p{Cs}]/u.test(name)
  return {reasons, rename, invalid}
}
