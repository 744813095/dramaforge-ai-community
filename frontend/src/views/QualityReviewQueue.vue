<template>
  <div class="quality-review-page">
    <header class="page-header">
      <div>
        <p class="eyebrow">SHARED QUALITY</p>
        <h1>异常镜头复核</h1>
        <p class="page-description">仅处理自动质检未能安全决策的异常项；默认优先展示阻塞问题。</p>
      </div>
    </header>

    <el-card class="filter-card" shadow="never">
      <el-form class="filter-form" inline @submit.prevent="loadQueue()">
        <el-form-item label="业务域">
          <el-select
            v-model="domainFilter"
            aria-label="按业务域筛选复核项"
            :disabled="queueBusy"
            placeholder="全部业务域"
            clearable
          >
            <el-option label="AI 漫剧" value="comic" />
            <el-option label="AI 知识视频" value="knowledge_video" />
          </el-select>
        </el-form-item>
        <el-form-item label="复核状态">
          <el-select
            v-model="statusFilter"
            aria-label="按状态筛选复核项"
            :disabled="queueBusy"
            placeholder="全部状态"
            clearable
          >
            <el-option label="待复核" value="pending" />
            <el-option label="已采用" value="accepted" />
            <el-option label="已请求重生成" value="regenerate_requested" />
            <el-option label="已放弃" value="abandoned" />
          </el-select>
        </el-form-item>
        <el-form-item class="query-action">
          <el-button
            native-type="submit"
            type="primary"
            :loading="loadingQueue"
            :disabled="queueBusy"
            aria-label="查询异常复核队列"
          >
            查询
          </el-button>
        </el-form-item>
      </el-form>
      <p class="filter-hint">队列不会在修改筛选条件时自动请求；点击“查询”应用新条件。</p>
    </el-card>

    <el-alert
      v-if="queueError"
      class="state-alert"
      type="error"
      :title="queueError"
      :closable="false"
      show-icon
    />

    <el-card v-if="latestReportJobId" class="report-card" shadow="never">
      <template #header>
        <div class="report-heading">
          <strong>最近操作的成片报告</strong>
          <span class="muted">任务 {{ latestReportJobId }}</span>
        </div>
      </template>
      <div v-if="latestReportState?.loading" class="muted" aria-live="polite">正在刷新成片报告…</div>
      <el-alert
        v-else-if="latestReportState?.error"
        type="error"
        :title="latestReportState.error"
        :closable="false"
        show-icon
      />
      <el-alert
        v-else-if="latestReportState?.unavailable"
        type="info"
        title="成片报告尚未生成（服务端返回 404），可稍后刷新队列重试。"
        :closable="false"
        show-icon
      />
      <el-descriptions v-else-if="latestReportState?.report" :column="4" border>
        <el-descriptions-item label="交付分">{{ latestReportState.report.delivery_score }}</el-descriptions-item>
        <el-descriptions-item label="等级">{{ latestReportState.report.grade }}</el-descriptions-item>
        <el-descriptions-item label="硬门禁">
          {{ latestReportState.report.hard_gates_passed ? '通过' : '未通过' }}
        </el-descriptions-item>
        <el-descriptions-item label="可发布">
          {{ latestReportState.report.publishable ? '是' : '否' }}
        </el-descriptions-item>
      </el-descriptions>
    </el-card>

    <div v-if="loadingQueue" class="loading-state" aria-live="polite">
      <el-skeleton :rows="8" animated />
    </div>
    <el-empty
      v-else-if="reviewItems.length === 0"
      description="当前筛选条件下没有异常复核项"
    />

    <section v-else class="review-list" aria-label="异常复核项列表">
      <el-card
        v-for="review in reviewItems"
        :key="review.id"
        class="review-card"
        shadow="never"
      >
        <template #header>
          <div class="review-heading">
            <div>
              <div class="title-line">
                <h2>{{ domainLabel(review.domain) }} · {{ shotLabel(review.shot_id) }}</h2>
                <el-tag :type="statusTagType(review.status)" effect="light">
                  {{ statusLabel(review.status) }}
                </el-tag>
                <el-tag v-if="blockingCount(review)" type="danger" effect="dark">
                  阻塞 {{ blockingCount(review) }}
                </el-tag>
                <el-tag v-if="warningCount(review)" type="warning" effect="plain">
                  警告 {{ warningCount(review) }}
                </el-tag>
              </div>
              <p class="muted review-id">复核 {{ review.id }} · 任务 {{ review.job_id }}</p>
            </div>
            <div class="cost-summary">
              <span>累计成本 ¥{{ formatCost(review.accumulated_cost) }}</span>
              <span>自动重试 {{ review.retry_count }} 次</span>
            </div>
          </div>
        </template>

        <section class="review-section" :aria-labelledby="`findings-${review.id}`">
          <h3 :id="`findings-${review.id}`">异常证据</h3>
          <div class="finding-grid">
            <article v-for="finding in review.findings" :key="finding.id" class="finding-item">
              <div class="finding-title">
                <code>{{ finding.code }}</code>
                <el-tag :type="finding.blocks_publish ? 'danger' : 'warning'" size="small">
                  {{ finding.blocks_publish ? '阻塞' : severityLabel(finding.severity) }}
                </el-tag>
              </div>
              <dl class="metric-list">
                <div v-if="findingMetric(finding, 'score') !== null">
                  <dt>得分</dt>
                  <dd>{{ findingMetric(finding, 'score') }}</dd>
                </div>
                <div v-if="findingMetric(finding, 'threshold') !== null">
                  <dt>阈值</dt>
                  <dd>{{ findingMetric(finding, 'threshold') }}</dd>
                </div>
                <div v-if="findingTimeRange(finding)">
                  <dt>时间范围</dt>
                  <dd>{{ findingTimeRange(finding) }}</dd>
                </div>
                <div>
                  <dt>检测器</dt>
                  <dd>{{ finding.detector }}</dd>
                </div>
              </dl>
              <details v-if="hasFindingPayload(finding)" class="evidence-details">
                <summary>查看服务端公开证据</summary>
                <pre>{{ formatFindingPayload(finding) }}</pre>
              </details>
            </article>
          </div>
          <p v-if="!review.findings.length" class="unavailable-state">服务端未返回可展示的异常证据。</p>
        </section>

        <section class="review-section review-metadata" aria-label="复核恢复信息">
          <dl class="metadata-grid">
            <div>
              <dt>续跑点</dt>
              <dd><code>{{ review.resume_from }}</code></dd>
            </div>
            <div>
              <dt>预计重跑阶段</dt>
              <dd>{{ stageSummary(review) }}</dd>
            </div>
            <div>
              <dt>最后失败原因</dt>
              <dd>{{ review.last_failure_reason || '无公开失败原因' }}</dd>
            </div>
            <div>
              <dt>创建时间</dt>
              <dd>{{ formatDate(review.created_at) }}</dd>
            </div>
          </dl>
        </section>

        <section class="review-section" :aria-labelledby="`compare-${review.id}`">
          <h3 :id="`compare-${review.id}`">当前版本与候选版本</h3>
          <div class="preview-layout">
            <article class="artifact-card current-artifact">
              <div class="artifact-heading">
                <strong>当前版本</strong>
                <el-tag size="small" type="info">基准</el-tag>
              </div>
              <video
                v-if="review.current_artifact.url && isVideoArtifact(review.current_artifact)"
                class="media-preview"
                :src="review.current_artifact.url"
                controls
                preload="metadata"
                :aria-label="`${shotLabel(review.shot_id)}当前视频版本`"
              />
              <img
                v-else-if="review.current_artifact.url && isImageArtifact(review.current_artifact)"
                class="media-preview"
                :src="review.current_artifact.url"
                loading="lazy"
                :alt="`${shotLabel(review.shot_id)}当前图片版本`"
              />
              <a
                v-else-if="review.current_artifact.url"
                class="media-link"
                :href="review.current_artifact.url"
                target="_blank"
                rel="noreferrer"
              >打开公开媒体</a>
              <div v-else class="unavailable-state">预览不可用：服务端未提供公开 URL</div>
              <ArtifactMetadata :artifact="review.current_artifact" />
            </article>

            <div class="candidate-column">
              <article
                v-for="candidate in review.candidate_artifacts"
                :key="candidate.id"
                class="artifact-card candidate-artifact"
                :class="{ selected: selectedArtifacts[review.id] === candidate.id }"
              >
                <div class="artifact-heading">
                  <el-radio
                    v-model="selectedArtifacts[review.id]"
                    :value="candidate.id"
                    :disabled="candidate.is_stale || queueBusy || review.status !== 'pending'"
                    :aria-label="`选择候选版本 ${candidate.id}`"
                  >
                    选择候选版本
                  </el-radio>
                  <el-tag :type="candidate.is_stale ? 'danger' : 'success'" size="small">
                    {{ candidate.is_stale ? '已过期' : '新鲜' }}
                  </el-tag>
                </div>
                <video
                  v-if="candidate.url && isVideoArtifact(candidate)"
                  class="media-preview"
                  :src="candidate.url"
                  controls
                  preload="metadata"
                  :aria-label="`${shotLabel(review.shot_id)}候选视频版本`"
                />
                <img
                  v-else-if="candidate.url && isImageArtifact(candidate)"
                  class="media-preview"
                  :src="candidate.url"
                  loading="lazy"
                  :alt="`${shotLabel(review.shot_id)}候选图片版本`"
                />
                <a
                  v-else-if="candidate.url"
                  class="media-link"
                  :href="candidate.url"
                  target="_blank"
                  rel="noreferrer"
                >打开公开媒体</a>
                <div v-else class="unavailable-state">预览不可用：服务端未提供公开 URL</div>
                <ArtifactMetadata :artifact="candidate" />
              </article>
              <div v-if="!review.candidate_artifacts.length" class="unavailable-state candidate-empty">
                当前复核项没有公开候选版本。
              </div>
            </div>
          </div>
        </section>

        <section class="review-section protected-metadata" aria-label="受保护的生成元数据">
          <h3>受保护的生成元数据</h3>
          <p class="muted">后端公共质量 API 故意不返回原始生成敏感信息。</p>
          <dl class="protected-grid">
            <div><dt>原始提示词</dt><dd>服务端未公开</dd></div>
            <div><dt>负面提示词</dt><dd>服务端未公开</dd></div>
            <div><dt>参考素材</dt><dd>服务端未公开</dd></div>
          </dl>
        </section>

        <footer class="action-bar">
          <span class="action-hint">每个操作提交前都会确认实际续跑范围。</span>
          <div class="action-buttons">
            <el-button
              type="success"
              :loading="isSubmitting(review.id)"
              :disabled="availability(review).acceptDisabled"
              :title="availability(review).acceptReason"
              @click="confirmAndSubmit(review, 'accept', { artifactId: selectedArtifacts[review.id] })"
            >
              采用此版
            </el-button>
            <el-button
              :disabled="availability(review).rowActionsDisabled"
              @click="confirmAndSubmit(review, 'regenerate')"
            >
              重新生成
            </el-button>
            <el-button
              :disabled="availability(review).rowActionsDisabled"
              @click="openSwitchModelDialog(review)"
            >
              换模型
            </el-button>
            <el-button
              :disabled="availability(review).rowActionsDisabled"
              @click="openEditPromptDialog(review)"
            >
              修改提示词
            </el-button>
            <el-button
              type="danger"
              plain
              :disabled="availability(review).rowActionsDisabled"
              @click="confirmAndSubmit(review, 'abandon')"
            >
              放弃
            </el-button>
          </div>
        </footer>
      </el-card>
    </section>

    <el-dialog
      v-model="switchModelDialogVisible"
      title="切换生成模型"
      width="min(480px, 92vw)"
      :close-on-click-modal="false"
    >
      <el-form label-position="top" @submit.prevent="submitSwitchModel">
        <el-form-item label="Provider 配置 ID" required>
          <el-input-number
            v-model="providerConfigId"
            :min="1"
            :precision="0"
            controls-position="right"
            aria-label="新的 Provider 配置 ID"
          />
        </el-form-item>
        <p class="muted">仅提交公开配置 ID；服务端会校验配置是否匹配当前素材类型。</p>
      </el-form>
      <template #footer>
        <el-button @click="switchModelDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="dialogSubmitting" @click="submitSwitchModel">
          继续确认
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="editPromptDialogVisible"
      title="使用新提示词重新生成"
      width="min(600px, 92vw)"
      :close-on-click-modal="false"
    >
      <el-form label-position="top" @submit.prevent="submitEditPrompt">
        <el-form-item label="新的操作员提示词" required>
          <el-input
            v-model="operatorPrompt"
            type="textarea"
            :rows="7"
            :maxlength="12000"
            show-word-limit
            aria-label="输入新的操作员提示词"
            placeholder="请输入用于本次重生成的新提示词"
          />
        </el-form-item>
        <el-alert
          type="info"
          title="原始提示词服务端未公开；此处输入是新的明确操作指令。"
          :closable="false"
          show-icon
        />
      </el-form>
      <template #footer>
        <el-button @click="editPromptDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="dialogSubmitting" @click="submitEditPrompt">
          继续确认
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, defineComponent, h, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  listQualityReviewItems,
  loadQualityFinalReport,
  submitQualityReviewAction,
} from '../api/quality'
import type {
  FinalMediaReport,
  JsonObject,
  JsonValue,
  PublicArtifact,
  QualityDomain,
  QualityReviewItem,
  ReviewActionName,
  ReviewActionPayload,
  ReviewFinding,
  ReviewStatus,
} from '../types/quality'
import {
  buildReviewAction,
  createLatestRequestCoordinator,
  downstreamStagePlan,
  reviewActionAvailability,
  sortReviewItems,
} from '../utils/qualityReview.mjs'

