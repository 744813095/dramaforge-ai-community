<template>
  <div class="autopilot-page">
    <div class="page-head">
      <div>
        <h2>AI 导演台</h2>
        <p>一句创意，自动跑完短剧生产流水线。</p>
      </div>
      <el-button type="primary" @click="startAutoPilot" :loading="starting || isRunning" :disabled="!!preflight && !preflight.ready">
        <el-icon><MagicStick /></el-icon>
        开始自动制片
      </el-button>
    </div>

    <el-row :gutter="20">
      <el-col :xs="24" :lg="9">
        <el-card class="panel">
          <template #header>
            <div class="panel-title">
              <el-icon><Operation /></el-icon>
              <span>今日制片单</span>
            </div>
          </template>

          <div v-if="presets.length" class="preset-list">
            <button
              v-for="preset in presets"
              :key="preset.id"
              class="preset-button"
              :class="{ active: activePresetId === preset.id }"
              type="button"
              @click="applyPreset(preset)"
            >
              <span class="preset-top">
                <strong>{{ preset.name }}</strong>
                <el-tag size="small" :type="preset.badge === '推荐' ? 'success' : 'info'">{{ preset.badge }}</el-tag>
              </span>
              <span>{{ preset.description }}</span>
            </button>
          </div>

          <el-form label-position="top">
            <el-form-item label="生产方式">
              <el-radio-group v-model="mode">
                <el-radio-button value="new">新建短剧</el-radio-button>
                <el-radio-button value="existing">接着做项目</el-radio-button>
              </el-radio-group>
            </el-form-item>

            <template v-if="mode === 'new'">
              <el-form-item>
                <template #label>
                  <div class="label-with-action">
                    <span>剧名</span>
                    <el-button
                      size="small"
                      text
                      type="primary"
                      native-type="button"
                      @click="generateIdea"
                      :loading="generatingIdea"
                    >
                      <el-icon><MagicStick /></el-icon>
                      AI 生成今日创意
                    </el-button>
                  </div>
                </template>
                <el-input v-model="form.title" placeholder="例如：离婚后我成了集团继承人" />
              </el-form-item>
              <el-form-item label="一句创意">
                <el-input
                  v-model="form.premise"
                  type="textarea"
                  :rows="4"
                  maxlength="260"
                  show-word-limit
                  placeholder="写你想看的爽点、主角身份、反转或目标观众。留空也能生成。"
                />
              </el-form-item>
            </template>

            <el-form-item v-else label="项目">
              <el-select v-model="selectedProjectId" filterable placeholder="选择已有项目" style="width: 100%">
                <el-option
                  v-for="project in projects"
                  :key="project.id"
                  :label="`${project.title} · ${project.total_episodes}集`"
                  :value="project.id"
                />
              </el-select>
            </el-form-item>

            <div class="form-grid">
              <el-form-item label="题材">
                <el-select v-model="form.genre" style="width: 100%">
                  <el-option label="都市情感" value="都市情感" />
                  <el-option label="霸道总裁" value="霸道总裁" />
                  <el-option label="甜宠" value="甜宠" />
                  <el-option label="重生穿越" value="重生穿越" />
                  <el-option label="战神归来" value="战神归来" />
                  <el-option label="家庭伦理" value="家庭伦理" />
                  <el-option label="悬疑探案" value="悬疑探案" />
                  <el-option label="战神+萌宝" value="战神+萌宝" />
                  <el-option label="重生+复仇" value="重生+复仇" />
                </el-select>
              </el-form-item>
              <el-form-item label="受众">
                <el-select v-model="form.audience" style="width: 100%">
                  <el-option label="女频" value="女频" />
                  <el-option label="男频" value="男频" />
                  <el-option label="全年龄" value="全年龄" />
                </el-select>
              </el-form-item>
              <el-form-item label="基调">
                <el-select v-model="form.tone" style="width: 100%">
                  <el-option label="爽燃" value="爽燃" />
                  <el-option label="甜虐" value="甜虐" />
                  <el-option label="搞笑" value="搞笑" />
                  <el-option label="温情" value="温情" />
                  <el-option label="暗黑" value="暗黑" />
                </el-select>
              </el-form-item>
              <el-form-item label="结局">
                <el-select v-model="form.ending_type" style="width: 100%">
                  <el-option label="大团圆" value="大团圆" />
                  <el-option label="反转式" value="反转式" />
                  <el-option label="开放式" value="开放式" />
                </el-select>
              </el-form-item>
            </div>

            <div class="form-grid">
              <el-form-item label="全剧集数">
                <el-input-number v-model="form.total_episodes" :min="1" :max="120" style="width: 100%" />
              </el-form-item>
              <el-form-item label="本次起始集">
                <el-input-number v-model="form.start_episode" :min="1" :max="form.total_episodes" style="width: 100%" />
              </el-form-item>
              <el-form-item label="本次结束集">
                <el-input-number v-model="form.end_episode" :min="form.start_episode" :max="form.total_episodes" style="width: 100%" />
              </el-form-item>
            </div>

            <el-form-item label="生产深度">
              <el-radio-group v-model="form.depth" class="depth-group">
                <el-radio-button value="script">剧本</el-radio-button>
                <el-radio-button value="storyboard">分镜</el-radio-button>
                <el-radio-button value="video">视频</el-radio-button>
                <el-radio-button value="full">成片</el-radio-button>
                <template v-if="selectedProjectIsComic">
                  <el-radio-button value="comic_storyboard">漫剧分镜</el-radio-button>
                  <el-radio-button value="comic_full">漫剧成片</el-radio-button>
                </template>
              </el-radio-group>
            </el-form-item>
            <el-alert
              v-if="selectedProjectIsComic"
              type="info"
              :closable="false"
              show-icon
              class="comic-hint"
              title="当前为漫剧项目：选「漫剧分镜」或「漫剧成片」走出图+合成，无需视频模型。日更计划也会自动用漫剧成片深度。"
            />

            <div class="switches">
              <el-checkbox v-model="form.skip_existing">跳过已有内容</el-checkbox>
              <el-checkbox v-model="form.auto_review">自动质检</el-checkbox>
              <el-checkbox v-model="form.auto_polish">爆款润色</el-checkbox>
              <el-checkbox v-model="form.include_character_images">角色画像</el-checkbox>
              <el-checkbox v-model="form.overwrite_storyboards">覆盖旧分镜</el-checkbox>
              <el-checkbox v-model="form.generate_publish_pack">自动发布包</el-checkbox>
              <el-checkbox v-model="form.include_cover_image">发布封面</el-checkbox>
              <el-checkbox v-model="form.auto_repair">失败自修复</el-checkbox>
            </div>
          </el-form>

          <div v-if="preflight" class="preflight-box" :class="{ ready: preflight.ready, blocked: !preflight.ready }">
            <div class="preflight-head">
              <strong>制片体检</strong>
              <el-tag :type="preflight.ready ? 'success' : 'danger'" size="small">
                {{ checkingPreflight ? '检测中' : preflight.ready ? '可开跑' : '需配置' }}
              </el-tag>
            </div>
            <div class="preflight-stats">
              <span>{{ preflight.episode_count }} 集</span>
              <span>{{ preflight.estimated_steps }} 步</span>
              <span>成本 {{ preflight.cost_level }}</span>
            </div>
            <div class="preflight-runtime">{{ preflight.estimated_runtime }}</div>

            <div v-if="preflight.blocking?.length" class="preflight-list danger">
              <div v-for="item in preflight.blocking" :key="item">{{ item }}</div>
            </div>
            <div v-if="preflight.warnings?.length" class="preflight-list warning">
              <div v-for="item in preflight.warnings" :key="item">{{ item }}</div>
            </div>
            <div v-if="preflight.tips?.length" class="preflight-list tip">
              <div v-for="item in preflight.tips" :key="item">{{ item }}</div>
            </div>
          </div>

          <div class="daily-plan-box">
            <div class="daily-plan-head">
              <div>
                <strong>日更计划</strong>
                <div>{{ dailyPlanSummary }}</div>
              </div>
              <el-switch v-model="dailyPlan.enabled" />
            </div>
            <div class="daily-plan-grid">
              <label class="daily-plan-field">
                <span>每天时间</span>
                <el-input v-model="dailyPlan.run_time" placeholder="09:00" />
              </label>
              <label class="daily-plan-field">
                <span>下次集数</span>
                <el-input-number v-model="dailyPlan.next_episode" :min="1" :max="form.total_episodes" style="width: 100%" />
              </label>
              <label class="daily-plan-field">
                <span>每次跑几集</span>
                <el-input-number v-model="dailyPlan.episodes_per_run" :min="1" :max="10" style="width: 100%" />
              </label>
            </div>
            <div class="daily-plan-actions">
              <el-button @click="saveDailyPlan" :loading="savingPlan">
                保存当前配方
              </el-button>
              <el-button @click="loadDailyReadiness" :loading="loadingReadiness">
                守护状态
              </el-button>
              <el-button type="success" @click="runDailyPlan" :loading="runningPlan || isRunning">
                <el-icon><VideoPlay /></el-icon>
                执行下一批
              </el-button>
            </div>
            <div
              v-if="dailyReadiness"
              class="daily-guard-box"
              :class="{ ready: dailyReadiness.ready, blocked: !dailyReadiness.ready }"
            >
              <div class="daily-guard-head">
                <strong>日更守护</strong>
                <el-tag :type="dailyReadiness.ready ? 'success' : 'warning'" size="small">
                  {{ dailyReadiness.ready ? '自动就绪' : '需处理' }}
                </el-tag>
              </div>
              <div class="daily-guard-stats">
                <span>{{ dailyReadiness.scheduler?.running ? '调度器运行中' : '调度器未运行' }}</span>
                <span>{{ dailyReadiness.ffmpeg ? 'FFmpeg 正常' : 'FFmpeg 缺失' }}</span>
              </div>
              <div v-if="dailyReadiness.blocking?.length" class="preflight-list danger">
                <div v-for="item in dailyReadiness.blocking" :key="item">{{ item }}</div>
              </div>
              <div v-if="dailyReadiness.warnings?.length" class="preflight-list warning">
                <div v-for="item in dailyReadiness.warnings" :key="item">{{ item }}</div>
              </div>
              <div v-if="dailyReadiness.tips?.length" class="preflight-list tip">
                <div v-for="item in dailyReadiness.tips" :key="item">{{ item }}</div>
              </div>
            </div>
          </div>
        </el-card>
      </el-col>

      <el-col :xs="24" :lg="15">
        <el-card class="panel status-panel">
          <template #header>
            <div class="panel-title">
              <el-icon><Monitor /></el-icon>
              <span>生产状态</span>
            </div>
          </template>

          <template v-if="task">
            <div class="task-top">
              <div>
                <div class="task-name">{{ task.current || '准备中...' }}</div>
                <div class="task-meta">
                  任务 {{ task.id }} · {{ depthLabel(task.result?.depth || form.depth) }}
                </div>
              </div>
              <el-tag :type="taskStatusType(task.status)">{{ taskStatusLabel(task.status) }}</el-tag>
            </div>
            <el-progress
              :percentage="task.progress || 0"
              :status="task.status === 'failed' ? 'exception' : task.status === 'done' ? 'success' : undefined"
              :stroke-width="14"
            />
            <div v-if="task.error" class="error-box">{{ task.error }}</div>

            <div v-if="task.result?.project_id" class="result-actions">
              <el-button type="primary" plain @click="$router.push(`/project/${task.result.project_id}`)">
                <el-icon><Film /></el-icon>
                项目详情
              </el-button>
              <el-button plain @click="$router.push(`/workshop/${task.result.project_id}`)">
                <el-icon><EditPen /></el-icon>
                剧本工作台
              </el-button>
              <el-link v-if="task.result?.export?.zip_url" :href="task.result.export.zip_url" target="_blank" type="success">
                全集 ZIP
              </el-link>
              <el-button v-if="task.status === 'failed'" type="warning" @click="resumeTask(task.id)" :loading="resumingTaskId === task.id">
                <el-icon><RefreshRight /></el-icon>
                断点续跑
              </el-button>
            </div>

            <div v-if="deliveryVisible" class="delivery-grid">
              <div v-if="dailyReport" class="delivery-card">
                <div class="delivery-head">
                  <strong>每日任务报告</strong>
                  <el-tag :type="dailyReport.release_ready ? 'success' : 'warning'" size="small">
                    {{ dailyReport.grade || 'D' }} · {{ dailyReport.average_score || 0 }}分
                  </el-tag>
                </div>
                <p>{{ dailyReport.summary }}</p>
                <div class="delivery-line">下一步：{{ dailyReport.next_step }}</div>
              </div>

              <div v-if="publishPack" class="delivery-card">
                <div class="delivery-head">
                  <strong>爆款发布包</strong>
                  <el-tag size="small" :type="publishPack.source === 'ai' ? 'success' : 'info'">
                    {{ publishPack.source === 'ai' ? 'AI' : '兜底' }}
                  </el-tag>
                </div>
                <p class="publish-title">{{ publishPack.recommended_title }}</p>
                <p>{{ publishPack.short_description || publishPack.description }}</p>
                <div class="tag-row">
                  <el-tag v-for="tag in publishPack.hashtags || []" :key="tag" size="small" effect="plain">
                    {{ tag }}
                  </el-tag>
                </div>
                <el-link v-if="publishPack.cover_image_url" :href="publishPack.cover_image_url" target="_blank" type="success">
                  查看封面图
                </el-link>
              </div>

              <div v-if="releaseReport" class="delivery-card">
                <div class="delivery-head">
                  <strong>自动发布检查</strong>
                  <el-tag :type="releaseReport.ready ? 'success' : 'warning'" size="small">
                    {{ releaseReport.ready_count }}/{{ releaseReport.total_count }} 集可发布
                  </el-tag>
                </div>
                <div class="score-row">
                  <span>平均成片分</span>
                  <strong>{{ releaseReport.average_score || 0 }}</strong>
                </div>
                <div class="delivery-line">
                  连续性分：{{ releaseReport.continuity_average || 0 }}
                  <span v-if="releaseReport.continuity_needs_repair?.length">
                    · {{ releaseReport.continuity_needs_repair.length }} 集需重制连续性
                  </span>
                  <span v-else> · 镜头衔接通过</span>
                </div>
                <div class="delivery-line" v-for="item in qualityEpisodes.slice(0, 3)" :key="item.episode_id">
                  EP{{ item.episode_number }}：{{ item.score }}分 · 连续性 {{ item.continuity_score ?? 0 }}分 · {{ item.ready ? '可发布' : (item.deductions || []).join('、') || '待处理' }}
                </div>
                <el-button
                  v-if="releaseReport.continuity_needs_repair?.length"
                  class="repair-button"
                  size="small"
                  type="warning"
                  plain
                  @click="repairContinuity"
                  :loading="repairingContinuity"
                >
                  重制连续性
                </el-button>
              </div>

              <div v-if="autoRepair" class="delivery-card">
                <div class="delivery-head">
                  <strong>失败自动修复</strong>
                  <el-tag :type="autoRepair.failed?.length ? 'warning' : 'success'" size="small">
                    {{ autoRepair.failed?.length ? '需处理' : '已检查' }}
                  </el-tag>
                </div>
                <p v-if="autoRepair.fixed?.length">已修复：{{ autoRepair.fixed.join('、') }}</p>
                <p v-else-if="autoRepair.skipped?.length">{{ autoRepair.skipped.join('、') }}</p>
                <p v-else-if="autoRepair.next_actions?.length">{{ autoRepair.next_actions[0] }}</p>
                <p v-if="autoRepair.failed?.length">未修复：{{ autoRepair.failed.join('、') }}</p>
              </div>
            </div>
          </template>

          <el-empty v-else description="还没有自动制片任务" :image-size="80" />
        </el-card>

        <el-card class="panel recent-panel" style="margin-top: 20px">
          <template #header>
            <div class="panel-title">
              <el-icon><Clock /></el-icon>
              <span>最近自动制片</span>
            </div>
          </template>
          <el-table :data="recentTasks" size="small" height="220" empty-text="暂无历史任务">
            <el-table-column prop="id" label="任务" width="76" />
            <el-table-column label="项目" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">
                {{ row.result?.project_title || row.result?.request?.title || row.current }}
              </template>
            </el-table-column>
            <el-table-column label="状态" width="84">
              <template #default="{ row }">
                <el-tag :type="taskStatusType(row.status)" size="small">{{ taskStatusLabel(row.status) }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="进度" width="120">
              <template #default="{ row }">
                <el-progress :percentage="row.progress || 0" :stroke-width="8" :show-text="false" />
              </template>
            </el-table-column>
            <el-table-column label="操作" width="150">
              <template #default="{ row }">
                <el-button size="small" text type="primary" @click="openTask(row.id)">查看</el-button>
                <el-button
                  v-if="row.status === 'failed'"
                  size="small"
                  text
                  type="warning"
                  @click="resumeTask(row.id)"
                  :loading="resumingTaskId === row.id"
                >
                  续跑
                </el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-card>

        <el-row :gutter="20" style="margin-top: 20px">
          <el-col :xs="24" :lg="12">
            <el-card class="panel compact-panel">
              <template #header>
                <div class="panel-title">
                  <el-icon><Tickets /></el-icon>
                  <span>分集产物</span>
                </div>
              </template>
              <el-table :data="episodes" size="small" empty-text="暂无分集产物">
                <el-table-column prop="episode_number" label="集" width="56">
                  <template #default="{ row }">EP{{ row.episode_number }}</template>
                </el-table-column>
                <el-table-column prop="title" label="标题" min-width="130" show-overflow-tooltip />
                <el-table-column label="状态" width="90">
                  <template #default="{ row }">
                    <el-tag v-if="row.composed_video_url" type="success" size="small">成片</el-tag>
                    <el-tag v-else-if="row.storyboard_count" type="warning" size="small">分镜 {{ row.storyboard_count }}</el-tag>
                    <el-tag v-else-if="row.script_ready" size="small">剧本</el-tag>
                    <el-tag v-else type="info" size="small">等待</el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="成片预览" min-width="280">
                  <template #default="{ row }">
                    <video
                      v-if="row.composed_video_url"
                      :src="row.composed_video_url"
                      controls
                      preload="none"
                      playsinline
                      class="episode-video"
                    />
                    <span v-else>—</span>
                  </template>
                </el-table-column>
              </el-table>
            </el-card>
          </el-col>

          <el-col :xs="24" :lg="12">
            <el-card class="panel compact-panel">
              <template #header>
                <div class="panel-title">
                  <el-icon><List /></el-icon>
                  <span>流水线日志</span>
                </div>
              </template>
              <div class="log-list" v-if="logs.length">
                <div v-for="(item, index) in logs" :key="`${item.time}-${index}`" class="log-row" :class="item.level">
                  <span class="log-time">{{ item.time }}</span>
                  <span>{{ item.message }}</span>
                </div>
              </div>
              <el-empty v-else description="等待启动" :image-size="64" />
            </el-card>
          </el-col>
        </el-row>

        <!-- 历史成片（跨任务聚合） -->
        <el-card class="panel" style="margin-top: 20px">
          <template #header>
            <div class="panel-title">
              <el-icon><Film /></el-icon>
              <span>历史成片（全部任务，按时间倒序）</span>
            </div>
          </template>
          <el-empty v-if="!historyEpisodes.length" description="暂无历史成片" :image-size="80" />
          <el-row v-else :gutter="16">
            <el-col v-for="ep in historyEpisodes" :key="ep.key" :xs="24" :sm="12" :md="8" :lg="6">
              <div class="history-card">
                <div class="history-card-header">
                  <el-tag size="small" type="info">{{ ep.project_title }}</el-tag>
                  <el-tag size="small" :type="ep.score ? 'success' : 'info'">EP{{ ep.episode_number }}</el-tag>
                </div>
                <video
                  v-if="ep.composed_video_url"
                  :src="ep.composed_video_url"
                  controls
                  preload="none"
                  playsinline
                  class="history-video"
                />
                <div class="history-card-title">{{ ep.title || '第 ' + ep.episode_number + ' 集' }}</div>
                <div class="history-card-meta">
                  <span v-if="ep.score">评分 {{ ep.score }}</span>
                  <span class="history-card-time">{{ ep.completed_at_label }}</span>
                </div>
              </div>
            </el-col>
          </el-row>
        </el-card>

        <el-card class="panel recipe-panel" style="margin-top: 20px">
          <template #header>
            <div class="panel-title">
              <el-icon><Guide /></el-icon>
              <span>小白日更配方</span>
            </div>
          </template>
          <div class="recipe-grid">
            <div class="recipe-item">
              <strong>早上</strong>
              <span>点“AI 生成今日创意”，先跑“分镜”深度。</span>
            </div>
            <div class="recipe-item">
              <strong>下午</strong>
              <span>确认角色和分镜，打开“视频”或“成片”。</span>
            </div>
            <div class="recipe-item">
              <strong>晚上</strong>
              <span>在工作台做发布检查，导出 MP4 和字幕。</span>
            </div>
          </div>
        </el-card>
      </el-col>
    </el-row>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import api from '../api'
import { ElMessage } from 'element-plus'

interface AutoPilotTask {
  id: string
  status: string
  progress: number
  total: number
  done: number
  current: string
  error: string | null
  result?: any
}

const STORAGE_KEY = 'df_autopilot_latest_task'
const route = useRoute()
const mode = ref<'new' | 'existing'>('new')
const selectedProjectId = ref<number | null>(null)
const projects = ref<any[]>([])
const presets = ref<any[]>([])
const activePresetId = ref('')
const preflight = ref<any>(null)
const checkingPreflight = ref(false)
const starting = ref(false)
const generatingIdea = ref(false)
const recentTasks = ref<AutoPilotTask[]>([])
const resumingTaskId = ref('')
const task = ref<AutoPilotTask | null>(null)
const savingPlan = ref(false)
const runningPlan = ref(false)
const loadingReadiness = ref(false)
const repairingContinuity = ref(false)
const dailyReadiness = ref<any>(null)
let pollTimer: ReturnType<typeof setInterval> | null = null
let preflightTimer: ReturnType<typeof setTimeout> | null = null

const form = ref({
  title: '',
  premise: '',
  genre: '都市情感',
  audience: '女频',
  tone: '爽燃',
  ending_type: '大团圆',
  total_episodes: 24,
  start_episode: 1,
  end_episode: 3,
  depth: 'storyboard',
  skip_existing: true,
  auto_review: true,
  auto_polish: false,
  include_character_images: false,
  overwrite_storyboards: false,
  burn_subtitles: true,
  include_tts: true,
  include_bgm: true,
  include_ai_watermark: true,
  generate_publish_pack: true,
  include_cover_image: false,
  auto_repair: true,
})

const isRunning = computed(() => task.value?.status === 'running')
const logs = computed(() => task.value?.result?.logs || [])
const episodes = computed(() => task.value?.result?.episodes || [])
const dailyReport = computed(() => task.value?.result?.daily_report || null)
const publishPack = computed(() => task.value?.result?.publish_pack || null)
const releaseReport = computed(() => task.value?.result?.release_report || null)
const autoRepair = computed(() => task.value?.result?.auto_repair || null)
const qualityEpisodes = computed(() => task.value?.result?.quality_report?.episodes || releaseReport.value?.scores || [])

// 历史成片：从所有 recentTasks 的 done 任务里聚合 episodes
const historyEpisodes = computed(() => {
  const out: any[] = []
  for (const t of recentTasks.value) {
    if (t.status !== 'done' || !t.result?.episodes) continue
    const projectTitle = t.result.project_title || t.result?.request?.title || '未命名项目'
    const completedAt = t.completed_at || t.created_at || ''
    const completedAtLabel = completedAt ? completedAt.substring(0, 16).replace('T', ' ') : ''
    for (const ep of t.result.episodes) {
      if (!ep.composed_video_url) continue
      // 找对应评分
      let score: number | null = null
      const scoreItem = t.result?.quality_report?.episodes?.find((x: any) => x.episode_id === ep.episode_id)
        || t.result?.release_report?.scores?.find((x: any) => x.episode_id === ep.episode_id)
      if (scoreItem?.score) score = scoreItem.score
      out.push({
        key: `${t.id}-${ep.episode_id}`,
        project_title: projectTitle,
        project_id: t.project_id,
        task_id: t.id,
        episode_id: ep.episode_id,
        episode_number: ep.episode_number,
        title: ep.title,
        composed_video_url: ep.composed_video_url,
        srt_url: ep.srt_url,
        score,
        completed_at: completedAt,
        completed_at_label: completedAtLabel,
      })
    }
  }
  // 按完成时间倒序
  return out.sort((a, b) => (b.completed_at || '').localeCompare(a.completed_at || ''))
})
const deliveryVisible = computed(() => Boolean(
  dailyReport.value || publishPack.value || releaseReport.value || autoRepair.value,
))
const dailyPlan = ref<any>({
  name: '默认日更计划',
  enabled: false,
  run_time: '09:00',
  project_id: null,
  next_episode: 1,
  episodes_per_run: 1,
  last_run_task_id: null,
  last_run_at: null,
})
const dailyPlanSummary = computed(() => {
  const status = dailyPlan.value.enabled ? `每天 ${dailyPlan.value.run_time} 自动检查` : '未启用自动检查'
  return `${status}，下次从第 ${dailyPlan.value.next_episode} 集开始，留空自动起题`
})

watch(() => form.value.start_episode, (value) => {
  if (form.value.end_episode < value) form.value.end_episode = value
})

watch(() => form.value.total_episodes, (value) => {
  if (form.value.end_episode > value) form.value.end_episode = value
})

const selectedProjectIsComic = computed(() => {
  const project = projects.value.find((item) => item.id === selectedProjectId.value)
  return project?.production_mode === 'comic'
})

watch(selectedProjectId, (id) => {
  const project = projects.value.find(item => item.id === id)
  if (!project) return
  form.value.total_episodes = project.total_episodes || form.value.total_episodes
  form.value.end_episode = Math.min(form.value.end_episode, form.value.total_episodes)
  if (project.production_mode === 'comic' && !['comic_storyboard', 'comic_full'].includes(form.value.depth)) {
    form.value.depth = 'comic_full'
  }
  schedulePreflight()
})

watch(mode, schedulePreflight)
watch(form, schedulePreflight, { deep: true })

function taskStatusLabel(status: string) {
  return ({ running: '运行中', done: '完成', failed: '失败' } as Record<string, string>)[status] || status
}

function taskStatusType(status: string) {
  return ({ running: 'warning', done: 'success', failed: 'danger' } as Record<string, string>)[status] || 'info'
}

function depthLabel(depth: string) {
  return ({
    script: '剧本',
    storyboard: '剧本+分镜',
    video: '剧本+分镜+视频',
    full: '完整成片',
    comic_storyboard: '漫剧·分镜出图',
    comic_full: '漫剧·成片',
  } as Record<string, string>)[depth] || depth
}

async function loadProjects() {
  try {
    projects.value = await api.get('/projects')
    if (!selectedProjectId.value && projects.value.length) selectedProjectId.value = projects.value[0].id
  } catch {}
}

async function loadPresets() {
  try {
    const res: any = await api.get('/autopilot/presets')
    presets.value = res.presets || []
    if (presets.value.length && !activePresetId.value) {
      activePresetId.value = presets.value[0].id
    }
  } catch {}
}

async function loadDailyPlan() {
  try {
    const res: any = await api.get('/autopilot/daily-plan')
    dailyPlan.value = {
      ...dailyPlan.value,
      ...(res.plan || {}),
    }
  } catch {}
}

async function loadDailyReadiness() {
  loadingReadiness.value = true
  try {
    dailyReadiness.value = await api.get('/autopilot/daily-readiness')
  } catch {
    dailyReadiness.value = null
  } finally {
    loadingReadiness.value = false
  }
}

async function loadRecentTasks() {
  try {
    const res: any = await api.get('/autopilot/tasks/recent?limit=8')
    recentTasks.value = res.tasks || []
  } catch {}
}

async function generateIdea() {
  generatingIdea.value = true
  try {
    const seed = [form.value.title, form.value.premise].filter(Boolean).join('，')
    const res: any = await api.post('/autopilot/idea', {
      genre: form.value.genre,
      audience: form.value.audience,
      tone: form.value.tone,
      ending_type: form.value.ending_type,
      seed_keyword: seed,
      use_ai: true,
    })
    const idea = res.idea || {}
    if (idea.title) form.value.title = idea.title
    if (idea.premise) form.value.premise = idea.premise
    if (idea.source === 'local' || (idea.warning && idea.source !== 'ai' && idea.source !== 'ai_repaired')) {
      ElMessage.warning(idea.warning || 'AI 不可用，已使用本地兜底创意')
    } else if (idea.source === 'ai_repaired') {
      ElMessage.success('今日创意已生成，已自动整理格式')
    } else {
      ElMessage.success('今日创意已生成')
    }
    schedulePreflight()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '生成创意失败')
  } finally {
    generatingIdea.value = false
  }
}

