<template>
  <div class="ai-video-page">
    <div class="page-head">
      <div>
        <h2>AI 知识视频</h2>
        <p>先出文稿审阅，再合成 16:9 横屏成片。</p>
      </div>
      <div class="head-actions">
        <el-button @click="loadRecentTasks">
          <el-icon><RefreshRight /></el-icon>
          刷新
        </el-button>
      </div>
    </div>

    <el-steps :active="step" finish-status="success" align-center class="flow-steps">
      <el-step title="配方" description="选题与参数" />
      <el-step title="文稿" description="审阅与改写" />
      <el-step title="成片" description="合成与发布" />
    </el-steps>

    <!-- Step 1: Recipe -->
    <el-card v-show="step === 0" class="panel">
      <template #header>
        <div class="panel-head">
          <div>
            <strong>生成配方</strong>
            <span>固定 16:9 / 1920x1080</span>
          </div>
        </div>
      </template>

      <el-form label-position="top" class="recipe-form">
        <el-form-item label="视频类型">
          <el-segmented v-model="form.video_type" :options="videoTypes" />
        </el-form-item>

        <el-form-item label="关键词">
          <el-input v-model="form.keyword" clearable placeholder="留空自动生成今日 AI 选题">
            <template #append>
              <el-button :loading="generatingIdea" @click="generateIdea">
                <el-icon><MagicStick /></el-icon>
              </el-button>
            </template>
          </el-input>
        </el-form-item>

        <el-form-item label="目标受众">
          <el-input v-model="form.audience" />
        </el-form-item>

        <el-form-item label="语气">
          <el-input v-model="form.tone" />
        </el-form-item>

        <el-form-item label="文稿模型">
          <el-select v-model="form.text_config_id" clearable placeholder="默认文本模型" style="width: 100%">
            <el-option
              v-for="item in textModels"
              :key="item.id"
              :label="modelLabel(item)"
              :value="item.id"
            />
          </el-select>
        </el-form-item>

        <el-form-item label="时长">
          <div class="duration-row">
            <el-slider v-model="form.duration_seconds" :min="60" :max="180" :step="10" />
            <el-input-number v-model="form.duration_seconds" :min="60" :max="180" :step="10" />
          </div>
        </el-form-item>

        <div class="toggle-grid">
          <el-checkbox v-model="form.burn_subtitles">烧录字幕</el-checkbox>
          <el-checkbox v-model="form.include_bgm">加入 BGM</el-checkbox>
        </div>
        <el-form-item label="发布模式">
          <el-segmented v-model="form.publish_profile" :options="[{ label: '发布', value: 'publish' }, { label: '预览', value: 'preview' }]" />
        </el-form-item>
        <el-form-item label="资料模式">
          <el-segmented v-model="form.research_mode" :options="[{ label: '自动研究', value: 'automatic' }, { label: '指定来源', value: 'provided_sources' }]" />
        </el-form-item>
        <el-form-item v-if="form.research_mode === 'provided_sources'" label="来源 URL（每行一个）">
          <el-input v-model="sourceUrlsText" type="textarea" :rows="3" />
        </el-form-item>
      </el-form>

      <div class="step-actions">
        <el-button type="primary" :loading="drafting" @click="generateDraft">
          生成文稿
        </el-button>
      </div>
    </el-card>

    <!-- Step 2: Draft review -->
    <div v-show="step === 1" class="draft-grid">
      <el-card class="panel">
        <template #header>
          <div class="panel-head">
            <div>
              <strong>整片口播稿</strong>
              <span>可直接改字，或按意见让 AI 重写</span>
            </div>
            <el-button text type="primary" :loading="drafting" @click="generateDraft">重新生成文稿</el-button>
          </div>
        </template>

        <div class="topic-box" v-if="draft.topic">
          <div class="topic-title">{{ draft.topic.title || '未命名选题' }}</div>
          <p>{{ draft.topic.summary }}</p>
          <el-input v-model="draft.topic.title" placeholder="选题标题" class="mt-8" />
          <el-input v-model="draft.topic.summary" type="textarea" :rows="2" placeholder="选题摘要" class="mt-8" />
        </div>

        <el-input
          v-model="draft.script"
          type="textarea"
          :rows="14"
          placeholder="整片口播文案"
          class="script-area"
        />

        <div v-if="draft.warnings?.length" class="notice warning mt-12">
          <span v-for="item in draft.warnings" :key="item">{{ item }}</span>
        </div>
      </el-card>

      <el-card class="panel">
        <template #header>
          <div class="panel-head">
            <div>
              <strong>分页文案</strong>
              <span>共 {{ draft.shots?.length || 0 }} 页，口播会按页合成</span>
            </div>
          </div>
        </template>

        <div class="shot-list">
          <div v-for="(shot, index) in draft.shots" :key="index" class="shot-card">
            <div class="shot-head">
              <strong>第 {{ index + 1 }} 页</strong>
              <el-tag size="small" type="info">{{ shot.transition || 'fade' }}</el-tag>
            </div>
            <el-input v-model="shot.title" placeholder="页面标题" />
            <el-input
              v-model="shot.narration"
              type="textarea"
              :rows="3"
              placeholder="本页口播"
              class="mt-8"
            />
            <el-input
              v-model="shot.on_screen_text"
              placeholder="屏幕要点"
              class="mt-8"
            />
            <el-input
              :model-value="(shot.bullets || []).join(' / ')"
              placeholder="要点，用 / 分隔，最多 3 条"
              class="mt-8"
              @update:model-value="(val) => updateBullets(shot, val)"
            />
          </div>
        </div>

        <div class="revise-box">
          <strong>按意见改写</strong>
          <el-select v-model="reviseConfigId" clearable placeholder="选择改写用的文本模型" style="width: 100%">
            <el-option
              v-for="item in textModels"
              :key="item.id"
              :label="modelLabel(item)"
              :value="item.id"
            />
          </el-select>
          <el-segmented v-model="reviseScope" :options="reviseScopeOptions" />
          <el-input
            v-model="feedback"
            type="textarea"
            :rows="3"
            placeholder="例如：开场直接讲价值，去掉套话；第 3 页再具体一点；语气更像真人讲解"
          />
          <el-button type="primary" plain :loading="revising" :disabled="!feedback.trim()" @click="reviseDraft">
            用所选模型改写
          </el-button>
        </div>

        <div class="step-actions">
          <el-button @click="step = 0">上一步</el-button>
          <el-button type="primary" :loading="starting" :disabled="!canProduce" @click="startGeneration">
            确认文稿并生成视频
          </el-button>
        </div>
      </el-card>
    </div>

    <!-- Step 3: Produce -->
    <div v-show="step === 2" class="workspace-grid">
      <el-card class="panel">
        <template #header>
          <div class="panel-head">
            <div>
              <strong>任务进度</strong>
              <span>{{ task ? taskStatusLabel(task.status) : '等待启动' }}</span>
            </div>
            <el-tag v-if="task" :type="taskStatusType(task.status)">{{ taskStatusLabel(task.status) }}</el-tag>
          </div>
        </template>

        <div v-if="task" class="task-panel">
          <div class="progress-row">
            <span>{{ task.name }}</span>
            <strong>{{ task.progress || 0 }}%</strong>
          </div>
          <el-progress :percentage="task.progress || 0" :status="task.status === 'failed' ? 'exception' : undefined" />

          <div v-if="warnings.length" class="notice warning">
            <span v-for="item in warnings" :key="item">{{ item }}</span>
          </div>
          <div v-if="task.error" class="notice danger">
            <span>{{ task.error }}</span>
          </div>

          <div v-if="factPanel.visible" class="fact-quality-panel">
            <div class="fact-head">
              <strong>事实核验 / 质检</strong>
              <el-tag :type="factPanel.publishable ? 'success' : 'warning'" size="small">
                {{ factPanel.publishable ? '可发布' : '需复核/不可发布' }}
              </el-tag>
            </div>
            <p v-if="factPanel.topic">主题：{{ factPanel.topic }}</p>
            <p>来源 {{ factPanel.sourceCount }} · Claims {{ factPanel.claimCount }}</p>
            <p v-if="factPanel.shotPackages">ShotPackage {{ factPanel.shotPackages }}</p>
            <p v-if="result.visual_review_required">画面复核：{{ result.visual_review_required }}</p>
          </div>

          <div class="step-actions">
            <el-button @click="step = 1">返回改文稿</el-button>
            <el-button type="primary" plain :loading="starting" @click="startGeneration">重新合成</el-button>
          </div>
        </div>
        <el-empty v-else description="确认文稿后开始合成" :image-size="76" />
      </el-card>

      <el-card class="panel">
        <template #header>
          <div class="panel-head">
            <div>
              <strong>成片与发布包</strong>
              <span>{{ result.video_url ? '可预览下载' : '合成完成后显示' }}</span>
            </div>
          </div>
        </template>

        <div v-if="result.video_url" class="result-layout">
          <video :src="result.video_url" controls preload="metadata" />

          <div class="publish-box">
            <div class="publish-title">{{ publish.title || result.topic?.title }}</div>
            <p>{{ publish.description || result.topic?.summary }}</p>
            <div class="tag-row">
              <el-tag v-for="tag in publish.tags || []" :key="tag" size="small">{{ tag }}</el-tag>
            </div>
            <div class="asset-actions">
              <el-link :href="result.video_url" target="_blank" type="primary">MP4</el-link>
              <el-link v-if="result.srt_url" :href="result.srt_url" target="_blank" type="primary">SRT</el-link>
              <el-button text type="primary" @click="copyPublishText">
                <el-icon><DocumentCopy /></el-icon>
                复制文案
              </el-button>
            </div>
          </div>

          <div class="quality-grid">
            <div>
              <span>规格</span>
              <strong>{{ quality.width || 1920 }}x{{ quality.height || 1080 }}</strong>
            </div>
            <div>
              <span>时长</span>
              <strong>{{ Math.round(quality.duration || 0) }}s</strong>
            </div>
            <div>
              <span>音轨</span>
              <strong>{{ quality.has_audio ? '有' : '静音' }}</strong>
            </div>
            <div>
              <span>字幕</span>
              <strong>{{ quality.burned_subtitles ? '已烧录' : '外挂' }}</strong>
            </div>
            <div>
              <span>画面</span>
              <strong>{{ slideModeLabel }}</strong>
            </div>
          </div>
        </div>
        <el-empty v-else description="暂无成片" :image-size="76" />
      </el-card>
    </div>

    <el-card class="panel recent-panel">
      <template #header>
        <div class="panel-head">
          <div>
            <strong>最近生成</strong>
            <span>AI 知识视频任务</span>
          </div>
        </div>
      </template>

      <el-table :data="recentTasks" size="small" empty-text="暂无任务">
        <el-table-column prop="id" label="任务" width="74" />
        <el-table-column label="选题" min-width="220" show-overflow-tooltip>
          <template #default="{ row }">
            {{ row.result?.topic?.title || row.result?.publish?.title || row.name }}
          </template>
        </el-table-column>
        <el-table-column prop="name" label="当前步骤" min-width="180" show-overflow-tooltip />
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="taskStatusType(row.status)" size="small">{{ taskStatusLabel(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="进度" width="120">
          <template #default="{ row }">
            <el-progress :percentage="row.progress || 0" :stroke-width="8" :show-text="false" />
          </template>
        </el-table-column>
        <el-table-column label="操作" width="160">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click="openTask(row.id)">查看</el-button>
            <el-link v-if="row.result?.video_url" :href="row.result.video_url" target="_blank" type="success">MP4</el-link>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import api from '../api'

type AiVideoTask = {
  id: string
  name: string
  status: string
  progress: number
  error?: string | null
  result: Record<string, any>
}

type TextModel = {
  id: number
  name: string
  provider: string
  model?: string
  is_default?: boolean
}

type DraftShot = {
  title: string
  narration: string
  on_screen_text?: string
  bullets?: string[]
  transition?: string
  [key: string]: any
}

type Draft = {
  topic: { title?: string; summary?: string; angle?: string }
  script: string
  shots: DraftShot[]
  warnings?: string[]
  logs?: string[]
  text_config_id?: number | null
}

const STORAGE_KEY = 'dramaforge_ai_video_task'
const DRAFT_KEY = 'dramaforge_ai_video_draft'
const videoTypes = ['AI 新技术解读', 'AI 工具教程', 'AI 概念介绍']
const reviseScopeOptions = [
  { label: '整稿+分页', value: 'all' },
  { label: '仅口播稿', value: 'script' },
  { label: '仅分页', value: 'shots' },
]

const step = ref(0)
const form = ref({
  video_type: 'AI 新技术解读',
  keyword: '',
  audience: 'AI 工具使用者 / 内容创作者',
  tone: '自然口播：清楚、具体、短句、有停顿，不要套话',
  duration_seconds: 90,
  burn_subtitles: true,
  include_bgm: true,
  text_config_id: undefined as number | undefined,
  publish_profile: 'publish' as 'publish' | 'preview',
  research_mode: 'automatic' as 'automatic' | 'provided_sources',
  source_urls: [] as string[],
})
const sourceUrlsText = ref('')

const draft = ref<Draft>({
  topic: {},
  script: '',
  shots: [],
  warnings: [],
})

const textModels = ref<TextModel[]>([])
const reviseConfigId = ref<number | undefined>(undefined)
const reviseScope = ref<'all' | 'script' | 'shots'>('all')
const feedback = ref('')

const starting = ref(false)
const drafting = ref(false)
const revising = ref(false)
const generatingIdea = ref(false)
const task = ref<AiVideoTask | null>(null)
const recentTasks = ref<AiVideoTask[]>([])
let pollTimer: ReturnType<typeof setInterval> | null = null

const result = computed(() => task.value?.result || {})
const publish = computed(() => result.value.publish || {})
const quality = computed(() => result.value.quality || {})
const slideModeLabel = computed(() => {
  if (quality.value.slide_mode === 'ppt_animated') return 'PPT 动画'
  if (quality.value.slide_mode === 'ppt_slideshow') return 'PPT 放映'
  if (quality.value.slide_mode === 'html_ppt') return 'HTML/PPT'
  return '默认'
})
const warnings = computed(() => result.value.warnings || [])
const canProduce = computed(() => {
  return Boolean(draft.value.script?.trim() && draft.value.shots?.length >= 6)
})

function modelLabel(item: TextModel) {
  const model = item.model ? ` · ${item.model}` : ''
  const mark = item.is_default ? '（默认）' : ''
  return `${item.name}${model}${mark}`
}

function updateBullets(shot: DraftShot, value: string) {
  shot.bullets = value
    .split(/[/｜|]/)
    .map((part) => part.trim())
    .filter(Boolean)
    .slice(0, 3)
}

function persistDraft() {
  localStorage.setItem(DRAFT_KEY, JSON.stringify({ form: form.value, draft: draft.value, step: step.value }))
}

function restoreDraft() {
  try {
    const raw = localStorage.getItem(DRAFT_KEY)
    if (!raw) return
    const data = JSON.parse(raw)
    if (data.form) form.value = { ...form.value, ...data.form }
    sourceUrlsText.value = form.value.source_urls.join('\n')
    if (data.draft) draft.value = data.draft
    if (typeof data.step === 'number') step.value = data.step
  } catch {}
}

async function loadTextModels() {
  try {
    const res: any = await api.get('/ai-video/text-models')
    textModels.value = res.models || []
    const defaultModel = textModels.value.find((item) => item.is_default)
    if (form.value.text_config_id == null && defaultModel) {
      form.value.text_config_id = defaultModel.id
    }
    if (reviseConfigId.value == null) {
      reviseConfigId.value = form.value.text_config_id ?? defaultModel?.id
    }
  } catch {}
}
const factPanel = computed(() => {
  const fp = result.value.fact_package || {}
  const sources = Array.isArray(fp.sources) ? fp.sources : []
  const claims = Array.isArray(fp.claims) ? fp.claims : []
  const packageIds = result.value.shot_package_ids || []
  const visible = Boolean(
    result.value.fact_package_artifact_id ||
      sources.length ||
      claims.length ||
      result.value.fact_package_publishable === false ||
      result.value.visual_review_required
  )
  return {
    visible,
    topic: fp.topic || '',
    sourceCount: sources.length,
    claimCount: claims.length,
    shotPackages: Array.isArray(packageIds) ? packageIds.length : 0,
    publishable: result.value.fact_package_publishable !== false && !result.value.visual_review_required,
  }
})

async function generateIdea() {
  generatingIdea.value = true
  try {
    const res: any = await api.post('/ai-video/idea', {
      video_type: form.value.video_type,
      keyword: form.value.keyword,
      audience: form.value.audience,
      tone: form.value.tone,
    })
    const idea = res.idea || {}
    if (idea.title) form.value.keyword = idea.title
    if (idea.warning) ElMessage.warning(idea.warning)
    else ElMessage.success('选题已生成')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '生成选题失败')
  } finally {
    generatingIdea.value = false
  }
}

async function generateDraft() {
  drafting.value = true
  try {
    const res: any = await api.post('/ai-video/draft', {
      video_type: form.value.video_type,
      keyword: form.value.keyword,
      audience: form.value.audience,
      tone: form.value.tone,
      duration_seconds: form.value.duration_seconds,
      text_config_id: form.value.text_config_id,
    })
    draft.value = {
      topic: res.draft?.topic || {},
      script: res.draft?.script || '',
      shots: res.draft?.shots || [],
      warnings: res.draft?.warnings || [],
      logs: res.draft?.logs || [],
      text_config_id: res.draft?.text_config_id,
    }
    if (draft.value.topic?.title) form.value.keyword = draft.value.topic.title
    step.value = 1
    persistDraft()
    if (draft.value.warnings?.length) ElMessage.warning(draft.value.warnings[0])
    else ElMessage.success('文稿已生成，请审阅后再合成')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '生成文稿失败')
  } finally {
    drafting.value = false
  }
}

async function reviseDraft() {
  if (!feedback.value.trim()) {
    ElMessage.warning('请先填写修改意见')
    return
  }
  revising.value = true
  try {
    const res: any = await api.post('/ai-video/draft/revise', {
      video_type: form.value.video_type,
      keyword: form.value.keyword,
      audience: form.value.audience,
      tone: form.value.tone,
      duration_seconds: form.value.duration_seconds,
      topic: draft.value.topic,
      script: draft.value.script,
      shots: draft.value.shots,
      feedback: feedback.value.trim(),
      text_config_id: reviseConfigId.value ?? form.value.text_config_id,
      revise_scope: reviseScope.value,
    })
    draft.value = {
      topic: res.draft?.topic || draft.value.topic,
      script: res.draft?.script || draft.value.script,
      shots: res.draft?.shots || draft.value.shots,
      warnings: res.draft?.warnings || [],
      logs: res.draft?.logs || [],
      text_config_id: res.draft?.text_config_id,
    }
    persistDraft()
    if (draft.value.warnings?.length) ElMessage.warning(draft.value.warnings[0])
    else ElMessage.success('文稿已按意见改写')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '改写失败')
  } finally {
    revising.value = false
  }
}

