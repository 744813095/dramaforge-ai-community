<template>
  <div class="delivery-dashboard" v-loading="loading">
    <div class="page-head">
      <div>
        <h2>交付中控</h2>
        <p>项目、成片、导出包和自动任务的当前状态。</p>
      </div>
      <div class="head-actions">
        <el-button @click="loadDashboard" :loading="loading">
          <el-icon><RefreshRight /></el-icon>
          刷新
        </el-button>
        <el-button type="primary" @click="$router.push('/autopilot')">
          <el-icon><MagicStick /></el-icon>
          开始制片
        </el-button>
      </div>
    </div>

    <el-card class="status-card">
      <div class="status-layout">
        <div>
          <div class="status-kicker">平台交付状态</div>
          <div class="status-title">
            {{ dashboard.delivery_level || '检测中' }}
            <el-tag :type="deliveryTagType" size="large">{{ deliveryTagText }}</el-tag>
          </div>
          <div class="status-meta">
            <span>{{ dashboard.ffmpeg ? 'FFmpeg 正常' : 'FFmpeg 缺失' }}</span>
            <span>默认服务：{{ serviceText }}</span>
            <span>{{ stats.active_task_count || 0 }} 个任务处理中</span>
            <span v-if="stats.stale_task_count">{{ stats.stale_task_count }} 个历史任务待处理</span>
          </div>
        </div>
        <div class="status-lists">
          <div v-if="dashboard.blocking?.length" class="notice danger">
            <strong>阻断</strong>
            <span v-for="item in dashboard.blocking" :key="item">{{ item }}</span>
          </div>
          <div v-if="dashboard.warnings?.length" class="notice warning">
            <strong>提醒</strong>
            <span v-for="item in dashboard.warnings" :key="item">{{ item }}</span>
          </div>
          <div v-if="!dashboard.blocking?.length && !dashboard.warnings?.length" class="notice success">
            <strong>通过</strong>
            <span>当前环境具备生成、合成和交付成片的基础条件。</span>
          </div>
        </div>
      </div>
    </el-card>

    <div class="metric-grid">
      <div class="metric-card">
        <el-icon><Film /></el-icon>
        <span>项目</span>
        <strong>{{ stats.project_count || 0 }}</strong>
      </div>
      <div class="metric-card">
        <el-icon><Tickets /></el-icon>
        <span>剧本</span>
        <strong>{{ stats.script_count || 0 }}</strong>
      </div>
      <div class="metric-card">
        <el-icon><DataAnalysis /></el-icon>
        <span>分镜</span>
        <strong>{{ stats.storyboard_count || 0 }}</strong>
      </div>
      <div class="metric-card">
        <el-icon><VideoCamera /></el-icon>
        <span>成片</span>
        <strong>{{ stats.composed_count || 0 }}</strong>
      </div>
      <div class="metric-card">
        <el-icon><FolderChecked /></el-icon>
        <span>导出包</span>
        <strong>{{ stats.export_count || 0 }}</strong>
      </div>
    </div>

    <el-row :gutter="20">
      <el-col :xs="24" :xl="14">
        <el-card class="panel">
          <template #header>
            <div class="panel-head">
              <div>
                <strong>可发布样片</strong>
                <span>最近生成的竖屏 MP4</span>
              </div>
              <el-button text type="primary" @click="$router.push('/projects')">查看项目</el-button>
            </div>
          </template>

          <div v-if="sampleVideos.length" class="sample-grid">
            <div v-for="item in sampleVideos" :key="item.video_url" class="sample-card">
              <video :src="item.video_url" controls preload="metadata" />
              <div class="sample-body">
                <div class="sample-title">
                  EP{{ item.episode_number }} {{ item.episode_title || item.project_title }}
                </div>
                <div class="sample-meta">
                  <span>{{ item.media?.width || '-' }}x{{ item.media?.height || '-' }}</span>
                  <span>{{ item.media?.duration || 0 }}s</span>
                  <span>{{ item.media?.fps || 0 }}fps</span>
                </div>
                <div class="sample-tags">
                  <el-tag
                    size="small"
                    :type="item.media?.width >= 720 && item.media?.height >= 1280 ? 'success' : 'warning'"
                  >
                    竖屏
                  </el-tag>
                  <el-tag size="small" :type="item.media?.has_audio ? 'success' : 'warning'">
                    {{ item.media?.has_audio ? '有音轨' : '无音轨' }}
                  </el-tag>
                  <el-tag size="small" :type="item.selected_ready ? 'success' : 'info'">
                    {{ item.selected_ready ? '精选级' : '待质检' }}
                  </el-tag>
                  <el-link :href="item.video_url" target="_blank" type="primary">MP4</el-link>
                </div>
              </div>
            </div>
          </div>
          <el-empty v-else description="暂无成片样片" :image-size="72" />
        </el-card>
      </el-col>

      <el-col :xs="24" :xl="10">
        <el-card class="panel">
          <template #header>
            <div class="panel-head">
              <div>
                <strong>近期自动任务</strong>
                <span>生成、合成和导出进度</span>
              </div>
            </div>
          </template>
          <el-table :data="recentTasks" height="360" size="small" empty-text="暂无任务">
            <el-table-column prop="id" label="任务" width="72" />
            <el-table-column prop="name" label="当前步骤" min-width="180" show-overflow-tooltip />
            <el-table-column label="状态" width="88">
              <template #default="{ row }">
                <el-tag :type="taskStatusType(row.status)" size="small">{{ taskStatusLabel(row.status) }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="进度" width="96">
              <template #default="{ row }">
                <el-progress :percentage="row.progress || 0" :stroke-width="8" :show-text="false" />
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-col>
    </el-row>

    <el-card class="panel project-panel">
      <template #header>
        <div class="panel-head">
          <div>
            <strong>项目生产看板</strong>
            <span>从剧本到成片的交付进度</span>
          </div>
          <el-button type="primary" plain @click="$router.push('/projects')">
            <el-icon><Plus /></el-icon>
            新建项目
          </el-button>
        </div>
      </template>

      <el-table :data="projects" size="small" empty-text="暂无项目">
        <el-table-column prop="title" label="项目" min-width="190" show-overflow-tooltip />
        <el-table-column prop="genre" label="题材" width="110" />
        <el-table-column label="剧本" width="100">
          <template #default="{ row }">{{ row.script_count }}/{{ row.total_episodes }}</template>
        </el-table-column>
        <el-table-column label="分镜" width="96">
          <template #default="{ row }">{{ row.storyboard_count }}</template>
        </el-table-column>
        <el-table-column label="成片" width="96">
          <template #default="{ row }">
            <el-tag :type="row.composed_count ? 'success' : 'info'" size="small">{{ row.composed_count }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="质量" width="120">
          <template #default="{ row }">
            <span v-if="row.quality_average">{{ row.quality_average }}/10</span>
            <span v-else class="muted">未评分</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="210">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click="$router.push(`/project/${row.id}`)">详情</el-button>
            <el-button size="small" text @click="$router.push(`/workshop/${row.id}`)">工作台</el-button>
            <el-link v-if="row.latest_video_url" :href="row.latest_video_url" target="_blank" type="success">样片</el-link>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import api from '../api'

const loading = ref(false)
const dashboard = ref<any>({})

const stats = computed(() => dashboard.value.stats || {})
const projects = computed(() => dashboard.value.projects || [])
const sampleVideos = computed(() => dashboard.value.sample_videos || [])
const recentTasks = computed(() => dashboard.value.recent_tasks || [])
const serviceText = computed(() => {
  const services = dashboard.value.services || []
  return services.length ? services.join(' / ') : '未配置'
})
const deliveryTagType = computed(() => {
  if (dashboard.value.blocking?.length) return 'danger'
  if (dashboard.value.delivery_level === '精选级样片') return 'success'
  if (dashboard.value.delivery_level === '成片可交付') return 'success'
  return 'warning'
})
const deliveryTagText = computed(() => {
  if (dashboard.value.blocking?.length) return '需处理'
  if (dashboard.value.delivery_level === '精选级样片') return '精选通过'
  if (dashboard.value.delivery_level === '成片可交付') return '成片就绪'
  return '待成片'
})

function taskStatusLabel(status: string) {
  return ({
    pending: '等待',
    processing: '运行中',
    completed: '完成',
    failed: '失败',
  } as Record<string, string>)[status] || status
}

function taskStatusType(status: string) {
  return ({
    pending: 'info',
    processing: 'warning',
    completed: 'success',
    failed: 'danger',
  } as Record<string, string>)[status] || 'info'
}

async function loadDashboard() {
  loading.value = true
  try {
    dashboard.value = await api.get('/release/dashboard')
  } finally {
    loading.value = false
  }
}

onMounted(loadDashboard)
</script>

<style scoped>
.delivery-dashboard {
  color: #20242a;
}

.page-head,
.head-actions,
.panel-head,
.status-title,
.status-meta,
.sample-meta,
.sample-tags {
  display: flex;
  align-items: center;
}

.page-head {
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 20px;
}

.page-head h2 {
  margin: 0;
  font-size: 24px;
}

.page-head p {
  margin: 6px 0 0;
  color: #667085;
  font-size: 14px;
}

.head-actions {
  gap: 10px;
}

.status-card,
.panel {
  border-radius: 8px;
}

.status-card {
  margin-bottom: 16px;
}

.status-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.1fr) minmax(280px, 0.9fr);
  gap: 22px;
}

