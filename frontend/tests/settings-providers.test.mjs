import assert from 'node:assert/strict'
import test from 'node:test'


test('DuoyuanX selection forces video and returns locked defaults', async () => {
  const {
    normalizedServiceTypeForProvider,
    providerDefaultsFor,
    providerOptions,
  } = await import('../src/utils/aiProviders.mjs')

  assert.deepEqual(
    providerOptions.find((option) => option.value === 'duoyuanx'),
    { label: '多元星', value: 'duoyuanx' },
  )
  assert.equal(normalizedServiceTypeForProvider('duoyuanx', 'text'), 'video')
  assert.deepEqual(providerDefaultsFor('duoyuanx', 'video'), {
    base_url: 'https://duoyuanx.com/v1',
    model: 'kling-3.0-omni-720p-ref-mute',
  })
})


test('DuoyuanX enables only video service', async () => {
  const { isProviderServiceTypeDisabled } = await import(
    '../src/utils/aiProviders.mjs'
  )

  assert.equal(isProviderServiceTypeDisabled('duoyuanx', 'video'), false)
  assert.equal(isProviderServiceTypeDisabled('duoyuanx', 'text'), true)
  assert.equal(isProviderServiceTypeDisabled('duoyuanx', 'image'), true)
  assert.equal(isProviderServiceTypeDisabled('duoyuanx', 'tts'), true)
})


test('AIGC2D media-only defaults remain unchanged', async () => {
  const {
    isProviderServiceTypeDisabled,
    normalizedServiceTypeForProvider,
    providerDefaultsFor,
  } = await import('../src/utils/aiProviders.mjs')

  assert.equal(normalizedServiceTypeForProvider('aigc2d', 'text'), 'image')
  assert.equal(isProviderServiceTypeDisabled('aigc2d', 'text'), true)
  assert.equal(isProviderServiceTypeDisabled('aigc2d', 'tts'), true)
  assert.deepEqual(providerDefaultsFor('aigc2d', 'video'), {
    base_url: 'https://next.aigc2d.com',
    model: 'kling-v3',
  })
  assert.deepEqual(providerDefaultsFor('aigc2d', 'image'), {
    base_url: 'https://next.aigc2d.com',
    model: 'kling-v2',
  })
})