async function startGeneration() {
  if (!canProduce.value) {
    ElMessage.warning('请先生成并确认完整文稿（至少 6 页）')
    step.value = 1
    return
  }
  starting.value = true
  try {
    form.value.source_urls = sourceUrlsText.value
      .split(/\n+/)
      .map((line) => line.trim())
      .filter(Boolean)
      .slice(0, 20)
    persistDraft()
    const res: any = await api.post('/ai-video/start', {
      ...form.value,
      topic: draft.value.topic,
      script: draft.value.script,
      shots: draft.value.shots,
    })
    localStorage.setItem(STORAGE_KEY, res.task_id)
    task.value = {
      id: res.task_id,
      name: '按确认文稿合成中',
      status: 'running',
      progress: 0,
      result: {
        logs: ['任务已启动'],
        warnings: [],
        topic: draft.value.topic,
        script: draft.value.script,
        shots: draft.value.shots,
      },
    }
    step.value = 2
    await loadRecentTasks()
    startPolling(res.task_id)
    ElMessage.success('已开始按确认文稿合成视频')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '启动失败')
  } finally {
    starting.value = false
  }
}

async function loadRecentTasks() {
  try {
    const res: any = await api.get('/ai-video/tasks/recent?limit=10')
    recentTasks.value = res.tasks || []
  } catch {}
}