function applyPreset(preset: any) {
  activePresetId.value = preset.id
  form.value = {
    ...form.value,
    ...(preset.form || {}),
  }
  ElMessage.success(`已套用「${preset.name}」`)
  schedulePreflight()
}

function buildPayload() {
  const payload: any = { ...form.value }
  if (mode.value === 'existing') {
    payload.project_id = selectedProjectId.value
  }
  return payload
}

function buildDailyPlanPayload() {
  return {
    name: dailyPlan.value.name || '默认日更计划',
    enabled: dailyPlan.value.enabled,
    run_time: dailyPlan.value.run_time || '09:00',
    project_id: mode.value === 'existing' ? selectedProjectId.value : dailyPlan.value.project_id,
    title_seed: form.value.title,
    premise_seed: form.value.premise,
    genre: form.value.genre,
    audience: form.value.audience,
    tone: form.value.tone,
    ending_type: form.value.ending_type,
    total_episodes: form.value.total_episodes,
    next_episode: dailyPlan.value.next_episode || form.value.start_episode,
    episodes_per_run: dailyPlan.value.episodes_per_run || 1,
    depth: form.value.depth,
    auto_review: form.value.auto_review,
    auto_polish: form.value.auto_polish,
    include_character_images: form.value.include_character_images,
    include_tts: form.value.include_tts,
    include_bgm: form.value.include_bgm,
    include_ai_watermark: form.value.include_ai_watermark,
    generate_publish_pack: form.value.generate_publish_pack,
    include_cover_image: form.value.include_cover_image,
    auto_repair: form.value.auto_repair,
  }
}