interface ReportState {
  loading: boolean
  unavailable: boolean
  report: FinalMediaReport | null
  error: string
}

const ArtifactMetadata = defineComponent({
  name: 'ArtifactMetadata',
  props: {
    artifact: { type: Object as () => PublicArtifact, required: true },
  },
  setup(props) {
    return () => h('dl', { class: 'artifact-metadata' }, [
      h('div', [h('dt', 'Provider'), h('dd', props.artifact.provider || '服务端未提供')]),
      h('div', [h('dt', '模型'), h('dd', props.artifact.model || '服务端未提供')]),
      h('div', [h('dt', '模型版本'), h('dd', props.artifact.model_version || '服务端未提供')]),
      h('div', [h('dt', '素材类型'), h('dd', props.artifact.kind)]),
      h('div', [h('dt', '实际成本'), h('dd', props.artifact.actual_cost == null ? '未提供' : `¥${props.artifact.actual_cost.toFixed(2)}`)]),
      h('div', [h('dt', '状态'), h('dd', props.artifact.status)]),
    ])
  },
})

const domainFilter = ref<QualityDomain | ''>('')
const statusFilter = ref<ReviewStatus | ''>('pending')
const loadingQueue = ref(false)
const queueError = ref('')
const reviewItems = ref<QualityReviewItem[]>([])
const selectedArtifacts = reactive<Record<string, string>>({})
const submittingReviewId = ref('')
const actionFlowLocked = ref(false)
const activeActionReviewId = ref('')
const filterRevision = ref(0)
const queueRequests = createLatestRequestCoordinator()
const queueBusy = computed(() => loadingQueue.value || actionFlowLocked.value)

