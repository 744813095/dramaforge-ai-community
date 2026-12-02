import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  buildReviewAction,
  createLatestRequestCoordinator,
  downstreamStagePlan,
  reviewActionAvailability,
  sortReviewItems,
} from '../src/utils/qualityReview.mjs'

const queueViewSource = readFileSync(
  new URL('../src/views/QualityReviewQueue.vue', import.meta.url),
  'utf8',
)

test('review queue form submit drops the Vue SubmitEvent before loading', () => {
  assert.match(
    queueViewSource,
    /<el-form class="filter-form" inline @submit\.prevent="loadQueue\(\)">/,
  )
})

test('review queue forces refresh only after a successful action', () => {
  assert.equal(queueViewSource.match(/loadQueue\(true\)/g)?.length, 1)
  assert.match(
    queueViewSource,
    /await submitQualityReviewAction\(review\.id, payload\)[\s\S]*?await Promise\.all\(\[loadQueue\(true\), refreshFinalReport\(review\.job_id\)\]\)/,
  )
})

test('review sorting puts blocking findings first and orders numeric shots naturally', () => {
  const items = [
    { id: 'warning-2', shot_id: '2', findings: [{ blocks_publish: false }] },
    { id: 'blocking-10', shot_id: '10', findings: [{ blocks_publish: true }] },
    { id: 'blocking-2', shot_id: '2', findings: [{ severity: 'blocking' }] },
  ]

  assert.deepEqual(sortReviewItems(items).map((item) => item.id), [
    'blocking-2',
    'blocking-10',
    'warning-2',
  ])
})

test('review sorting uses natural nonnumeric shot order and stable creation/id tie-breakers', () => {
  const items = [
    { id: 'review-b', shot_id: 'scene-10', created_at: '2026-07-17T09:00:00Z' },
    { id: 'review-z', shot_id: 'scene-2', created_at: '2026-07-17T10:00:00Z' },
    { id: 'review-a', shot_id: 'scene-2', created_at: '2026-07-17T09:00:00Z' },
    { id: 'review-c', shot_id: 'scene-2', created_at: '2026-07-17T09:00:00Z' },
  ]

  assert.deepEqual(sortReviewItems(items).map((item) => item.id), [
    'review-a',
    'review-c',
    'review-z',
    'review-b',
  ])
})

test('review sorting does not mutate the caller array', () => {
  const items = [
    { id: 'later', shot_id: '9' },
    { id: 'earlier', shot_id: '1' },
  ]
  const original = [...items]

  const sorted = sortReviewItems(items)

  assert.deepEqual(items, original)
  assert.notEqual(sorted, items)
})

test('accept action includes the trimmed selected artifact id', () => {
  assert.deepEqual(buildReviewAction('accept', { artifactId: ' candidate-v2 ' }), {
    action: 'accept',
    artifact_version_id: 'candidate-v2',
  })
})

test('accept action rejects a missing or blank artifact selection', () => {
  assert.throws(() => buildReviewAction('accept', {}), /candidate/i)
  assert.throws(() => buildReviewAction('accept', { artifactId: '   ' }), /candidate/i)
})

test('plain regenerate contains no frontend seed or override', () => {
  assert.deepEqual(buildReviewAction('regenerate', { seed: 42 }), {
    action: 'regenerate',
  })
})

test('edit prompt trims operator input and rejects blank input', () => {
  assert.deepEqual(buildReviewAction('edit_prompt', { prompt: '  修复人物手部  ' }), {
    action: 'edit_prompt',
    prompt: '修复人物手部',
  })
  assert.throws(() => buildReviewAction('edit_prompt', { prompt: '\n\t ' }), /prompt/i)
})

test('switch model accepts only a positive integer provider configuration id', () => {
  assert.deepEqual(buildReviewAction('switch_model', { providerConfigId: '12' }), {
    action: 'switch_model',
    provider_config_id: 12,
  })
  for (const value of [undefined, '', '1.5', 'model-1', 0, -2, 2.5, true]) {
    assert.throws(
      () => buildReviewAction('switch_model', { providerConfigId: value }),
      /provider/i,
    )
  }
})