async function saveDailyPlan() {
  savingPlan.value = true
  try {
    const res: any = await api.put('/autopilot/daily-plan', buildDailyPlanPayload())
    dailyPlan.value = {
      ...dailyPlan.value,
      ...(res.plan || {}),
    }
    loadDailyReadiness()
    ElMessage.success('日更计划已保存')
    return true
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '保存日更计划失败')
    return false
  } finally {
    savingPlan.value = false
  }
}

async function runDailyPlan() {
  runningPlan.value = true
  try {
    const saved = await saveDailyPlan()
    if (!saved) return
    const res: any = await api.post('/autopilot/daily-plan/run')
    localStorage.setItem(STORAGE_KEY, res.task_id)
    await loadRecentTasks()
    startPolling(res.task_id)
    ElMessage.success('日更计划已启动下一批')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '执行日更计划失败')
  } finally {
    runningPlan.value = false
  }
}

function schedulePreflight() {
  if (preflightTimer) clearTimeout(preflightTimer)
  preflightTimer = setTimeout(() => {
    checkPreflight()
  }, 450)
}

async function checkPreflight() {
  if (mode.value === 'existing' && !selectedProjectId.value) {
    preflight.value = null
    return
  }
  checkingPreflight.value = true
  try {
    preflight.value = await api.post('/autopilot/preflight', buildPayload())
  } catch {
    preflight.value = null
  } finally {
    checkingPreflight.value = false
  }
}