async function pollTask(taskId: string) {
  try {
    const latest: AiVideoTask = await api.get(`/ai-video/task/${taskId}`)
    task.value = latest
    const index = recentTasks.value.findIndex(item => item.id === latest.id)
    if (index >= 0) recentTasks.value[index] = latest
    if (latest.result?.script) {
      draft.value = {
        topic: latest.result.topic || draft.value.topic,
        script: latest.result.script,
        shots: latest.result.shots || draft.value.shots,
        warnings: latest.result.warnings || [],
      }
    }
    if (latest.status === 'done' || latest.status === 'failed') {
      stopPolling()
      localStorage.removeItem(STORAGE_KEY)
      await loadRecentTasks()
      if (latest.status === 'done') ElMessage.success('AI 知识视频已生成')
    }
  } catch {
    stopPolling()
    localStorage.removeItem(STORAGE_KEY)
  }
}

function startPolling(taskId: string) {
  stopPolling()
  pollTask(taskId)
  pollTimer = setInterval(() => pollTask(taskId), 2500)
}

function stopPolling() {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = null
}

function openTask(taskId: string) {
  const cached = recentTasks.value.find(item => item.id === String(taskId))
  if (cached) {
    task.value = cached
    if (cached.result?.script) {
      draft.value = {
        topic: cached.result.topic || {},
        script: cached.result.script,
        shots: cached.result.shots || [],
        warnings: cached.result.warnings || [],
      }
    }
  }
  step.value = 2
  if (cached?.status === 'running') startPolling(cached.id)
  else pollTask(String(taskId))
}