const reportStates = reactive<Record<string, ReportState>>({})
const latestReportJobId = ref('')
const latestReportState = computed(() => (
  latestReportJobId.value ? reportStates[latestReportJobId.value] : undefined
))

const switchModelDialogVisible = ref(false)
const editPromptDialogVisible = ref(false)
const dialogReview = ref<QualityReviewItem | null>(null)
const providerConfigId = ref<number | undefined>(undefined)
const operatorPrompt = ref('')
const dialogSubmitting = computed(() => Boolean(
  dialogReview.value
  && actionFlowLocked.value
  && activeActionReviewId.value === dialogReview.value.id,
))

watch([domainFilter, statusFilter], () => {
  filterRevision.value += 1
  if (loadingQueue.value) queueError.value = '筛选条件已改变，请点击“查询”应用新条件。'
})

function errorMessage(error: unknown, fallback: string) {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail
  if (error instanceof Error && error.message) return error.message
  return fallback
}

async function loadQueue(force = false) {
  const requestToken = queueRequests.start({ force })
  if (requestToken === null) return
  const revision = filterRevision.value
  const query = { status: statusFilter.value, domain: domainFilter.value, limit: 200, offset: 0 }
  loadingQueue.value = true
  queueError.value = ''
  try {
    const payload = await listQualityReviewItems(query)
    if (!queueRequests.isCurrent(requestToken) || revision !== filterRevision.value) return
    reviewItems.value = sortReviewItems(payload)
    for (const review of reviewItems.value) {
      const selection = selectedArtifacts[review.id]
      if (reviewActionAvailability(review, selection).acceptDisabled) {
        selectedArtifacts[review.id] = ''
      }
    }
  } catch (error) {
    if (queueRequests.isCurrent(requestToken) && revision === filterRevision.value) {
      queueError.value = errorMessage(error, '异常复核队列加载失败。')
    }
  } finally {
    if (queueRequests.finish(requestToken)) loadingQueue.value = false
  }
}