function stopPolling() {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = null
}

function rememberActiveTask(taskId: string, status?: string) {
  if (status === 'running') {
    localStorage.setItem(STORAGE_KEY, taskId)
  } else {
    localStorage.removeItem(STORAGE_KEY)
  }
}

async function pollTask(taskId: string) {
  try {
    const latest: AutoPilotTask = await api.get(`/autopilot/task/${taskId}`)
    task.value = latest
    const index = recentTasks.value.findIndex(item => item.id === latest.id)
    if (index >= 0) recentTasks.value[index] = latest
    if (latest.status === 'done' || latest.status === 'failed') {
      stopPolling()
      rememberActiveTask(taskId, latest.status)
      if (latest.status === 'done') {
        ElMessage.success('自动制片完成')
        loadProjects()
      }
      loadRecentTasks()
    } else {
      rememberActiveTask(taskId, latest.status)
    }
  } catch {
    stopPolling()
    localStorage.removeItem(STORAGE_KEY)
  }
}

function startPolling(taskId: string) {
  stopPolling()
  pollTask(taskId)
  pollTimer = setInterval(() => pollTask(taskId), 2000)
}

function openTask(taskId: string) {
  const cached = recentTasks.value.find(item => item.id === taskId)
  if (cached) task.value = cached
  if (cached?.status === 'running') {
    rememberActiveTask(taskId, cached.status)
    startPolling(taskId)
  } else {
    rememberActiveTask(taskId, cached?.status)
    stopPolling()
    pollTask(taskId)
  }
}

