import assert from 'node:assert/strict'
import test from 'node:test'

/**
 * Mirrors frontend/src/utils/scriptProduction.ts gate rules for the images stage.
 * Keep in sync when changing scriptStageActionState / SCRIPT_STAGE_ORDER.
 */
const SCRIPT_STAGE_ORDER = ['script', 'storyboard', 'images', 'clips', 'compose']

function scriptStageActionState(stage, stages = {}) {
  if (stage.stage === 'storyboard' && stages.script?.status !== 'succeeded' && stages.script?.status !== 'running') {
    return { disabled: true, disabledReason: '请先生成剧本' }
  }
  if (stage.stage === 'images') {
    if ((stages.storyboard?.completed_count || 0) <= 0 && stages.storyboard?.status !== 'succeeded') {
      return { disabled: true, disabledReason: '请先生成分镜' }
    }
  }
  if (stage.stage === 'clips') {
    const images = stages.images || {}
    const missing = Number(images.missing_count || 0)
    if (!images.total_count || images.status === 'waiting' || missing > 0) {
      return {
        disabled: true,
        disabledReason: missing > 0 ? `缺少 ${missing} 张分镜图` : '请先生成分镜图',
      }
    }
  }
  if (stage.stage === 'compose') {
    const clips = stages.clips || {}
    const missing = Number(clips.missing_count || 0)
    if (!clips.total_count || missing > 0 || clips.status === 'waiting') {
      return { disabled: true, disabledReason: missing > 0 ? `缺少 ${missing} 个镜头视频` : '请先生成镜头视频' }
    }
  }
  return { disabled: false, disabledReason: '' }
}

test('production order inserts images between storyboard and clips', () => {
  assert.deepEqual(SCRIPT_STAGE_ORDER, ['script', 'storyboard', 'images', 'clips', 'compose'])
})

test('clip generation is disabled until storyboard frames are ready', () => {
  const state = scriptStageActionState({ stage: 'clips', status: 'waiting' }, {
    images: { completed_count: 0, total_count: 8, missing_count: 8, status: 'ready' },
  })
  assert.equal(state.disabled, true)
  assert.equal(state.disabledReason, '缺少 8 张分镜图')
})

test('images stage requires storyboard first', () => {
  const state = scriptStageActionState({ stage: 'images', status: 'ready' }, {
    storyboard: { completed_count: 0, status: 'waiting' },
  })
  assert.equal(state.disabled, true)
  assert.equal(state.disabledReason, '请先生成分镜')
})

test('clips unlock after all first frames exist', () => {
  const state = scriptStageActionState({ stage: 'clips', status: 'ready' }, {
    images: { completed_count: 8, total_count: 8, missing_count: 0, status: 'succeeded' },
  })
  assert.equal(state.disabled, false)
})
