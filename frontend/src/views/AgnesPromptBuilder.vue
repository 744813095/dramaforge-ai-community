<template>
  <div class="agnes-page">
    <div class="page-head">
      <div>
        <h2>Agnes 视频提示词工坊</h2>
        <p>三段式公式：参考素材 + 核心创意 + 画面过程。手机端可编辑、复制、一键送 Agnes。</p>
      </div>
      <el-button @click="resetForm">
        <el-icon><RefreshRight /></el-icon>
        重置
      </el-button>
    </div>

    <!-- 顶部：预设 -->
    <el-card class="panel preset-panel">
      <template #header>
        <strong>业务预设</strong>
      </template>
      <div class="preset-grid">
        <el-button
          v-for="p in presets"
          :key="p.key"
          size="small"
          :type="activePreset === p.key ? 'primary' : 'default'"
          @click="applyPreset(p)"
        >
          {{ p.label }}
        </el-button>
      </div>
    </el-card>

    <!-- 基础参数 -->
    <el-card class="panel">
      <template #header><strong>基础参数</strong></template>
      <el-form label-position="top" class="meta-form">
        <div class="grid-2">
          <el-form-item label="生成模式">
            <el-select v-model="form.mode" @change="onModeChange">
              <el-option label="多模态融合（人物图+动作视频+音频）" value="multimodal" />
              <el-option label="图生视频（首帧/尾帧）" value="image_to_video" />
              <el-option label="纯文字生成" value="text_only" />
            </el-select>
          </el-form-item>
          <el-form-item label="画幅">
            <el-segmented v-model="form.aspect_ratio" :options="[
              { label: '竖屏 9:16', value: '9:16' },
              { label: '横屏 16:9', value: '16:9' },
              { label: '方形 1:1', value: '1:1' },
            ]" />
          </el-form-item>
        </div>
        <div class="grid-3">
          <el-form-item label="时长（秒）">
            <el-input-number v-model="form.duration_sec" :min="1" :max="60" :step="1" />
          </el-form-item>
          <el-form-item label="风格">
            <el-input v-model="form.style" placeholder="写实电影质感 / 国漫彩漫风格" />
          </el-form-item>
          <el-form-item label="特殊运镜">
            <el-input v-model="form.camera_special" placeholder="航拍 / 慢动作（留空=普通运镜）" />
          </el-form-item>
        </div>
        <el-form-item>
          <el-checkbox v-model="form.is_one_cut">一镜到底</el-checkbox>
          <el-checkbox v-model="form.no_bgm">不加 BGM</el-checkbox>
          <el-checkbox v-model="form.no_readable_text">不出现文字/Logo</el-checkbox>
          <el-checkbox v-model="form.no_extra_people">不出现路人</el-checkbox>
        </el-form-item>
      </el-form>
    </el-card>

    <!-- 核心创意 -->
    <el-card class="panel">
      <template #header><strong>核心创意（5 要素）</strong></template>
      <el-form label-position="top">
        <el-form-item label="主体">
          <el-input v-model="form.subject" placeholder="谁/什么（如：穿深色风衣的年轻男子）" />
        </el-form-item>
        <el-form-item label="地点">
          <el-input v-model="form.location" placeholder="在哪里（如：海边木栈道）" />
        </el-form-item>
        <el-form-item label="事件">
          <el-input v-model="form.event" placeholder="做什么（如：走向灯塔，取相机拍摄海面）" />
        </el-form-item>
      </el-form>
    </el-card>

    <!-- 参考素材（多模态/图生视频时启用） -->
    <el-card v-if="form.mode !== 'text_only'" class="panel">
      <template #header>
        <div class="card-head">
          <strong>参考素材</strong>
          <el-button size="small" @click="addMaterial">
            <el-icon><Plus /></el-icon> 新增素材
          </el-button>
        </div>
      </template>
      <div v-for="(m, idx) in form.materials" :key="idx" class="material-row">
        <div class="material-grid">
          <el-form-item label="类型">
            <el-select v-model="m.kind">
              <el-option label="图片" value="image" />
              <el-option label="视频" value="video" />
              <el-option label="音频" value="audio" />
            </el-select>
          </el-form-item>
          <el-form-item label="用途">
            <el-select v-model="m.role">
              <el-option v-for="r in materialRoles" :key="r" :label="r" :value="r" />
            </el-select>
          </el-form-item>
          <el-form-item label="编号（自动）">
            <el-input :model-value="`@${indexLabel(m.kind)}${idx + 1}`" disabled />
          </el-form-item>
          <el-form-item v-if="m.kind === 'image'" label="首/尾帧">
            <el-checkbox v-model="m.is_keyframe_head">首帧</el-checkbox>
            <el-checkbox v-model="m.is_keyframe_tail">尾帧</el-checkbox>
          </el-form-item>
        </div>
        <el-form-item label="锁定特征描述">
          <el-input v-model="m.description" type="textarea" :rows="2"
            placeholder="例如：亚洲面部特征，浅蓝色长卷发，冷感妆容" />
        </el-form-item>
        <el-form-item v-if="m.role === '音频复用' || m.role === '音色参考'" label="歌词（可选）">
          <el-input v-model="m.audio_lyrics" type="textarea" :rows="2"
            placeholder='如："在你的心里我是否就是唯一..."' />
        </el-form-item>
        <el-button type="danger" text size="small" @click="form.materials.splice(idx, 1)">
          <el-icon><Delete /></el-icon> 删除该素材
        </el-button>
      </div>
    </el-card>

    <!-- 镜头列表 -->
    <el-card class="panel">
      <template #header>
        <div class="card-head">
          <strong>画面过程（按时间轴分段）</strong>
          <el-button size="small" @click="addShot">
            <el-icon><Plus /></el-icon> 新增镜头
          </el-button>
        </div>
      </template>
      <div v-for="(s, idx) in form.shots" :key="idx" class="shot-row">
        <div class="shot-time-row">
          <el-input-number v-model="s.start_sec" :min="0" :step="1" :precision="1" size="small"
            style="width: 90px" /> 秒 →
          <el-input-number v-model="s.end_sec" :min="s.start_sec + 0.1" :step="1" :precision="1" size="small"
            style="width: 90px" /> 秒
          <el-tag v-if="s.continues_from_prev" size="small" type="warning">续说</el-tag>
          <el-tag v-if="s.dialogue_is_offscreen" size="small" type="info">画外音</el-tag>
          <el-tag v-if="s.no_bgm" size="small" type="success">无BGM</el-tag>
        </div>
        <div class="shot-grid">
          <el-form-item label="景别">
            <el-select v-model="s.scale">
              <el-option v-for="sc in shotScales" :key="sc" :label="sc" :value="sc" />
            </el-select>
          </el-form-item>
          <el-form-item label="运镜">
            <el-select v-model="s.camera">
              <el-option v-for="cm in cameraMoves" :key="cm" :label="cm" :value="cm" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <el-checkbox v-model="s.dialogue_is_offscreen">画外音</el-checkbox>
            <el-checkbox v-model="s.continues_from_prev" :disabled="idx === 0">续上shot</el-checkbox>
            <el-checkbox v-model="s.no_bgm">无BGM</el-checkbox>
          </el-form-item>
        </div>
        <el-form-item label="动作描述">
          <el-input v-model="s.action" type="textarea" :rows="2"
            placeholder="具体动作（看得见），如：迈步向前，雨伞倾斜" />
        </el-form-item>
        <el-form-item label="台词（原文）">
          <el-input v-model="s.dialogue" type="textarea" :rows="2"
            placeholder="画内台词原文，注意与时长对齐" />
        </el-form-item>
        <el-form-item label="音效/环境音">
          <el-input v-model="s.sound" placeholder="雨声/脚步声/静默" />
        </el-form-item>
        <el-button type="danger" text size="small" @click="form.shots.splice(idx, 1)">
          <el-icon><Delete /></el-icon> 删除该镜头
        </el-button>
      </div>
    </el-card>

    <!-- 反向约束追加 -->
    <el-card class="panel">
      <template #header><strong>反向约束（追加）</strong></template>
      <div v-for="(extra, idx) in form.extras" :key="idx" class="extra-row">
        <el-input v-model="form.extras[idx]" placeholder="如：不要出现 Logo / 不要慢动作" />
        <el-button type="danger" text @click="form.extras.splice(idx, 1)">删除</el-button>
      </div>
      <el-button size="small" @click="form.extras.push('')">
        <el-icon><Plus /></el-icon> 添加反向约束
      </el-button>
    </el-card>

    <!-- 操作 -->
    <div class="action-row">
      <el-button type="primary" size="large" :loading="loading" @click="onGenerate">
        <el-icon><MagicStick /></el-icon>
        生成提示词
      </el-button>
      <el-button size="large" @click="copyToClipboard" :disabled="!result.prompt">
        <el-icon><CopyDocument /></el-icon>
        复制结果
      </el-button>
    </div>

    <!-- 预览结果 -->
    <el-card v-if="result.prompt" class="panel result-panel">
      <template #header>
        <div class="card-head">
          <strong>生成的提示词（{{ result.word_count }} 字）</strong>
          <el-tag size="small">{{ result.mode }} / {{ result.aspect_ratio }}</el-tag>
        </div>
      </template>
      <pre class="prompt-preview">{{ result.prompt }}</pre>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  agnesPromptApi,
  type AgnesMaterial,
  type AgnesPromptRequest,
  type AgnesPromptResponse,
  type AgnesShot,
  type AgnesPreset,
  type AgnesSkeleton,
} from '../api/agnesPrompt'