async function resumeTask(taskId: string) {
  resumingTaskId.value = taskId
  try {
    const res: any = await api.post(`/autopilot/task/${taskId}/resume`)
    localStorage.setItem(STORAGE_KEY, res.task_id)
    await loadRecentTasks()
    startPolling(res.task_id)
    ElMessage.success('已开始断点续跑')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '断点续跑失败')
  } finally {
    resumingTaskId.value = ''
  }
}

async function repairContinuity() {
  const projectId = releaseReport.value?.project_id || task.value?.result?.project_id || selectedProjectId.value
  const weakEpisodes = releaseReport.value?.continuity_needs_repair || []
  if (!projectId || !weakEpisodes.length) {
    ElMessage.warning('没有需要重制的连续性问题')
    return
  }
  const episodeNumbers = weakEpisodes.map((item: any) => item.episode_number).filter(Boolean)
  const depth = task.value?.result?.depth === 'full'
    ? 'full'
    : task.value?.result?.depth === 'video'
      ? 'video'
      : 'storyboard'
  repairingContinuity.value = true
  try {
    const res: any = await api.post(`/autopilot/project/${projectId}/continuity-repair`, {
      start_episode: Math.min(...episodeNumbers),
      end_episode: Math.max(...episodeNumbers),
      depth,
      include_tts: false,
      include_bgm: false,
      include_ai_watermark: false,
      burn_subtitles: false,
    })
    localStorage.setItem(STORAGE_KEY, res.task_id)
    await loadRecentTasks()
    startPolling(res.task_id)
    ElMessage.success('连续性重制已启动')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '连续性重制启动失败')
  } finally {
    repairingContinuity.value = false
  }
}

