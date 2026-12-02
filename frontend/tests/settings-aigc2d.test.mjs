import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

const settingsUrl = new URL('../src/views/Settings.vue', import.meta.url)

test('settings keeps AIGC2D video controls and parameter cleanup', async () => {
  const source = await readFile(settingsUrl, 'utf8')

  assert.match(source, /form\.extra_params\.mode/)
  assert.match(source, /form\.extra_params\.duration/)
  assert.match(source, /form\.extra_params\.aspect_ratio/)
  assert.match(source, /form\.extra_params\.sound/)
  assert.match(
    source,
    /extra_params\.sound = form\.value\.extra_params\.sound \|\| 'off'/,
  )
  assert.match(source, /专业 1080P/)
  assert.match(source, /开启（增加费用）/)
  for (const key of ['mode', 'duration', 'aspect_ratio', 'sound']) {
    assert.match(
      source,
      new RegExp(`delete form\\.value\\.extra_params\\.${key}`),
    )
  }
  assert.match(
    source,
    /function onProviderChange[\s\S]*clearAigc2dVideoParams\(\)[\s\S]*ensureExtraParams\(\)/,
  )
  assert.match(
    source,
    /function onServiceTypeChange[\s\S]*clearAigc2dVideoParams\(\)[\s\S]*ensureExtraParams\(\)/,
  )
})