.status-kicker {
  color: #667085;
  font-size: 13px;
  margin-bottom: 8px;
}

.status-title {
  gap: 12px;
  font-size: 30px;
  font-weight: 700;
}

.status-meta {
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
}

.status-meta span,
.sample-meta span {
  border: 1px solid #e5e7eb;
  background: #f8fafc;
  border-radius: 6px;
  color: #475467;
  font-size: 12px;
  padding: 4px 8px;
}

.status-lists {
  display: grid;
  gap: 10px;
}

.notice {
  display: grid;
  gap: 6px;
  border-radius: 8px;
  padding: 12px;
  font-size: 13px;
  line-height: 1.5;
}

.notice.danger {
  color: #b42318;
  background: #fff1f0;
  border: 1px solid #fecdca;
}

.notice.warning {
  color: #92400e;
  background: #fffbeb;
  border: 1px solid #fde68a;
}

.notice.success {
  color: #067647;
  background: #ecfdf3;
  border: 1px solid #abefc6;
}

.metric-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 20px;
}

.metric-card {
  display: grid;
  grid-template-columns: auto 1fr;
  align-items: center;
  gap: 4px 10px;
  min-height: 92px;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  background: #fff;
  padding: 16px;
}

.metric-card .el-icon {
  grid-row: span 2;
  color: #2563eb;
  font-size: 24px;
}