const form = reactive<AgnesPromptRequest>({
  mode: 'multimodal',
  duration_sec: 8,
  aspect_ratio: '9:16',
  style: '写实电影质感',
  is_one_cut: false,
  subject: '',
  location: '',
  event: '',
  camera_special: '',
  materials: [
    {
      index: 1,
      kind: 'image',
      role: '人物参考',
      description: '亚洲面部特征，冷感妆容',
    },
  ],
  shots: [
    { start_sec: 0, end_sec: 4, scale: '远景', camera: '侧向跟拍', action: '', dialogue: '', sound: '' },
    { start_sec: 4, end_sec: 8, scale: '中景', camera: '推进', action: '', dialogue: '', sound: '' },
  ],
  no_bgm: true,
  no_readable_text: false,
  no_extra_people: false,
  extras: [],
})

const presets = ref<AgnesPreset[]>([])
const materialRoles = ref<string[]>([])
const shotScales = ref<string[]>([])
const cameraMoves = ref<string[]>([])
const activePreset = ref('')
const loading = ref(false)
const result = ref<AgnesPromptResponse>({
  prompt: '',
  mode: 'multimodal',
  duration_sec: 8,
  aspect_ratio: '9:16',
  fingerprint: '',
  word_count: 0,
})

function indexLabel(kind: string): string {
  return kind === 'image' ? '图片' : kind === 'video' ? '视频' : '音频'
}