async function copyPublishText() {
  const text = [
    publish.value.title,
    publish.value.description,
    (publish.value.tags || []).map((tag: string) => `#${tag}`).join(' '),
  ].filter(Boolean).join('\n\n')
  await navigator.clipboard.writeText(text)
  ElMessage.success('发布文案已复制')
}

function taskStatusLabel(status: string) {
  return ({ running: '运行中', done: '完成', failed: '失败' } as Record<string, string>)[status] || status
}

function taskStatusType(status: string) {
  return ({ running: 'warning', done: 'success', failed: 'danger' } as Record<string, string>)[status] || 'info'
}

onMounted(async () => {
  restoreDraft()
  await Promise.all([loadTextModels(), loadRecentTasks()])
  const active = localStorage.getItem(STORAGE_KEY)
  if (active) {
    step.value = 2
    startPolling(active)
  }
})

onBeforeUnmount(stopPolling)
</script>

<style scoped>
.ai-video-page {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.page-head,
.panel-head,
.head-actions,
.progress-row,
.asset-actions,
.tag-row,
.step-actions,
.shot-head {
  display: flex;
  align-items: center;
}

.page-head {
  justify-content: space-between;
  gap: 16px;
}

.page-head h2 {
  margin: 0;
  color: #111827;
  font-size: 26px;
}

.page-head p,
.panel-head span,
.publish-box p,
.quality-grid span,
.topic-box p {
  margin: 6px 0 0;
  color: #667085;
  font-size: 13px;
}

.head-actions,
.step-actions,
.asset-actions,
.tag-row {
  gap: 10px;
  flex-wrap: wrap;
}

.flow-steps {
  padding: 8px 12px 4px;
  background: #fff;
  border: 1px solid #eef2f6;
  border-radius: 8px;
}

.workspace-grid,
.draft-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 20px;
  align-items: start;
}

