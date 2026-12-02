<template>
  <div>
    <h2 style="margin-top: 0">⚙️ AI 服务配置</h2>
    <p style="color: #666; margin-bottom: 20px">配置你的 AI API 服务，支持 OpenAI 兼容接口（智谱/Minimax/中转等）</p>

    <div style="display: flex; justify-content: flex-end; margin-bottom: 16px">
      <el-button type="primary" @click="openAdd">
        <el-icon><Plus /></el-icon> 添加 AI 服务
      </el-button>
    </div>

    <el-table :data="configs" stripe v-loading="loading">
      <el-table-column prop="name" label="名称" width="150" />
      <el-table-column prop="provider" label="提供商" width="120">
        <template #default="{ row }">
          <el-tag size="small">{{ providerLabels[row.provider] || row.provider }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="service_type" label="用途" width="100">
        <template #default="{ row }">
          {{ { text: '文本生成', image: '图片生成', video: '视频生成', tts: '语音合成' }[row.service_type] || row.service_type }}
        </template>
      </el-table-column>
      <el-table-column prop="model" label="模型" width="160" />
      <el-table-column prop="api_key_masked" label="API Key" width="140" />
      <el-table-column prop="is_default" label="默认" width="80">
        <template #default="{ row }">
          <el-tag v-if="row.is_default" type="success" size="small">默认</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="220">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="testConfig(row.id)" :loading="testingId === row.id">
            测试
          </el-button>
          <el-button size="small" text @click="openEdit(row.id)">编辑</el-button>
          <el-button size="small" text type="danger" @click="deleteConfig(row.id)">删除</el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- 添加/编辑对话框 -->
    <el-dialog
      v-model="showDialog"
      :title="isEditing ? '编辑 AI 服务' : '添加 AI 服务'"
      width="520px"
      @close="resetForm"
    >
      <el-form :model="form" label-width="80px">
        <el-form-item label="名称">
          <el-input v-model="form.name" placeholder="如：智谱文本、MiniMax图片" />
        </el-form-item>
        <el-form-item label="提供商">
          <el-select v-model="form.provider" @change="onProviderChange" style="width: 100%">
            <el-option
              v-for="provider in providerOptions"
              :key="provider.value"
              :label="provider.label"
              :value="provider.value"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="用途">
          <el-select v-model="form.service_type" @change="onServiceTypeChange" style="width: 100%">
            <el-option label="文本生成" value="text" :disabled="isProviderServiceTypeDisabled(form.provider, 'text')" />
            <el-option label="图片生成" value="image" :disabled="isProviderServiceTypeDisabled(form.provider, 'image')" />
            <el-option label="视频生成" value="video" :disabled="isProviderServiceTypeDisabled(form.provider, 'video')" />
            <el-option label="语音合成" value="tts" :disabled="isProviderServiceTypeDisabled(form.provider, 'tts')" />
          </el-select>
        </el-form-item>
        <el-form-item label="Base URL">
          <el-input v-model="form.base_url" placeholder="https://api.openai.com/v1" />
        </el-form-item>
        <el-form-item label="API Key">
          <el-input v-model="form.api_key" type="password" show-password placeholder="sk-..." />
        </el-form-item>
        <el-form-item label="模型">
          <div style="display: flex; gap: 8px; width: 100%">
            <el-select
              v-model="form.model"
              filterable
              allow-create
              placeholder="输入或选择模型"
              style="flex: 1"
              :loading="loadingModels"
            >
              <el-option
                v-for="model in modelsList"
                :key="model.id"
                :label="model.name"
                :value="model.id"
              />
            </el-select>
            <el-button
              type="primary"
              plain
              @click="fetchModels"
              :loading="loadingModels"
              :disabled="!form.base_url || !form.api_key"
            >
              获取列表
            </el-button>
          </div>
          <div style="font-size: 12px; color: #999; margin-top: 4px">
            输入框可手动输入，也可点击"获取列表"优先从官方接口获取；接口不可用时显示预设建议
            <template v-if="form.provider === 'xiaomi' && form.service_type === 'text'">
              <br/>Token Plan 国内集群默认：https://token-plan-cn.xiaomimimo.com/v1，API Key 通常为 tp-xxxxx。
              <br/>小米文本推荐：mimo-v2.5-pro 适合剧本长文，mimo-v2-flash 适合高并发低成本。
            </template>
            <template v-if="form.provider === 'xiaomi' && form.service_type === 'tts'">
              <br/>Token Plan 国内集群默认：https://token-plan-cn.xiaomimimo.com/v1，API Key 通常为 tp-xxxxx。
              <br/>小米 TTS 推荐：mimo-v2.5-tts，合成文本放在 assistant message 中。
            </template>
            <template v-if="form.provider === 'agnes' && form.service_type === 'text'">
              <br/>Agnes AI 文本推荐：agnes-2.0-flash 适合推理/代码/Agent；agnes-1.5-flash 适合通用对话。
            </template>
            <template v-if="form.provider === 'agnes' && form.service_type === 'image'">
              <br/>Agnes AI 图片推荐：agnes-image-2.1-flash 适合高密度生成与编辑；agnes-image-2.0-flash 偏快速文生图。
            </template>
            <template v-if="form.provider === 'aigc2d' && form.service_type === 'image'">
              <br/>AIGC2D 可灵图片默认使用 kling-v2；传入多张参考图时自动走多图参考接口（最多取前 4 张）。
            </template>
            <template v-if="form.provider === 'aigc2d' && form.service_type === 'video'">
              <br/>AIGC2D 可灵视频默认使用 kling-v3 标准模式；专业 1080P 和原生音频会增加费用。
            </template>
            <template v-if="form.provider === 'duoyuanx' && form.service_type === 'video'">
              <br/>多元星 Kling 3.0 默认生成 5 秒、720P、9:16、静音视频，并锁定首帧参考图。
            </template>
            <template v-if="form.service_type === 'video'">
              <br/>视频模型参考：智谱 = cogvideox，MiniMax = MiniMax-Hailuo-01，Agnes = agnes-video-v2.0（当前免费）
            </template>
          </div>
        </el-form-item>
        <el-form-item v-if="form.provider === 'xiaomi' && form.service_type === 'tts'" label="音色">
          <el-select v-model="form.extra_params.voice" filterable allow-create style="width: 100%">
            <el-option label="MiMo 默认" value="mimo_default" />
            <el-option label="冰糖（中文女声）" value="冰糖" />
            <el-option label="茉莉（中文女声）" value="茉莉" />
            <el-option label="苏打（中文男声）" value="苏打" />
            <el-option label="白桦（中文男声）" value="白桦" />
            <el-option label="Mia（英文女声）" value="Mia" />
            <el-option label="Chloe（英文女声）" value="Chloe" />
            <el-option label="Milo（英文男声）" value="Milo" />
            <el-option label="Dean（英文男声）" value="Dean" />
          </el-select>
        </el-form-item>
        <template v-if="form.provider === 'aigc2d' && form.service_type === 'video'">
          <el-form-item label="视频模式">
            <el-select v-model="form.extra_params.mode" style="width: 100%">
              <el-option label="标准 720P（省费用）" value="std" />
              <el-option label="专业 1080P" value="pro" />
            </el-select>
          </el-form-item>
          <el-form-item label="时长">
            <el-select v-model="form.extra_params.duration" style="width: 100%">
              <el-option label="5 秒" :value="5" />
              <el-option label="10 秒" :value="10" />
            </el-select>
          </el-form-item>
          <el-form-item label="画幅">
            <el-select v-model="form.extra_params.aspect_ratio" style="width: 100%">
              <el-option label="竖屏 9:16" value="9:16" />
              <el-option label="横屏 16:9" value="16:9" />
              <el-option label="方形 1:1" value="1:1" />
            </el-select>
          </el-form-item>
          <el-form-item label="原生音频">
            <el-switch
              v-model="form.extra_params.sound"
              active-value="on"
              inactive-value="off"
              active-text="开启（增加费用）"
              inactive-text="关闭"
            />
          </el-form-item>
        </template>
        <el-form-item label="设为默认">
          <el-switch v-model="form.is_default" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showDialog = false">取消</el-button>
        <el-button @click="saveConfig" :loading="saving">直接保存</el-button>
        <el-button type="primary" @click="testAndSave" :loading="testingForm">
          测试并保存
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import api from '../api'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  isProviderServiceTypeDisabled,
  normalizedServiceTypeForProvider,
  providerDefaultsFor,
  providerLabels,
  providerOptions,
} from '../utils/aiProviders.mjs'