async function refreshFinalReport(jobId: string) {
  latestReportJobId.value = jobId
  reportStates[jobId] = { loading: true, unavailable: false, report: null, error: '' }
  try {
    const report = await loadQualityFinalReport(jobId)
    reportStates[jobId] = {
      loading: false,
      unavailable: report === null,
      report,
      error: '',
    }
  } catch (error) {
    reportStates[jobId] = {
      loading: false,
      unavailable: false,
      report: null,
      error: errorMessage(error, '成片报告刷新失败。'),
    }
  }
}

function actionLabel(action: ReviewActionName) {
  return ({
    accept: '采用候选版本',
    regenerate: '使用新随机策略重新生成',
    switch_model: '切换模型并重新生成',
    edit_prompt: '使用新提示词重新生成',
    abandon: '放弃该复核项',
  } as const)[action]
}

function confirmationFor(review: QualityReviewItem, action: ReviewActionName) {
  const resumeFrom = action === 'accept' ? 'compose' : review.resume_from
  const plan = downstreamStagePlan(review.domain, resumeFrom)
  if (!plan.valid) return plan
  if (action === 'abandon') {
    return {
      ...plan,
      confirmationText: `放弃后任务将停止，不会续跑。当前续跑点对应的下游范围：${plan.stages.map((stage: { label: string }) => stage.label).join(' → ')}`,
    }
  }
  const prefix = action === 'accept' ? '采用候选后将从合成阶段恢复。' : ''
  return { ...plan, confirmationText: `${prefix}${plan.confirmationText}` }
}

