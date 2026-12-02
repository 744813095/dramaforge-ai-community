const FINDING_SEVERITIES = new Set(['info', 'warning', 'blocking'])

function storyFindingsFrom(payload) {
  const candidates = [
    payload?.prep?.story_quality?.findings,
    payload?.quality_report?.story_quality?.findings,
    payload?.quality?.story_quality?.findings,
    payload?.story_quality?.findings,
  ]
  const raw = candidates.find((value) => Array.isArray(value)) || []

  return raw.flatMap((finding) => {
    if (!finding || typeof finding !== 'object' || Array.isArray(finding)) return []
    const code = typeof finding.code === 'string' ? finding.code.trim() : ''
    const severity = typeof finding.severity === 'string' ? finding.severity.trim() : ''
    const message = typeof finding.message === 'string' ? finding.message.trim() : ''
    if (!code || !message || !FINDING_SEVERITIES.has(severity)) return []
    return [{
      code,
      severity,
      message,
      blocksPublish: finding.blocks_publish === true || severity === 'blocking',
    }]
  })
}

export function classifyComicAutopilotResult(result) {
  const payload = result && typeof result === 'object' ? result : {}
  const stopped = payload.stopped === true
  const episodeStatus = typeof payload.episode_status === 'string'
    ? payload.episode_status.trim()
    : null
  const reviewRequired = stopped || episodeStatus === 'review_required'
  const storyFindings = storyFindingsFrom(payload)
  const compose = payload.compose && typeof payload.compose === 'object'
    ? payload.compose
    : {}
  const videoUrl = typeof compose.video_url === 'string'
    ? compose.video_url
    : (typeof payload.video_url === 'string' ? payload.video_url : '')

  return {
    stopped,
    reviewRequired,
    episodeStatus,
    stopReason: typeof payload.stop_reason === 'string' ? payload.stop_reason : null,
    videoUrl,
    completed: !stopped,
    storyFindings,
    message: stopped
      ? '故事结构未通过，待人工复核'
      : storyFindings.length
        ? `一键完成，但故事结构有 ${storyFindings.length} 项提示：${storyFindings[0].message}`
        : reviewRequired
          ? '一键完成，仍待人工复核'
          : `一键完成：${Array.isArray(payload.steps) ? payload.steps.join(' → ') : ''}`,
  }
}