async function startAutoPilot() {
  if (mode.value === 'existing' && !selectedProjectId.value) {
    ElMessage.warning('请选择一个已有项目')
    return
  }

  starting.value = true
  try {
    const payload = buildPayload()
    const check: any = await api.post('/autopilot/preflight', payload)
    preflight.value = check
    if (!check.ready) {
      ElMessage.error(check.blocking?.[0] || '制片体检未通过')
      return
    }
    if (check.warnings?.length) {
      ElMessage.warning(check.warnings[0])
    }
    const res: any = await api.post('/autopilot/start', payload)
    localStorage.setItem(STORAGE_KEY, res.task_id)
    await loadRecentTasks()
    task.value = {
      id: res.task_id,
      status: 'running',
      progress: 0,
      total: 1,
      done: 0,
      current: '任务已启动',
      error: null,
      result: { logs: [] },
    }
    startPolling(res.task_id)
    ElMessage.success('自动制片已启动')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '启动失败')
  } finally {
    starting.value = false
  }
}

onMounted(async () => {
  await loadPresets()
  await loadProjects()
  await loadDailyPlan()
  await loadDailyReadiness()
  await loadRecentTasks()
  const projectQuery = Number(route.query.project)
  if (projectQuery) {
    mode.value = 'existing'
    selectedProjectId.value = projectQuery
  }
  await checkPreflight()
  const lastTaskId = localStorage.getItem(STORAGE_KEY)
  const cached = lastTaskId ? recentTasks.value.find(item => item.id === lastTaskId) : null
  const runningTask = recentTasks.value.find(item => item.status === 'running')
  if (cached?.status === 'running') {
    startPolling(cached.id)
  } else if (runningTask) {
    startPolling(runningTask.id)
  } else if (recentTasks.value[0]?.status === 'done') {
    task.value = recentTasks.value[0]
    localStorage.removeItem(STORAGE_KEY)
  } else {
    localStorage.removeItem(STORAGE_KEY)
  }
})