async function confirmAndSubmit(
  review: QualityReviewItem,
  action: ReviewActionName,
  options: Record<string, unknown> = {},
) {
  if (queueBusy.value) {
    ElMessage.info('已有队列请求或复核操作正在进行，请稍候。')
    return false
  }
  const plan = confirmationFor(review, action)
  if (!plan.valid) {
    ElMessage.error(plan.confirmationText)
    return false
  }

  let payload: ReviewActionPayload
  try {
    payload = buildReviewAction(action, options) as ReviewActionPayload
  } catch (error) {
    ElMessage.warning(errorMessage(error, '操作参数无效。'))
    return false
  }

  actionFlowLocked.value = true
  activeActionReviewId.value = review.id
  try {
    try {
      await ElMessageBox.confirm(
        `${actionLabel(action)}。${plan.confirmationText}`,
        '确认复核操作',
        {
          confirmButtonText: '确认提交',
          cancelButtonText: '取消',
          type: action === 'abandon' ? 'warning' : 'info',
          distinguishCancelAndClose: true,
        },
      )
    } catch {
      return false
    }

    submittingReviewId.value = review.id
    try {
      await submitQualityReviewAction(review.id, payload)
      ElMessage.success('复核操作已提交。')
      switchModelDialogVisible.value = false
      editPromptDialogVisible.value = false
      await Promise.all([loadQueue(true), refreshFinalReport(review.job_id)])
      return true
    } catch (error) {
      queueError.value = errorMessage(error, '复核操作提交失败。')
      return false
    } finally {
      submittingReviewId.value = ''
    }
  } finally {
    actionFlowLocked.value = false
    activeActionReviewId.value = ''
  }
}

function openSwitchModelDialog(review: QualityReviewItem) {
  dialogReview.value = review
  providerConfigId.value = undefined
  switchModelDialogVisible.value = true
}

async function submitSwitchModel() {
  if (!dialogReview.value) return
  await confirmAndSubmit(dialogReview.value, 'switch_model', {
    providerConfigId: providerConfigId.value,
  })
}

function openEditPromptDialog(review: QualityReviewItem) {
  dialogReview.value = review
  operatorPrompt.value = ''
  editPromptDialogVisible.value = true
}

async function submitEditPrompt() {
  if (!dialogReview.value) return
  await confirmAndSubmit(dialogReview.value, 'edit_prompt', { prompt: operatorPrompt.value })
}

function availability(review: QualityReviewItem) {
  return reviewActionAvailability(
    review,
    selectedArtifacts[review.id],
    queueBusy.value,
  )
}

