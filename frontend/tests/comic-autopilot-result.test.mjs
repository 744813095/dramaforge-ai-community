import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

import { classifyComicAutopilotResult } from '../src/utils/comicAutopilotResult.mjs'

const comicStudioUrl = new URL('../src/views/ComicStudio.vue', import.meta.url)

test('blocked autopilot result is classified as review-required without completion', () => {
  const outcome = classifyComicAutopilotResult({
    stopped: true,
    review_required: true,
    episode_status: 'review_required',
    stop_reason: 'story_structure',
    steps: ['prep'],
    prep: {
      story_quality: {
        has_blocking_issues: true,
        findings: [{
          code: 'comic.hook.missing',
          severity: 'blocking',
          message: '开场缺少钩子',
          blocks_publish: true,
          evidence: { secret: 'not for display' },
        }],
      },
    },
  })

  assert.deepEqual(outcome, {
    stopped: true,
    reviewRequired: true,
    episodeStatus: 'review_required',
    stopReason: 'story_structure',
    videoUrl: '',
    completed: false,
    storyFindings: [{
      code: 'comic.hook.missing',
      severity: 'blocking',
      message: '开场缺少钩子',
      blocksPublish: true,
    }],
    message: '故事结构未通过，待人工复核',
  })
})

test('preview completion exposes story findings without being treated as stopped', () => {
  const outcome = classifyComicAutopilotResult({
    episode_status: 'draft',
    steps: ['prep', 'images', 'compose'],
    compose: { video_url: '/storage/final.mp4' },
    prep: {
      story_quality: {
        findings: [
          {
            code: 'comic.hook.missing',
            severity: 'blocking',
            message: '前三秒缺少明确事件钩子',
            blocks_publish: true,
          },
          {
            code: 'comic.dialogue.sparse',
            severity: 'warning',
            message: '对白密度偏低',
            blocks_publish: false,
          },
        ],
      },
    },
  })

  assert.equal(outcome.stopped, false)
  assert.equal(outcome.reviewRequired, false)
  assert.equal(outcome.completed, true)
  assert.equal(outcome.videoUrl, '/storage/final.mp4')
  assert.equal(outcome.episodeStatus, 'draft')
  assert.equal(outcome.storyFindings.length, 2)
  assert.match(outcome.message, /前三秒缺少明确事件钩子/)
})

test('clean completion preserves an unrelated persisted review hold', () => {
  const outcome = classifyComicAutopilotResult({
    episode_status: 'review_required',
    steps: ['prep', 'images', 'compose'],
    video_url: '/storage/review-preview.mp4',
    prep: { story_quality: { findings: [] } },
  })

  assert.equal(outcome.stopped, false)
  assert.equal(outcome.reviewRequired, true)
  assert.equal(outcome.completed, true)
  assert.equal(outcome.videoUrl, '/storage/review-preview.mp4')
  assert.equal(outcome.episodeStatus, 'review_required')
  assert.deepEqual(outcome.storyFindings, [])
  assert.match(outcome.message, /仍待人工复核/)
})

test('malformed findings are ignored and quality-report fallback is copied defensively', () => {
  const sourceFinding = {
    code: 'comic.visual.repetitive',
    severity: 'warning',
    message: '连续镜头景别重复',
    blocks_publish: false,
    evidence: { frames: [1, 2, 3] },
  }
  const outcome = classifyComicAutopilotResult({
    episode_status: 'prepped',
    quality_report: {
      story_quality: {
        findings: [null, 'bad', {}, { ...sourceFinding }, { ...sourceFinding, severity: 'fatal' }],
      },
    },
  })

  assert.deepEqual(outcome.storyFindings, [{
    code: 'comic.visual.repetitive',
    severity: 'warning',
    message: '连续镜头景别重复',
    blocksPublish: false,
  }])
  assert.notEqual(outcome.storyFindings[0], sourceFinding)
  sourceFinding.message = 'mutated'
  assert.equal(outcome.storyFindings[0].message, '连续镜头景别重复')
})

test('ComicStudio applies the same classifier to polling and synchronous fallback', async () => {
  const source = await readFile(comicStudioUrl, 'utf8')

  assert.match(source, /classifyComicAutopilotResult/)
  assert.match(source, /function applyComicAutopilotResult/)
  assert.match(source, /outcome\.reviewRequired/)
  assert.match(source, /outcome\.episodeStatus/)
  assert.match(source, /v-for="finding in episodeStoryFindings"/)
  assert.match(source, /finding\.message/)
  assert.match(source, /syncStoryFindingsIntoQuality/)
  assert.match(source, /autopilotTask\.status = 'review_required'/)
  assert.match(source, /ElMessage\.warning\(outcome\.message\)/)
})
