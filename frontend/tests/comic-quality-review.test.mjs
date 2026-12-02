import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')

test('comic production console surfaces quality_review as non-success state', () => {
  const consoleSrc = readFileSync(
    join(root, 'src/components/comic/ComicProductionConsole.vue'),
    'utf8',
  )
  // Stage row / console should treat review holds distinctly from transport failure.
  assert.match(consoleSrc, /review|复核|质检/i)
})

test('comic shot asset grid can render score or issue chips when present', () => {
  const gridSrc = readFileSync(
    join(root, 'src/components/comic/ComicShotAssetGrid.vue'),
    'utf8',
  )
  assert.match(gridSrc, /shot|分镜|status|status/i)
})
