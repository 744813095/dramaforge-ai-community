export const STAGE_ORDER = ['script', 'storyboard', 'images', 'clips', 'compose']

export function focusStageForError(error) {
  const required = error?.error_context?.required_stage
  return STAGE_ORDER.includes(required) ? required : error?.stage || null
}

export function displayedRunForStage(state, stage) {
  if (!state || !stage) return null
  if (state.active_run?.stage === stage) return state.active_run
  return state.stages?.[stage]?.latest_run || null
}

export function hasPendingAiClips(state) {
  return Boolean(state?.shots?.some((shot) => shot.status === 'video_pending'))
}

export function stageActionState(stage, stages = {}, landscapeDrama = false) {
  if (stage.stage === 'clips') {
    const images = stages.images || {}
    const missing = Number(images.missing_count || Math.max(0, (images.total_count || 0) - (images.completed_count || 0)))
    if (missing > 0) return { disabled: true, disabledReason: `缺少 ${missing} 张分镜图片` }
  }
  if (stage.stage === 'compose' && landscapeDrama && stages.clips?.missing_count > 0) {
    return { disabled: true, disabledReason: `缺少 ${stages.clips.missing_count} 个动作视频` }
  }
  if (stage.stage === 'compose') {
    const images = stages.images || {}
    const missing = Number(images.missing_count || Math.max(0, (images.total_count || 0) - (images.completed_count || 0)))
    if (missing > 0) return { disabled: true, disabledReason: `缺少 ${missing} 张分镜图片` }
  }
  if (stage.status === 'running' || stage.status === 'queued') {
    return { disabled: true, disabledReason: '步骤正在运行' }
  }
  return { disabled: false, disabledReason: '' }
}

export function shotActionForStage(stage, shot, mode = 'local') {
  if (stage === 'images') {
    return {
      label: shot.image_url ? '重新生成图片' : '生成图片',
      stage: 'images',
      disabled: false,
      request: {
        scope: 'selected',
        shot_numbers: [shot.shot_number],
        options: { force: true },
      },
    }
  }
  const aiPending = mode === 'ai' && shot.status === 'video_pending'
  return {
    label: aiPending ? 'AI 生成中…' : (shot.video_url || shot.status === 'video_failed' ? '重新生成视频' : '生成视频'),
    stage: 'clips',
    disabled: !shot.image_url || aiPending,
    request: {
      scope: 'selected',
      shot_numbers: [shot.shot_number],
      mode,
      options: { force: Boolean(shot.video_url) },
    },
  }
}
