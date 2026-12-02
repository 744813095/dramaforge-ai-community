import assert from 'node:assert/strict'
import test from 'node:test'

import { displayedRunForStage, focusStageForError, hasPendingAiClips, shotActionForStage, stageActionState } from '../src/utils/comicProduction.mjs'

test('missing image prerequisite focuses the image stage', () => {
  assert.equal(focusStageForError({
    error_code: 'prerequisite_missing',
    error_context: { required_stage: 'images' },
  }), 'images')
})

test('compose is disabled until every storyboard image is ready', () => {
  const state = stageActionState({
    stage: 'compose',
    status: 'waiting',
  }, {
    images: { completed_count: 2, total_count: 17, missing_count: 15 },
    clips: { completed_count: 0, total_count: 17, missing_count: 17 },
  })

  assert.equal(state.disabled, true)
  assert.equal(state.disabledReason, '缺少 15 张分镜图片')
})

test('compose can start from images when clip videos are absent', () => {
  const state = stageActionState({
    stage: 'compose',
    status: 'waiting',
  }, {
    images: { completed_count: 15, total_count: 15, missing_count: 0 },
    clips: { completed_count: 0, total_count: 15, missing_count: 15 },
  })

  assert.equal(state.disabled, false)
  assert.equal(state.disabledReason, '')
})

test('clip generation is disabled until storyboard images are ready', () => {
  const state = stageActionState({ stage: 'clips', status: 'waiting' }, {
    images: { completed_count: 0, total_count: 15, missing_count: 15 },
  })

  assert.equal(state.disabled, true)
  assert.equal(state.disabledReason, '缺少 15 张分镜图片')
})

test('image stage exposes a forced single-shot image regeneration action', () => {
  const action = shotActionForStage('images', { shot_number: 1, image_url: '/storage/old.png' })

  assert.equal(action.label, '重新生成图片')
  assert.equal(action.stage, 'images')
  assert.deepEqual(action.request, {
    scope: 'selected',
    shot_numbers: [1],
    options: { force: true },
  })
})

test('the latest terminal run remains visible after active run is cleared', () => {
  const latestRun = { id: 'run-2', stage: 'clips', status: 'partial' }
  const state = {
    active_run: null,
    stages: { clips: { latest_run: latestRun } },
  }

  assert.equal(displayedRunForStage(state, 'clips'), latestRun)
})

test('submitted AI clips keep production state polling until the provider finishes', () => {
  assert.equal(hasPendingAiClips({ shots: [{ status: 'video_pending' }] }), true)
  assert.equal(hasPendingAiClips({ shots: [{ status: 'video_ready' }] }), false)
})

test('a pending AI clip disables duplicate submissions and shows live status', () => {
  const action = shotActionForStage('clips', {
    shot_number: 2,
    image_url: '/storage/shot-2.png',
    status: 'video_pending',
  }, 'ai')

  assert.equal(action.disabled, true)
  assert.equal(action.label, 'AI 生成中…')
})
