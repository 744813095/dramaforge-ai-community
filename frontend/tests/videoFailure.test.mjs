import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

import {
  PAID_RETRY_CONFIRMATION,
  requiresPaidRetryConfirmation,
  videoFailureReasons,
  videoStatusPresentation,
} from '../src/utils/videoFailure.mjs'

test('video failure codes map to precise Chinese labels', () => {
  const cases = [
    ['face_qc_failed', '角色质检未通过'],
    ['format_failed', '视频格式不合格'],
    ['task_not_found', '上游任务不存在'],
    ['query_timeout', '状态查询超时'],
    ['provider_failed', '视频生成失败'],
    ['unknown_failure', '视频生成失败'],
  ]

  for (const [code, label] of cases) {
    assert.deepEqual(videoStatusPresentation({
      status: 'video_failed',
      video_failure: { code },
    }), { label, type: 'danger' })
  }
})

test('video failure reasons are safe, unique, and do not repeat the message', () => {
  const storyboard = {
    video_failure: {
      message: '角色一致性检查未通过',
      details: {
        reasons: [
          '人物脸部在视频中发生漂移',
          '人物脸部在视频中发生漂移',
          '角色一致性检查未通过',
          '与锁定角色参考脸相似度较低',
          null,
        ],
      },
    },
  }

  assert.deepEqual(videoFailureReasons(storyboard), [
    '人物脸部在视频中发生漂移',
    '与锁定角色参考脸相似度较低',
  ])
  assert.deepEqual(videoFailureReasons({ video_failure: { details: { reasons: 'bad' } } }), [])
})

test('video failure reasons include distinct retry count', () => {
  const storyboard = {
    video_failure: {
      message: '角色一致性检查未通过',
      details: {
        attempt_count: 3,
        flags: ['extra_faces'],
        stats: { sampled_frames: 5, extra_face_frames: 2 },
        reasons: ['5 个采样帧中有 2 帧出现额外人物'],
      },
    },
  }

  assert.deepEqual(videoFailureReasons(storyboard), [
    '5 个采样帧中有 2 帧出现额外人物',
    '已尝试 3 次不同的视频提示词',
  ])
})

test('failed or candidate video retries require an explicit paid-model warning', () => {
  assert.equal(requiresPaidRetryConfirmation({ status: 'video_failed' }), true)
  assert.equal(requiresPaidRetryConfirmation({ video_candidate_url: '/storage/paid.mp4' }), true)
  assert.equal(requiresPaidRetryConfirmation({ status: 'image_ready' }), false)
  assert.match(PAID_RETRY_CONFIRMATION, /重新生成将再次调用付费视频模型并产生费用/)
})

test('ScriptWorkshop wires candidate preview, manual acceptance, and persisted toast reason', async () => {
  const source = await readFile(
    new URL('../src/views/ScriptWorkshop.vue', import.meta.url),
    'utf8',
  )

  assert.match(source, /sb\.video_candidate_url/)
  assert.match(source, /仍然采用/)
  assert.match(source, /\/video\/\$\{sb\.id\}\/accept-candidate/)
  assert.match(source, /status\.video_failure\?\.message \|\| '视频生成失败'/)
  assert.match(source, /PAID_RETRY_CONFIRMATION/)
})