.panel {
  border-radius: 8px;
}

.panel-head {
  justify-content: space-between;
  gap: 12px;
}

.panel-head strong {
  display: block;
  color: #101828;
  font-size: 15px;
}

.recipe-form,
.task-panel,
.shot-list,
.revise-box,
.result-layout {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.duration-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 128px;
  gap: 16px;
  width: 100%;
  align-items: center;
}

.toggle-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.topic-box,
.shot-card,
.revise-box {
  padding: 12px;
  border: 1px solid #e6ebf2;
  border-radius: 8px;
  background: #fbfcfe;
}

.topic-title,
.publish-title {
  color: #101828;
  font-size: 18px;
  font-weight: 700;
}

.shot-head {
  justify-content: space-between;
  margin-bottom: 8px;
}

.mt-8 { margin-top: 8px; }
.mt-12 { margin-top: 12px; }

.step-actions {
  justify-content: flex-end;
  margin-top: 8px;
}

.progress-row {
  justify-content: space-between;
  gap: 12px;
  color: #344054;
  font-size: 14px;
}

.notice {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border-radius: 8px;
  font-size: 13px;
}

.notice.warning {
  color: #8a4b00;
  background: #fff7e6;
}

.notice.danger {
  color: #b42318;
  background: #fff1f0;
}

