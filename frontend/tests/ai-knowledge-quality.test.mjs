import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')

test('knowledge video view exposes fact/quality and research controls', () => {
  const src = readFileSync(join(root, 'src/views/AiKnowledgeVideo.vue'), 'utf8')
  assert.match(src, /AI|知识|视频/)
  assert.match(src, /publish_profile|research_mode|source_urls|事实核验/)
  assert.match(src, /startGeneration|一键生成/)
})
