export const providerOptions = [
  { label: 'OpenAI', value: 'openai' },
  { label: '小米 MiMo', value: 'xiaomi' },
  { label: '智谱 (GLM)', value: 'zhipu' },
  { label: 'MiniMax', value: 'minimax' },
  { label: 'Agnes AI', value: 'agnes' },
  { label: '多元星', value: 'duoyuanx' },
  { label: 'Kling (快手)', value: 'kling' },
  { label: 'AIGC2D 中转站', value: 'aigc2d' },
  { label: '火山引擎 Seedance', value: 'jimeng' },
  { label: '火山引擎', value: 'volcengine' },
  { label: '阿里通义', value: 'ali' },
  { label: '自定义（兼容接口）', value: 'custom' },
]

export const providerLabels = Object.fromEntries(
  providerOptions.map(({ label, value }) => [value, label]),
)

const providerDefaults = {
  openai: { base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini' },
  xiaomi: { base_url: 'https://token-plan-cn.xiaomimimo.com/v1', model: 'mimo-v2.5-pro' },
  zhipu: { base_url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash' },
  minimax: { base_url: 'https://api.minimaxi.com/v1', model: 'MiniMax-Text-01' },
  agnes: { base_url: 'https://apihub.agnes-ai.com/v1', model: 'agnes-2.0-flash' },
  duoyuanx: { base_url: 'https://duoyuanx.com/v1', model: 'kling-3.0-omni-720p-ref-mute' },
  aigc2d: { base_url: 'https://next.aigc2d.com', model: '' },
  volcengine: { base_url: 'https://ark.cn-beijing.volces.com/api/v3', model: 'doubao-lite-32k' },
  ali: { base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-turbo' },
  custom: { base_url: '', model: '' },
}

const videoDefaults = {
  openai: { base_url: 'https://api.openai.com/v1', model: 'sora' },
  xiaomi: { base_url: 'https://token-plan-cn.xiaomimimo.com/v1', model: '' },
  zhipu: { base_url: 'https://open.bigmodel.cn/api/paas/v4', model: 'CogVideoX-Flash' },
  minimax: { base_url: 'https://api.minimaxi.com/v1', model: 'MiniMax-Hailuo-01' },
  agnes: { base_url: 'https://apihub.agnes-ai.com/v1', model: 'agnes-video-v2.0' },
  duoyuanx: { base_url: 'https://duoyuanx.com/v1', model: 'kling-3.0-omni-720p-ref-mute' },
  aigc2d: { base_url: 'https://next.aigc2d.com', model: 'kling-v3' },
  volcengine: { base_url: 'https://ark.cn-beijing.volces.com/api/v3', model: 'doubao-seedance-1-0-lite' },
  ali: { base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'wanx-v1' },
  custom: { base_url: '', model: '' },
}

const imageDefaults = {
  openai: { base_url: 'https://api.openai.com/v1', model: 'dall-e-3' },
  xiaomi: { base_url: 'https://token-plan-cn.xiaomimimo.com/v1', model: '' },
  zhipu: { base_url: 'https://open.bigmodel.cn/api/paas/v4', model: 'CogView-3-Flash' },
  minimax: { base_url: 'https://api.minimaxi.com/v1', model: 'minimax-image-01' },
  agnes: { base_url: 'https://apihub.agnes-ai.com/v1', model: 'agnes-image-2.1-flash' },
  aigc2d: { base_url: 'https://next.aigc2d.com', model: 'kling-v2' },
  volcengine: { base_url: 'https://ark.cn-beijing.volces.com/api/v3', model: 'doubao-seedream-3-0-t2i-250415' },
  ali: { base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'wanx-v1' },
  custom: { base_url: '', model: '' },
}

export function normalizedServiceTypeForProvider(provider, serviceType) {
  if (provider === 'duoyuanx' && serviceType !== 'video') return 'video'
  if (provider === 'aigc2d' && !['image', 'video'].includes(serviceType)) return 'image'
  return serviceType
}

export function isProviderServiceTypeDisabled(provider, serviceType) {
  if (provider === 'duoyuanx') return serviceType !== 'video'
  if (provider === 'aigc2d') return !['image', 'video'].includes(serviceType)
  return false
}

export function providerDefaultsFor(provider, serviceType) {
  let defaults
  if (serviceType === 'video') defaults = videoDefaults[provider]
  else if (serviceType === 'image') defaults = imageDefaults[provider]
  else if (serviceType === 'tts' && provider === 'xiaomi') {
    defaults = {
      base_url: 'https://token-plan-cn.xiaomimimo.com/v1',
      model: 'mimo-v2.5-tts',
    }
  } else defaults = providerDefaults[provider]
  return defaults ? { ...defaults } : undefined
}