function isSubmitting(reviewId: string) {
  return submittingReviewId.value === reviewId
}

function domainLabel(domain: QualityDomain) {
  return domain === 'comic' ? 'AI 漫剧' : 'AI 知识视频'
}

function shotLabel(shotId: string | null) {
  return shotId ? `镜头 ${shotId}` : '全片'
}

function statusLabel(status: ReviewStatus) {
  return ({
    pending: '待复核',
    accepted: '已采用',
    regenerate_requested: '已请求重生成',
    abandoned: '已放弃',
  } as const)[status]
}

function statusTagType(status: ReviewStatus) {
  if (status === 'pending') return 'danger'
  if (status === 'accepted') return 'success'
  if (status === 'regenerate_requested') return 'warning'
  return 'info'
}

function severityLabel(severity: ReviewFinding['severity']) {
  return ({ info: '提示', warning: '警告', blocking: '阻塞' } as const)[severity]
}

function blockingCount(review: QualityReviewItem) {
  return review.findings.filter((finding) => finding.blocks_publish || finding.severity === 'blocking').length
}

function warningCount(review: QualityReviewItem) {
  return review.findings.filter((finding) => !finding.blocks_publish && finding.severity === 'warning').length
}

function formatCost(value: number) {
  return Number.isFinite(value) ? value.toFixed(2) : '0.00'
}

function formatDate(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN')
}

function stageSummary(review: QualityReviewItem) {
  return downstreamStagePlan(review.domain, review.resume_from).confirmationText
}

function isJsonObject(value: JsonValue | undefined): value is JsonObject {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value))
}

function findingPayloadValue(finding: ReviewFinding, key: string) {
  const direct = finding.payload[key]
  if (direct !== undefined) return direct
  const evidence = finding.payload.evidence
  return isJsonObject(evidence) ? evidence[key] : undefined
}

function findingMetric(finding: ReviewFinding, key: 'score' | 'threshold') {
  const value = findingPayloadValue(finding, key)
  return typeof value === 'number' || typeof value === 'string' ? value : null
}

function findingTimeRange(finding: ReviewFinding) {
  const value = findingPayloadValue(finding, 'time_range')
  if (!Array.isArray(value) || value.length < 2) return ''
  const start = Number(value[0])
  const end = Number(value[1])
  if (!Number.isFinite(start) || !Number.isFinite(end)) return ''
  return `${start.toFixed(2)}s – ${end.toFixed(2)}s`
}

function hasFindingPayload(finding: ReviewFinding) {
  return Object.keys(finding.payload).length > 0
}

function formatFindingPayload(finding: ReviewFinding) {
  return JSON.stringify(finding.payload, null, 2)
}

function mediaKind(artifact: PublicArtifact) {
  return `${artifact.kind} ${artifact.url || ''}`.toLowerCase()
}

function isVideoArtifact(artifact: PublicArtifact) {
  return /video|clip|compose|render|\.mp4(?:$|\?)/.test(mediaKind(artifact))
}

function isImageArtifact(artifact: PublicArtifact) {
  return /image|visual|frame|\.png(?:$|\?)|\.jpe?g(?:$|\?)|\.webp(?:$|\?)/.test(mediaKind(artifact))
}

onMounted(loadQueue)
</script>

<style scoped>
.quality-review-page {
  width: min(1440px, 100%);
  margin: 0 auto;
  color: #1f2937;
}

.page-header,
.review-heading,
.title-line,
.artifact-heading,
.action-bar,
.report-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.page-header {
  margin-bottom: 20px;
}

.eyebrow {
  margin: 0 0 6px;
  color: #2563eb;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.14em;
}

h1,
h2,
h3,
p {
  margin-top: 0;
}

h1 {
  margin-bottom: 8px;
  font-size: clamp(26px, 3vw, 36px);
}

h2 {
  margin-bottom: 0;
  font-size: 19px;
}

h3 {
  margin-bottom: 12px;
  font-size: 16px;
}

.page-description,
.muted,
.filter-hint,
.action-hint {
  color: #6b7280;
}

.filter-card,
.report-card,
.state-alert,
.loading-state,
.review-card {
  margin-bottom: 18px;
}

.filter-form {
  display: flex;
  align-items: flex-end;
  flex-wrap: wrap;
}

.filter-form :deep(.el-form-item) {
  margin-bottom: 8px;
}