onUnmounted(() => {
  stopPolling()
  if (preflightTimer) clearTimeout(preflightTimer)
})
</script>

<style scoped>
.autopilot-page {
  color: #20242a;
}

.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 20px;
}

.page-head h2 {
  margin: 0;
  font-size: 24px;
}

.page-head p {
  margin: 6px 0 0;
  color: #6b7280;
  font-size: 14px;
}

.panel {
  border-radius: 8px;
}

.panel-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
}

.label-with-action {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.preset-list {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 16px;
}

.preset-button {
  text-align: left;
  border: 1px solid #e5e7eb;
  background: #fff;
  border-radius: 8px;
  padding: 10px;
  cursor: pointer;
  color: #303133;
  min-height: 96px;
}

.preset-button.active {
  border-color: #409eff;
  background: #ecf5ff;
}

.preset-button span {
  display: block;
  color: #6b7280;
  font-size: 12px;
  line-height: 1.45;
}

.preset-top {
  display: flex !important;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
  color: #20242a !important;
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 12px;
}

.comic-hint {
  margin-bottom: 12px;
}
.depth-group {
  width: 100%;
  display: grid;
  grid-template-columns: repeat(4, 1fr);
}

.switches {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 10px;
}

.preflight-box {
  margin-top: 16px;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 12px;
  background: #fbfbfc;
}

.preflight-box.ready {
  border-color: #b3e19d;
  background: #f0f9eb;
}

.preflight-box.blocked {
  border-color: #fab6b6;
  background: #fef0f0;
}

.preflight-head,
.preflight-stats {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.preflight-stats {
  justify-content: flex-start;
  flex-wrap: wrap;
  margin-top: 10px;
}

.preflight-stats span {
  background: rgba(255, 255, 255, 0.75);
  border: 1px solid rgba(0, 0, 0, 0.06);
  border-radius: 6px;
  padding: 4px 8px;
  font-size: 12px;
  color: #4b5563;
}

.preflight-runtime {
  margin-top: 8px;
  color: #606266;
  font-size: 12px;
}

.preflight-list {
  margin-top: 8px;
  font-size: 12px;
  line-height: 1.65;
}

.preflight-list.danger {
  color: #c45656;
}

.preflight-list.warning {
  color: #a16207;
}

.preflight-list.tip {
  color: #337ecc;
}

.daily-plan-box {
  margin-top: 16px;
  border-top: 1px solid #ebeef5;
  padding-top: 16px;
}

.daily-plan-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.daily-plan-head div div {
  color: #6b7280;
  font-size: 12px;
  line-height: 1.5;
  margin-top: 4px;
}

.daily-plan-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}

.daily-plan-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.daily-plan-field span {
  color: #606266;
  font-size: 12px;
}

.daily-plan-actions {
  display: flex;
  gap: 10px;
  justify-content: flex-end;
}

.daily-guard-box {
  margin-top: 12px;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 12px;
  background: #fbfbfc;
}

.daily-guard-box.ready {
  border-color: #b3e19d;
  background: #f0f9eb;
}

.daily-guard-box.blocked {
  border-color: #f3d19e;
  background: #fdf6ec;
}

.daily-guard-head,
.daily-guard-stats {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.daily-guard-stats {
  justify-content: flex-start;
  flex-wrap: wrap;
  margin-top: 10px;
}

.daily-guard-stats span {
  background: rgba(255, 255, 255, 0.75);
  border: 1px solid rgba(0, 0, 0, 0.06);
  border-radius: 6px;
  padding: 4px 8px;
  color: #4b5563;
  font-size: 12px;
}

.status-panel {
  min-height: 190px;
}

.task-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 12px;
}

.task-name {
  font-size: 16px;
  font-weight: 600;
}

.task-meta {
  margin-top: 4px;
  color: #8a9099;
  font-size: 12px;
}

.error-box {
  margin-top: 10px;
  padding: 10px;
  border-radius: 6px;
  color: #c45656;
  background: #fef0f0;
  font-size: 13px;
}

.result-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
  flex-wrap: wrap;
}

