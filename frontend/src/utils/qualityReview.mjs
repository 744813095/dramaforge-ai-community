const shotCollator = new Intl.Collator('zh-CN', {
  numeric: true,
  sensitivity: 'base',
})

const STAGE_ORDER = [
  'facts',
  'images',
  'visuals',
  'clips',
  'audio',
  'captions',
  'compose',
  'final',
  'quality_check',
]

const DOMAIN_STAGE_LABELS = {
  comic: {
    facts: '内容校验',
    images: '分镜图片',
    visuals: '视觉素材',
    clips: '镜头视频',
    audio: '音频',
    captions: '字幕',
    compose: '成片合成',
    final: '最终成片',
    quality_check: '最终质检',
  },
  knowledge_video: {
    facts: '事实核验',
    images: '知识配图',
    visuals: '知识画面',
    clips: '知识镜头',
    audio: '口播音频',
    captions: '字幕',
    compose: '视频合成',
    final: '最终成片',
    quality_check: '最终质检',
  },
}

export function createLatestRequestCoordinator() {
  let generation = 0
  let activeToken = null

  return {
    start({ force = false } = {}) {
      if (activeToken !== null && !force) return null
      activeToken = ++generation
      return activeToken
    },
    isCurrent(token) {
      return token !== null && token === activeToken
    },
    finish(token) {
      if (token !== activeToken) return false
      activeToken = null
      return true
    },
  }
}

function isBlockingReview(item) {
  if (item?.blocking === true) return true
  return Boolean(item?.findings?.some((finding) => (
    finding?.blocks_publish === true || finding?.severity === 'blocking'
  )))
}

function compareShotIds(left, right) {
  const leftShot = String(left?.shot_id ?? '').trim()
  const rightShot = String(right?.shot_id ?? '').trim()
  if (!leftShot && rightShot) return 1
  if (leftShot && !rightShot) return -1
  return shotCollator.compare(leftShot, rightShot)
}

export function sortReviewItems(items = []) {
  return [...items]
    .map((item, originalIndex) => ({ item, originalIndex }))
    .sort((leftEntry, rightEntry) => {
      const left = leftEntry.item
      const right = rightEntry.item
      const blockingOrder = Number(isBlockingReview(right)) - Number(isBlockingReview(left))
      if (blockingOrder !== 0) return blockingOrder

      const shotOrder = compareShotIds(left, right)
      if (shotOrder !== 0) return shotOrder

      const createdOrder = String(left?.created_at ?? '').localeCompare(
        String(right?.created_at ?? ''),
      )
      if (createdOrder !== 0) return createdOrder

      const idOrder = shotCollator.compare(String(left?.id ?? ''), String(right?.id ?? ''))
      return idOrder !== 0 ? idOrder : leftEntry.originalIndex - rightEntry.originalIndex
    })
    .map(({ item }) => item)
}

export function buildReviewAction(action, options = {}) {
  if (action === 'accept') {
    const artifactId = typeof options.artifactId === 'string'
      ? options.artifactId.trim()
      : ''
    if (!artifactId) throw new Error('A fresh candidate artifact selection is required')
    return { action: 'accept', artifact_version_id: artifactId }
  }

  if (action === 'regenerate') return { action: 'regenerate' }

  if (action === 'edit_prompt') {
    const prompt = typeof options.prompt === 'string' ? options.prompt.trim() : ''
    if (!prompt) throw new Error('A non-blank prompt is required')
    return { action: 'edit_prompt', prompt }
  }

  if (action === 'switch_model') {
    const rawProviderId = options.providerConfigId
    if (typeof rawProviderId === 'boolean' || rawProviderId === null || rawProviderId === '') {
      throw new Error('A positive integer provider configuration id is required')
    }
    const providerConfigId = Number(rawProviderId)
    if (!Number.isInteger(providerConfigId) || providerConfigId < 1) {
      throw new Error('A positive integer provider configuration id is required')
    }
    return { action: 'switch_model', provider_config_id: providerConfigId }
  }

  if (action === 'abandon') return { action: 'abandon' }

  throw new Error(`Unsupported review action: ${String(action)}`)
}

export function downstreamStagePlan(domain, resumeFrom) {
  const labels = DOMAIN_STAGE_LABELS[domain]
  const startIndex = STAGE_ORDER.indexOf(resumeFrom)
  if (!labels || startIndex < 0) {
    return {
      valid: false,
      stages: [],
      confirmationText: '续跑范围无法确认，已阻止提交，请刷新后重试。',
    }
  }

  const stages = STAGE_ORDER.slice(startIndex).map((key) => ({
    key,
    label: labels[key],
  }))
  return {
    valid: true,
    stages,
    confirmationText: `将重新执行：${stages.map((stage) => stage.label).join(' → ')}`,
  }
}

export function reviewActionAvailability(review, selectedArtifactId, isSubmitting = false) {
  if (isSubmitting) {
    return {
      rowActionsDisabled: true,
      acceptDisabled: true,
      acceptReason: '操作提交中',
    }
  }

  if (review?.status !== 'pending') {
    return {
      rowActionsDisabled: true,
      acceptDisabled: true,
      acceptReason: '复核项已处理',
    }
  }

  const selectedId = typeof selectedArtifactId === 'string'
    ? selectedArtifactId.trim()
    : ''
  if (!selectedId) {
    return {
      rowActionsDisabled: false,
      acceptDisabled: true,
      acceptReason: '请先选择候选版本',
    }
  }

  const declaredIds = Array.isArray(review?.candidate_artifact_ids)
    ? review.candidate_artifact_ids
    : []
  const selectedCandidate = Array.isArray(review?.candidate_artifacts)
    ? review.candidate_artifacts.find((candidate) => candidate?.id === selectedId)
    : undefined
  if (!declaredIds.includes(selectedId) || !selectedCandidate) {
    return {
      rowActionsDisabled: false,
      acceptDisabled: true,
      acceptReason: '所选版本不属于当前复核项',
    }
  }

  if (selectedCandidate.is_stale !== false) {
    return {
      rowActionsDisabled: false,
      acceptDisabled: true,
      acceptReason: '所选版本已过期',
    }
  }

  return {
    rowActionsDisabled: false,
    acceptDisabled: false,
    acceptReason: '',
  }
}