.metric-card span {
  color: #667085;
  font-size: 13px;
}

.metric-card strong {
  font-size: 26px;
}

.panel {
  margin-bottom: 20px;
}

.panel-head {
  justify-content: space-between;
  gap: 12px;
}

.panel-head > div {
  display: grid;
  gap: 4px;
}

.panel-head strong {
  font-size: 15px;
}

.panel-head span {
  color: #667085;
  font-size: 12px;
}

.sample-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(220px, 100%), 1fr));
  gap: 14px;
}

.sample-card {
  min-width: 0;
  overflow: hidden;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  background: #fff;
}

.sample-card video {
  display: block;
  width: 100%;
  aspect-ratio: 9 / 16;
  max-height: 360px;
  object-fit: cover;
  background: #050505;
}

.sample-body {
  padding: 12px;
}

.sample-title {
  font-weight: 600;
  line-height: 1.45;
}

.sample-meta {
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.sample-tags {
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}

.project-panel {
  margin-bottom: 0;
}

.muted {
  color: #98a2b3;
}

@media (max-width: 1100px) {
  .status-layout,
  .metric-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 720px) {
  .delivery-dashboard {
    min-width: 0;
  }

  .page-head,
  .head-actions,
  .panel-head {
    align-items: stretch;
    flex-direction: column;
  }

  .page-head {
    gap: 12px;
  }

  .page-head h2 {
    font-size: 22px;
  }

  .head-actions {
    width: 100%;
  }

  .head-actions .el-button {
    width: 100%;
    margin-left: 0;
  }

  .status-layout,
  .metric-grid {
    grid-template-columns: 1fr;
  }

  .status-title {
    align-items: flex-start;
    flex-direction: column;
    gap: 8px;
    font-size: 24px;
    line-height: 1.25;
  }

  .status-meta {
    align-items: stretch;
    display: grid;
  }

  .metric-card {
    min-height: 76px;
  }

  .sample-card video {
    max-height: 420px;
  }

  .project-panel :deep(.el-table) {
    overflow-x: auto;
  }
}
</style>