function addMaterial() {
  const idx = form.materials.length + 1
  form.materials.push({
    index: idx,
    kind: 'image',
    role: '物体参考',
    description: '',
  })
}

function addShot() {
  const last = form.shots[form.shots.length - 1]
  const start = last ? last.end_sec : 0
  form.shots.push({
    start_sec: start,
    end_sec: start + 3,
    scale: '中景',
    camera: '固定',
    action: '',
    dialogue: '',
    sound: '',
  })
}

function applyPreset(p: AgnesPreset) {
  activePreset.value = p.key
  form.style = p.style
  form.aspect_ratio = p.aspect_ratio
  form.is_one_cut = p.is_one_cut
  form.no_bgm = p.no_bgm
  ElMessage.success(`已应用：${p.label}`)
}

function onModeChange() {
  if (form.mode === 'text_only') {
    form.materials = []
  } else if (form.materials.length === 0) {
    addMaterial()
  }
}

function resetForm() {
  Object.assign(form, {
    mode: 'multimodal',
    duration_sec: 8,
    aspect_ratio: '9:16',
    style: '写实电影质感',
    is_one_cut: false,
    subject: '',
    location: '',
    event: '',
    camera_special: '',
    materials: [{ index: 1, kind: 'image', role: '人物参考', description: '亚洲面部特征' }],
    shots: [
      { start_sec: 0, end_sec: 4, scale: '远景', camera: '侧向跟拍', action: '', dialogue: '', sound: '' },
      { start_sec: 4, end_sec: 8, scale: '中景', camera: '推进', action: '', dialogue: '', sound: '' },
    ],
    no_bgm: true,
    no_readable_text: false,
    no_extra_people: false,
    extras: [],
  })
  result.value = {
    prompt: '',
    mode: 'multimodal',
    duration_sec: 8,
    aspect_ratio: '9:16',
    fingerprint: '',
    word_count: 0,
  }
  activePreset.value = ''
}