.fact-quality-panel {
  margin-top: 12px;
  padding: 12px;
  border: 1px solid #dbe3f0;
  border-radius: 10px;
  background: #f8fafc;
  display: grid;
  gap: 4px;
  font-size: 13px;
}

.fact-quality-panel .fact-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 4px;
}

.result-layout {
  display: grid;
  gap: 16px;
}

.result-layout video {
  width: 100%;
  aspect-ratio: 16 / 9;
  max-height: 520px;
  border-radius: 8px;
  background: #111827;
}

.publish-box {
  display: grid;
  gap: 8px;
  padding: 12px 0;
  border-bottom: 1px solid #edf0f5;
}

.quality-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(110px, 1fr));
  gap: 10px;
}

.quality-grid div {
  min-height: 74px;
  padding: 12px;
  border: 1px solid #e6ebf2;
  border-radius: 8px;
  background: #fbfcfe;
}

.quality-grid strong {
  display: block;
  margin-top: 8px;
  color: #101828;
  font-size: 18px;
}

.recent-panel {
  min-width: 0;
}

@media (max-width: 1100px) {
  .workspace-grid,
  .draft-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 720px) {
  .page-head {
    align-items: flex-start;
    flex-direction: column;
  }

  .head-actions,
  .head-actions .el-button,
  .step-actions .el-button {
    width: 100%;
  }

  .duration-row,
  .quality-grid,
  .toggle-grid {
    grid-template-columns: 1fr;
  }
}
</style>
