export function ruleValue(model, account, field) {
  return model.account_rules?.[account]?.[field] ?? (field === 'libraries' ? [] : model[field])
}

export function ruleError(model, account, field) {
  const value = ruleValue(model, account, field)
  const input = typeof value === 'string' || typeof value === 'number' ? String(value).trim() : ''
  const number = input ? Number(input) : NaN
  if (field === 'completion_mode' && !['watched', 'progress'].includes(value)) return '请选择播放完成条件。'
  if (field === 'required_plays' && (!/^\d+(?:\.0+)?$/.test(input) || number < 1 || !Number.isFinite(number))) {
    return '请输入至少 1 次的整数。'
  }
  if (field === 'progress_percent' && ruleValue(model, account, 'completion_mode') === 'progress' &&
      !(number >= 1 && number <= 100)) return '请输入 1 至 100 之间的播放进度。'
  if (field === 'delay_minutes' && !(number >= 0 && Number.isFinite(number * 60))) {
    return '请输入大于或等于 0 的分钟数。'
  }
  return ''
}