const loading = ref(false)
const saving = ref(false)
const testingId = ref<number | null>(null)
const testingForm = ref(false)
const loadingModels = ref(false)
const configs = ref<any[]>([])
const modelsList = ref<any[]>([])
const showDialog = ref(false)
const isEditing = ref(false)
const editingId = ref<number | null>(null)

const defaultForm = () => ({
  name: '',
  provider: 'zhipu',
  base_url: 'https://open.bigmodel.cn/api/paas/v4',
  api_key: '',
  model: 'glm-4-flash',
  service_type: 'text',
  is_default: true,
  extra_params: {
    voice: 'mimo_default',
    format: 'wav',
  } as Record<string, any>,
})

const defaultVideoForm = () => ({
  name: '',
  provider: 'zhipu',
  base_url: 'https://open.bigmodel.cn/api/paas/v4',
  api_key: '',
  model: 'CogVideoX-Flash',
  service_type: 'video',
  is_default: true,
})

const form = ref(defaultForm())

function onProviderChange(provider: string) {
  clearAigc2dVideoParams()
  const st = normalizedServiceTypeForProvider(provider, form.value.service_type)
  form.value.service_type = st
  const defaults = providerDefaultsFor(provider, st)
  if (defaults) {
    form.value.base_url = defaults.base_url
    form.value.model = defaults.model
  }
  ensureExtraParams()
}