async function onGenerate() {
  loading.value = true
  try {
    // 同步 material.index 重新编号
    const materials: AgnesMaterial[] = form.materials.map((m, i) => ({
      ...m,
      index: i + 1,
    }))
    const payload: AgnesPromptRequest = {
      ...form,
      materials,
      // 清理空字符串
      extras: form.extras.filter((e) => e && e.trim()),
    }
    const res = await agnesPromptApi.preview(payload)
    result.value = res
    ElMessage.success(`生成成功（${res.word_count} 字）`)
  } catch (e) {
    console.error(e)
  } finally {
    loading.value = false
  }
}

async function copyToClipboard() {
  if (!result.value.prompt) return
  try {
    await navigator.clipboard.writeText(result.value.prompt)
    ElMessage.success('已复制到剪贴板')
  } catch {
    ElMessage.warning('复制失败，请手动选择')
  }
}

onMounted(async () => {
  try {
    const [p, sk] = await Promise.all([
      agnesPromptApi.presets(),
      agnesPromptApi.skeleton(),
    ])
    presets.value = p
    materialRoles.value = sk.material_roles
    shotScales.value = sk.shot_scales
    cameraMoves.value = sk.camera_moves
  } catch (e) {
    console.error('加载 Agnes 模板失败', e)
  }
})
</script>

<style scoped>
.agnes-page {
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 16px;
  max-width: 1200px;
  margin: 0 auto;
}
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
.page-head h2 { margin: 0 0 4px; }
.page-head p { margin: 0; color: var(--el-text-color-secondary); font-size: 13px; }
.panel { margin: 0; }
.preset-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.grid-2, .grid-3 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 12px;
}
.grid-3 {
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
}
.card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.material-row, .shot-row {
  border: 1px dashed var(--el-border-color);
  border-radius: 6px;
  padding: 12px;
  margin-bottom: 12px;
}
.material-grid, .shot-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 8px;
}
.shot-time-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.extra-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}
.action-row {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  position: sticky;
  bottom: 16px;
  background: var(--el-bg-color);
  padding: 12px 0;
  z-index: 10;
}
.result-panel { border: 2px solid var(--el-color-primary); }
.prompt-preview {
  background: var(--el-fill-color-blank);
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  padding: 12px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 600px;
  overflow: auto;
}
@media (max-width: 640px) {
  .agnes-page { padding: 8px; }
  .material-grid, .shot-grid {
    grid-template-columns: 1fr;
  }
}
</style>
