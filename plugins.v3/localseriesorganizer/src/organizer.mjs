export const MASK = '••••••••'
const taskDefaults = {
  name: '', source: '', target: '', transfer: 'link', compat: 'original', extensions: [],
  root_show: '', interval: 0, art: 'local', ai_theme: '', ai_episodes: false, ai_limit: 3, art_locked: false,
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
  return { tasks, ai_url: model.ai_url || '', ai_model: model.ai_model || '', ai_key: model.ai_key ? MASK : '' }
}

function extensionList(value) {
  const tokens = (Array.isArray(value) ? value.join(',') : String(value || '')).toLowerCase().split(/[\s,，、;；]+/)
  return [...new Set(tokens.filter(Boolean).map(s => '.' + s.replace(/^\.+/, '')))]
}

export function configPayload(draft) {
  return {
    tasks: draft.tasks.map(task => ({
      ...task, name: task.name.trim(), source: task.source.trim(), target: task.target.trim(),
      root_show: task.root_show.trim(), ai_theme: task.ai_theme.trim(), interval: Number(task.interval),
      ai_limit: Number(task.ai_limit), extensions: extensionList(task.extensions),
    })),
    ai_url: draft.ai_url.trim(), ai_model: draft.ai_model.trim(), ai_key: draft.ai_key,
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
export function configIssue(draft, previousUrl) {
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
    if (paths.some(p => overlaps(target, p.target) || overlaps(target, p.source))) return issue('target', '目标目录与其他任务的源目录或目标目录重叠。')
    paths.push({source,target})
    if (!Number.isInteger(Number(task.interval)) || Number(task.interval) < 0) return issue('interval','定时间隔须为 0 或正整数。')
    if (!Number.isInteger(Number(task.ai_limit)) || Number(task.ai_limit) < 0) return issue('ai_limit','出图上限须为非负整数。')
    if (!extensionList(task.extensions).every(ext => /^\.[a-z0-9]+$/.test(ext))) return issue('extensions','扩展名仅包含字母或数字，用逗号分隔。')
  }
  if (draft.ai_url && !/^https?:\/\/[^\s]+$/i.test(draft.ai_url.trim())) return {field:'ai_url', text:'请输入完整的 HTTP 或 HTTPS 图像服务地址。'}
  if (draft.ai_key === MASK && draft.ai_url.trim() !== (previousUrl || '').trim()) {
    return {field:'ai_key', text:'服务地址已更改，请输入新地址使用的密钥，或清除已保存的密钥。'}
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
  const [label, category] = states[row.status] || [row.status || '未识别', 'other']
  return { label, category }
}
export const canPublish = row => row.status === 'ready' || row.status === 'existing'
export const actionLabels = { link: '硬链接', hardlink:'硬链接', link_copy:'硬链接，失败时复制', copy:'复制', remux:'换封装', transcode:'转换编码', original:'原封装', skip:'跳过', existing:'复用已有文件' }
export const runKinds = { preview:'扫描预览', execute:'执行整理', rollback:'撤销整理', test_image:'测试图像服务', artwork:'生成图片', art_replace:'更换图片', scheduled:'定时整理' }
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
  return Array.from(shows, ([name, groups]) => ({
    name, seasons: Array.from(groups, ([number, rows]) => ({ number, rows })).sort((a,b) => a.number-b.number),
    count: Array.from(groups.values()).reduce((n, rows) => n + rows.length, 0),
  }))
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