function onServiceTypeChange(serviceType: string) {
  clearAigc2dVideoParams()
  const normalized = normalizedServiceTypeForProvider(form.value.provider, serviceType)
  form.value.service_type = normalized
  const defaults = providerDefaultsFor(form.value.provider, normalized)
  if (defaults) {
    form.value.base_url = defaults.base_url
    form.value.model = defaults.model
  }
  ensureExtraParams()
}

function clearAigc2dVideoParams() {
  if (!form.value.extra_params) return
  delete form.value.extra_params.mode
  delete form.value.extra_params.duration
  delete form.value.extra_params.aspect_ratio
  delete form.value.extra_params.sound
}

function ensureExtraParams() {
  if (!form.value.extra_params) form.value.extra_params = {}
  if (form.value.provider === 'xiaomi' && form.value.service_type === 'tts') {
    form.value.extra_params.voice = form.value.extra_params.voice || 'mimo_default'
    form.value.extra_params.format = form.value.extra_params.format || 'wav'
  }
  if (form.value.provider === 'aigc2d' && form.value.service_type === 'video') {
    form.value.extra_params.mode = form.value.extra_params.mode || 'std'
    form.value.extra_params.duration = form.value.extra_params.duration || 5
    form.value.extra_params.aspect_ratio = form.value.extra_params.aspect_ratio || '9:16'
    form.value.extra_params.sound = form.value.extra_params.sound || 'off'
  }
}

function resetForm() {
  form.value = defaultForm()
  isEditing.value = false
  editingId.value = null
  modelsList.value = []
}

function openAdd() {
  resetForm()
  showDialog.value = true
}

async function openEdit(id: number) {
  isEditing.value = true
  editingId.value = id
  showDialog.value = true
  try {
    const config: any = await api.get(`/settings/ai-configs/${id}`)
    form.value = {
      name: config.name,
      provider: config.provider,
      base_url: config.base_url,
      api_key: config.api_key,  // 直接填入真实 Key
      model: config.model || '',
      service_type: config.service_type,
      is_default: config.is_default,
      extra_params: config.extra_params || { voice: 'mimo_default', format: 'wav' },
    }
    ensureExtraParams()
  } catch {
    ElMessage.error('加载配置失败')
  }
}

async function loadConfigs() {
  loading.value = true
  try { configs.value = await api.get('/settings/ai-configs') }
  finally { loading.value = false }
}

async function saveConfig() {
  if (!form.value.base_url) return ElMessage.warning('请填写 Base URL')
  if (!form.value.api_key) return ElMessage.warning('请填写 API Key')

  saving.value = true
  try {
    if (isEditing.value && editingId.value) {
      await api.put(`/settings/ai-configs/${editingId.value}`, form.value)
      ElMessage.success('更新成功')
    } else {
      await api.post('/settings/ai-configs', form.value)
      ElMessage.success('添加成功')
    }
    showDialog.value = false
    loadConfigs()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '保存失败')
  } finally { saving.value = false }
}

async function testAndSave() {
  if (!form.value.base_url || !form.value.api_key) return ElMessage.warning('请填写 Base URL 和 API Key')

  testingForm.value = true
  try {
    const res: any = await api.post('/settings/ai-configs/test', form.value)
    if (res.success) {
      ElMessage.success(res.message)
      await saveConfig()
    } else {
      ElMessageBox.confirm(
        `测试结果: ${res.message}\n\n是否仍然保存？`,
        '测试失败',
        { confirmButtonText: '仍然保存', cancelButtonText: '取消', type: 'warning' }
      ).then(async () => {
        await saveConfig()
      }).catch(() => {})
    }
  } catch (e: any) {
    ElMessage.error('测试请求失败')
  } finally { testingForm.value = false }
}

async function testConfig(id: number) {
  testingId.value = id
  try {
    const res: any = await api.post(`/settings/ai-configs/${id}/test`)
    if (res.success) {
      ElMessage({ type: 'success', message: res.message, duration: 5000 })
    } else {
      ElMessage({ type: 'error', message: res.message, duration: 8000 })
    }
  } catch (e: any) {
    ElMessage.error('测试请求失败')
  } finally { testingId.value = null }
}

async function deleteConfig(id: number) {
  await ElMessageBox.confirm('确定删除该配置？', '确认')
  await api.delete(`/settings/ai-configs/${id}`)
  ElMessage.success('已删除')
  loadConfigs()
}

async function fetchModels() {
  if (!form.value.base_url || !form.value.api_key) {
    ElMessage.warning('请先填写 Base URL 和 API Key')
    return
  }

  loadingModels.value = true
  try {
    const res: any = await api.post('/settings/ai-configs/models', form.value)
    if (res.success) {
      modelsList.value = res.models || []
      if (res.models && res.models.length > 0) {
        ElMessage.success(res.message)
      } else {
        ElMessage.info('该接口未返回模型列表，请手动输入模型名称')
      }
    } else {
      ElMessage.warning(res.message)
    }
  } catch (e: any) {
    ElMessage.error('获取模型列表失败')
  } finally {
    loadingModels.value = false
  }
}

onMounted(loadConfigs)
</script>
