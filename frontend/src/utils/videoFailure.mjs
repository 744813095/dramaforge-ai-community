export const PAID_RETRY_CONFIRMATION = '重新生成将再次调用付费视频模型并产生费用，且不会自动退款。确定继续吗？'

const FAILURE_LABELS = {
  face_qc_failed: '角色质检未通过',
  format_failed: '视频格式不合格',
  task_not_found: '上游任务不存在',
  query_timeout: '状态查询超时',
}

const STATUS_LABELS = {
  pending: '待处理',
  prepped: '已准备',
  image_ready: '分镜图就绪',
  video_pending: '生成中',
  video_ready: '已完成',
  video_failed: '视频生成失败',
  composed: '已合成',
  done: '完成',
}

const SUCCESS_STATUSES = new Set(['image_ready', 'video_ready', 'composed', 'done'])

export function videoStatusPresentation(storyboard = {}) {
  const status = storyboard?.status || ''
  if (status === 'video_failed') {
    const code = storyboard?.video_failure?.code || ''
    return {
      label: FAILURE_LABELS[code] || '视频生成失败',
      type: 'danger',
    }
  }
  return {
    label: STATUS_LABELS[status] || status,
    type: SUCCESS_STATUSES.has(status)
      ? 'success'
      : status === 'video_pending'
        ? 'warning'
        : 'info',
  }
}

export function videoFailureReasons(storyboard = {}) {
  const details = storyboard?.video_failure?.details || {}
  const reasons = details?.reasons
  if (!Array.isArray(reasons)) return []
  const message = String(storyboard?.video_failure?.message || '').trim()
  const normalized = reasons
    .filter((reason) => typeof reason === 'string')
    .map((reason) => reason.trim())
    .filter((reason) => reason && reason !== message)
  const attemptCount = Number(details?.attempt_count)
  if (Number.isInteger(attemptCount) && attemptCount > 1) {
    normalized.push(`已尝试 ${attemptCount} 次不同的视频提示词`)
  }
  return [...new Set(
    normalized,
  )]
}

export function requiresPaidRetryConfirmation(storyboard = {}) {
  return storyboard?.status === 'video_failed' || Boolean(storyboard?.video_candidate_url)
}