.delivery-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin-top: 16px;
}

.delivery-card {
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 12px;
  background: #fbfbfc;
}

.delivery-card p {
  margin: 8px 0 0;
  color: #4b5563;
  font-size: 13px;
  line-height: 1.55;
}

.delivery-head,
.score-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.publish-title {
  color: #20242a !important;
  font-weight: 600;
}

.delivery-line {
  margin-top: 8px;
  color: #6b7280;
  font-size: 12px;
  line-height: 1.5;
}

.repair-button {
  margin-top: 10px;
}

.score-row {
  margin-top: 10px;
  color: #606266;
  font-size: 13px;
}

.score-row strong {
  color: #20242a;
  font-size: 22px;
}

.tag-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 10px 0 2px;
}

.compact-panel {
  height: 350px;
}

.log-list {
  height: 260px;
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.log-row {
  display: grid;
  grid-template-columns: 58px minmax(0, 1fr);
  gap: 8px;
  align-items: start;
  font-size: 12px;
  color: #4b5563;
}

.log-row.success {
  color: #2f7d32;
}

.log-row.warning {
  color: #a16207;
}

.log-row.error {
  color: #b91c1c;
}

.log-time {
  color: #9ca3af;
  font-variant-numeric: tabular-nums;
}

.recipe-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.recipe-item {
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 12px;
  background: #fafafa;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.recipe-item span {
  color: #6b7280;
  font-size: 13px;
  line-height: 1.5;
}

@media (max-width: 960px) {
  .page-head {
    flex-direction: column;
  }

  .page-head .el-button {
    width: 100%;
  }

  .preset-list,
  .form-grid,
  .daily-plan-grid,
  .delivery-grid,
  .recipe-grid {
    grid-template-columns: 1fr;
  }

  .depth-group {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .daily-plan-actions {
    flex-direction: column;
  }

  .daily-plan-actions .el-button {
    width: 100%;
    margin-left: 0;
  }
}

/* 分集产物卡片里的视频播放器 */
.episode-video {
  width: 100%;
  max-width: 320px;
  max-height: 180px;
  border-radius: 6px;
  background: #000;
}

/* 历史成片卡片网格 */
.history-card {
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 8px;
  padding: 12px;
  margin-bottom: 16px;
  transition: box-shadow 0.2s, transform 0.2s;
}
.history-card:hover {
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.08);
  transform: translateY(-2px);
}
.history-card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.history-video {
  width: 100%;
  max-height: 360px;
  border-radius: 6px;
  background: #000;
  display: block;
}
.history-card-title {
  margin-top: 8px;
  font-size: 14px;
  font-weight: 500;
  color: #20242a;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.history-card-meta {
  margin-top: 4px;
  font-size: 12px;
  color: #909399;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.history-card-time {
  color: #909399;
}
</style>