test('abandon contains no unsupported override', () => {
  assert.deepEqual(buildReviewAction('abandon', { reason: 'not sent' }), {
    action: 'abandon',
  })
})

test('unknown review actions fail closed', () => {
  assert.throws(() => buildReviewAction('force_accept', {}), /unsupported/i)
})

test('downstream stage plan includes the resume stage with domain-aware labels', () => {
  const comic = downstreamStagePlan('comic', 'clips')
  const knowledge = downstreamStagePlan('knowledge_video', 'clips')

  assert.equal(comic.valid, true)
  assert.deepEqual(comic.stages.map((stage) => stage.key), [
    'clips', 'audio', 'captions', 'compose', 'final', 'quality_check',
  ])
  assert.equal(comic.stages[0].label, '镜头视频')
  assert.equal(knowledge.stages[0].label, '知识镜头')
  assert.match(comic.confirmationText, /镜头视频/)
  assert.match(knowledge.confirmationText, /知识镜头/)
})

test('downstream stage plan fails conservatively for unknown domains or resume stages', () => {
  for (const [domain, resumeFrom] of [
    ['other', 'visuals'],
    ['comic', 'invented-stage'],
  ]) {
    const plan = downstreamStagePlan(domain, resumeFrom)
    assert.equal(plan.valid, false)
    assert.deepEqual(plan.stages, [])
    assert.match(plan.confirmationText, /阻止/)
  }
})

test('accept is enabled only for a fresh candidate belonging to the active review', () => {
  const review = {
    id: 'review-a',
    status: 'pending',
    candidate_artifact_ids: ['candidate-a', 'candidate-stale'],
    candidate_artifacts: [
      { id: 'candidate-a', is_stale: false },
      { id: 'candidate-stale', is_stale: true },
    ],
  }

  assert.equal(reviewActionAvailability(review, 'candidate-a').acceptDisabled, false)
  assert.equal(reviewActionAvailability(review, 'candidate-stale').acceptDisabled, true)
  assert.equal(reviewActionAvailability(review, 'candidate-for-other-review').acceptDisabled, true)
  assert.equal(reviewActionAvailability(review, '').acceptDisabled, true)
})

test('submitting or resolved rows disable every action', () => {
  const pending = {
    id: 'review-a',
    status: 'pending',
    candidate_artifact_ids: ['candidate-a'],
    candidate_artifacts: [{ id: 'candidate-a', is_stale: false }],
  }

  assert.deepEqual(reviewActionAvailability(pending, 'candidate-a', true), {
    rowActionsDisabled: true,
    acceptDisabled: true,
    acceptReason: '操作提交中',
  })
  assert.equal(
    reviewActionAvailability({ ...pending, status: 'accepted' }, 'candidate-a').rowActionsDisabled,
    true,
  )
})

test('forced queue refresh supersedes an in-flight response and publishes only fresh data', async () => {
  const coordinator = createLatestRequestCoordinator()
  const oldRequest = deferred()
  const freshRequest = deferred()
  const published = []

  const oldToken = coordinator.start()
  assert.notEqual(oldToken, null)
  assert.equal(coordinator.start(), null)

  const settle = async (request, token) => {
    const value = await request.promise
    if (coordinator.isCurrent(token)) published.push(value)
    return coordinator.finish(token)
  }
  const oldSettled = settle(oldRequest, oldToken)

  const freshToken = coordinator.start({ force: true })
  assert.notEqual(freshToken, null)
  const freshSettled = settle(freshRequest, freshToken)

  freshRequest.resolve('fresh queue')
  assert.equal(await freshSettled, true)
  oldRequest.resolve('stale queue')
  assert.equal(await oldSettled, false)
  assert.deepEqual(published, ['fresh queue'])
})

function deferred() {
  let resolve
  const promise = new Promise((resolvePromise) => {
    resolve = resolvePromise
  })
  return { promise, resolve }
}