.filter-form :deep(.el-select) {
  width: 220px;
}

.filter-hint {
  margin: 4px 0 0;
  font-size: 13px;
}

.report-heading .muted,
.review-id {
  font-size: 12px;
}

.title-line {
  justify-content: flex-start;
  flex-wrap: wrap;
}

.review-id {
  margin: 7px 0 0;
  overflow-wrap: anywhere;
}

.cost-summary {
  display: flex;
  flex-direction: column;
  flex: 0 0 auto;
  gap: 5px;
  color: #4b5563;
  font-size: 13px;
  text-align: right;
}

.review-section + .review-section {
  padding-top: 22px;
  margin-top: 22px;
  border-top: 1px solid #e5e7eb;
}

.finding-grid,
.metadata-grid,
.protected-grid,
.artifact-metadata {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 12px;
}

.finding-item,
.artifact-card,
.unavailable-state {
  border: 1px solid #dfe4ea;
  border-radius: 10px;
  background: #fafbfc;
}

.finding-item,
.artifact-card {
  padding: 14px;
}

.finding-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

code {
  color: #334155;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  overflow-wrap: anywhere;
}

.metric-list,
.metadata-grid,
.protected-grid,
.artifact-metadata {
  margin: 0;
}

.metric-list > div,
.metadata-grid > div,
.protected-grid > div,
.artifact-metadata > div {
  min-width: 0;
}

dt {
  margin-bottom: 4px;
  color: #6b7280;
  font-size: 12px;
}

dd {
  margin: 0;
  overflow-wrap: anywhere;
}

.metric-list {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.evidence-details {
  margin-top: 14px;
  color: #4b5563;
  font-size: 13px;
}

.evidence-details summary {
  cursor: pointer;
}

.evidence-details pre {
  max-height: 220px;
  padding: 10px;
  overflow: auto;
  color: #374151;
  white-space: pre-wrap;
  word-break: break-word;
  background: #f3f4f6;
  border-radius: 6px;
}

.preview-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

.candidate-column {
  display: grid;
  gap: 14px;
}

.candidate-artifact {
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.candidate-artifact.selected {
  border-color: #2563eb;
  box-shadow: 0 0 0 2px rgb(37 99 235 / 14%);
}

.media-preview {
  display: block;
  width: 100%;
  max-height: 420px;
  margin: 12px 0;
  object-fit: contain;
  background: #111827;
  border-radius: 8px;
}

.media-link {
  display: inline-block;
  margin: 16px 0;
}

.unavailable-state {
  padding: 28px 14px;
  color: #6b7280;
  text-align: center;
}

.candidate-empty {
  min-height: 120px;
}

.artifact-metadata {
  grid-template-columns: repeat(2, minmax(0, 1fr));
  margin-top: 14px;
  font-size: 13px;
}

.protected-metadata {
  padding: 18px;
  background: #f8fafc;
  border-radius: 10px;
}

.protected-grid dd {
  color: #475569;
  font-weight: 600;
}

.action-bar {
  align-items: flex-start;
  padding-top: 22px;
  margin-top: 22px;
  border-top: 1px solid #e5e7eb;
}

.action-hint {
  font-size: 12px;
}

.action-buttons {
  display: flex;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
}

.action-buttons :deep(.el-button + .el-button) {
  margin-left: 0;
}

.review-card :deep(button:focus-visible),
.review-card :deep(input:focus-visible),
.review-card :deep(a:focus-visible),
.evidence-details summary:focus-visible {
  outline: 3px solid #60a5fa;
  outline-offset: 2px;
}

@media (max-width: 900px) {
  .preview-layout {
    grid-template-columns: 1fr;
  }

  .review-heading,
  .action-bar {
    align-items: stretch;
    flex-direction: column;
  }

  .cost-summary {
    text-align: left;
  }

  .action-buttons {
    justify-content: flex-start;
  }
}

@media (max-width: 600px) {
  .filter-form,
  .filter-form :deep(.el-form-item),
  .filter-form :deep(.el-select),
  .query-action :deep(.el-button) {
    width: 100%;
  }

  .finding-grid,
  .metadata-grid,
  .protected-grid {
    grid-template-columns: 1fr;
  }

  .action-buttons,
  .action-buttons :deep(.el-button) {
    width: 100%;
  }

  .report-card :deep(.el-descriptions__body) {
    overflow-x: auto;
  }
}
</style>
