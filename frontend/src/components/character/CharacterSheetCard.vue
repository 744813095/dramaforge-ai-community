<template>
  <el-card shadow="hover" class="sheet-card" v-loading="character._busy">
    <!-- 顶部：角色名 + 类型 + lock 徽章 -->
    <div class="card-head">
      <div class="head-left">
        <span class="char-name">{{ character.name }}</span>
        <el-tag size="small" :type="roleTagType">{{ roleLabel }}</el-tag>
      </div>
      <el-tag v-if="isLocked" type="success" size="small" effect="dark">
        🔒 已定妆 · rev{{ sheetRevision }}
      </el-tag>
      <el-tag v-else type="info" size="small">未定妆</el-tag>
    </div>
    <div v-if="isLocked && character.sheet_locked_at" class="lock-time">
      锁定于 {{ formatTime(character.sheet_locked_at) }}
    </div>

    <!-- 人脸 embedding 状态 -->
    <div class="emb-row">
      <FaceEmbeddingStatus :status="character._embeddings || null" />
      <el-tag size="small" effect="plain" :type="phaseTagType">{{ phaseLabel }}</el-tag>
    </div>

    <!-- 三视图缩略图 -->
    <div class="views-scroll">
      <div v-for="vt in viewOrder" :key="vt" class="view-cell">
        <div class="view-title">{{ viewLabels[vt] }}</div>
        <div class="thumb" @click="preview(displayView(vt))">
          <img
            v-if="thumbUrl(vt)"
            :src="thumbUrl(vt)"
            :alt="viewLabels[vt]"
          />
          <el-icon v-else :size="22" color="#c0c4cc"><Picture /></el-icon>
        </div>
        <el-tag :type="stateTagType(displayView(vt)?.state)" size="small" class="state-chip">
          {{ stateLabel(displayView(vt)?.state) }}
        </el-tag>
        <div v-if="isCandidate(vt)" class="view-actions">
          <el-button
            size="small"
            type="success"
            :loading="acting === vt + ':accept'"
            @click="onAccept(vt)"
          >采纳</el-button>
          <el-button
            size="small"
            type="danger"
            plain
            :loading="acting === vt + ':reject'"
            @click="onReject(vt)"
          >拒绝</el-button>
        </div>
      </div>
    </div>

    <!-- 底部操作条 -->
    <div class="card-actions">
      <el-button
        v-if="!isLocked"
        size="small"
        type="primary"
        :loading="acting === 'generate'"
        @click="onGenerateViews"
      >生成三视图</el-button>
      <el-button
        size="small"
        :loading="acting === 'embeddings'"
        @click="onRegenEmbeddings"
      >重新计算 embedding</el-button>
      <el-button
        v-if="!isLocked"
        size="small"
        type="warning"
        plain
        :loading="acting === 'lock'"
        @click="onLock"
      >锁定定妆</el-button>
      <el-button
        v-else
        size="small"
        plain
        :loading="acting === 'unlock'"
        @click="onUnlock"
      >解锁</el-button>
      <el-button size="small" text type="primary" @click="openHistory">查看历史</el-button>
    </div>

    <!-- 历史对话框 -->
    <el-dialog v-model="historyVisible" title="画像历史" class="cc-dialog" @open="loadHistory">
      <el-table v-if="history.length" :data="history" size="small" style="width: 100%">
        <el-table-column prop="id" label="Artifact" min-width="140" show-overflow-tooltip />
        <el-table-column prop="kind" label="类型" width="130" />
        <el-table-column prop="status" label="状态" width="100" />
        <el-table-column prop="refs_count" label="引用" width="70" />
        <el-table-column label="生成时间" min-width="160">
          <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
        </el-table-column>
      </el-table>
      <el-empty v-else description="暂无历史记录" />
    </el-dialog>

    <!-- 图片预览 -->
    <el-dialog v-model="previewVisible" class="cc-dialog" :show-close="true">
      <img v-if="previewUrl" :src="previewUrl" class="preview-img" />
    </el-dialog>
  </el-card>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Picture } from '@element-plus/icons-vue'
import api from '../../api'
import FaceEmbeddingStatus from './FaceEmbeddingStatus.vue'
import type {
  ConsistencyCharacter,
  CharacterView,
  ViewType,
  ViewState,
  ArtifactSummary,
} from '../../types/characterConsistency'

const props = defineProps<{ character: ConsistencyCharacter }>()
const emit = defineEmits<{ (e: 'refresh'): void }>()

const acting = ref('')
const historyVisible = ref(false)
const history = ref<ArtifactSummary[]>([])
const previewVisible = ref(false)
const previewUrl = ref('')

const viewOrder: ViewType[] = ['front', 'side', 'back', 'face45']
const viewLabels: Record<ViewType, string> = {
  front: '正面',
  side: '侧面',
  back: '背面',
  face45: '45°',
}

const isLocked = computed(() => props.character.sheet_phase === 'confirmed')
const sheetRevision = computed(
  () => props.character._views?.sheet_revision ?? props.character.sheet_revision,
)
const sheetRowVersion = computed(
  () => props.character._views?.sheet_row_version ?? props.character.sheet_row_version,
)

const roleLabel = computed(() => {
  const map: Record<string, string> = {
    protagonist: '主角',
    antagonist: '反派',
    supporting: '配角',
    minor: '次要',
  }
  return map[props.character.role_type || ''] || props.character.role_type || '角色'
})
const roleTagType = computed<'success' | 'danger' | 'info'>(() => {
  if (props.character.role_type === 'protagonist') return 'success'
  if (props.character.role_type === 'antagonist') return 'danger'
  return 'info'
})

const phaseLabel = computed(() => {
  const map: Record<string, string> = {
    none: '未开始',
    queued: '排队中',
    generating: '生成中',
    pending_confirm: '待确认',
    confirmed: '已确认',
    failed: '失败',
  }
  return map[props.character.sheet_phase] || props.character.sheet_phase
})
const phaseTagType = computed<'success' | 'warning' | 'danger' | 'info'>(() => {
  const p = props.character.sheet_phase
  if (p === 'confirmed') return 'success'
  if (p === 'failed') return 'danger'
  if (p === 'generating' || p === 'queued' || p === 'pending_confirm') return 'warning'
  return 'info'
})

function slot(vt: ViewType) {
  return props.character._views?.views?.[vt]
}
function displayView(vt: ViewType): CharacterView | null {
  const s = slot(vt)
  return s?.candidate || s?.current || null
}
function isCandidate(vt: ViewType): boolean {
  return displayView(vt)?.state === 'candidate'
}
function safeUrl(u: string | null | undefined): string {
  // 仅允许站内相对路径，禁止外链 / data URI
  return u && u.startsWith('/') ? u : ''
}
function thumbUrl(vt: ViewType): string {
  const v = displayView(vt)
  return safeUrl(v?.thumbnail_url) || safeUrl(v?.url)
}
function preview(v: CharacterView | null) {
  const u = safeUrl(v?.url) || safeUrl(v?.thumbnail_url)
  if (!u) return
  previewUrl.value = u
  previewVisible.value = true
}

function stateLabel(state?: ViewState): string {
  const map: Record<string, string> = {
    candidate: '待确认',
    accepted: '已采纳',
    historical: '历史',
    rejected: '已拒绝',
    stale_dependency: '待更新',
    failed: '失败',
  }
  return state ? map[state] || state : '无'
}
function stateTagType(state?: ViewState): 'success' | 'warning' | 'danger' | 'info' {
  if (state === 'accepted') return 'success'
  if (state === 'candidate' || state === 'stale_dependency') return 'warning'
  if (state === 'rejected' || state === 'failed') return 'danger'
  return 'info'
}

function formatTime(t: string | null): string {
  if (!t) return '—'
  const d = new Date(t)
  return isNaN(d.getTime()) ? t : d.toLocaleString()
}

function casBody() {
  return {
    expected_sheet_revision: sheetRevision.value,
    expected_row_version: sheetRowVersion.value,
  }
}

async function onGenerateViews() {
  try {
    await ElMessageBox.confirm('生成将消耗 provider 配额，是否继续？', '生成三视图', {
      confirmButtonText: '继续',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  acting.value = 'generate'
  try {
    await api.post(`/characters/${props.character.id}/views/generate`, {
      ...casBody(),
      retry_failed: false,
    })
    ElMessage.success('已提交三视图生成任务')
    emit('refresh')
  } catch (e: any) {
    ElMessage.error('生成三视图失败: ' + extractError(e))
  } finally {
    acting.value = ''
  }
}

async function onAccept(vt: ViewType) {
  const view = displayView(vt)
  if (!view) return
  acting.value = vt + ':accept'
  try {
    await api.post(`/characters/${props.character.id}/views/${view.id}/accept`, {
      ...casBody(),
      expected_view_row_version: view.row_version,
    })
    ElMessage.success(`${viewLabels[vt]} 已采纳`)
    emit('refresh')
  } catch (e: any) {
    ElMessage.error('采纳失败: ' + extractError(e))
  } finally {
    acting.value = ''
  }
}

async function onReject(vt: ViewType) {
  const view = displayView(vt)
  if (!view) return
  let reason = ''
  try {
    const res = await ElMessageBox.prompt('请填写拒绝原因（将重新生成该视图）', '拒绝视图', {
      confirmButtonText: '拒绝并重生',
      cancelButtonText: '取消',
      inputValidator: (v: string) => (v && v.trim() ? true : '原因不能为空'),
    })
    reason = res.value.trim()
  } catch {
    return
  }
  acting.value = vt + ':reject'
  try {
    await api.post(`/characters/${props.character.id}/views/${view.id}/reject`, {
      ...casBody(),
      expected_view_row_version: view.row_version,
      reason,
    })
    ElMessage.success(`${viewLabels[vt]} 已拒绝，重新生成中`)
    emit('refresh')
  } catch (e: any) {
    ElMessage.error('拒绝失败: ' + extractError(e))
  } finally {
    acting.value = ''
  }
}

async function onRegenEmbeddings() {
  acting.value = 'embeddings'
  try {
    await api.post(`/characters/${props.character.id}/embeddings/regenerate`, casBody())
    ElMessage.success('已提交 embedding 重算任务')
    emit('refresh')
  } catch (e: any) {
    ElMessage.error('重算 embedding 失败: ' + extractError(e))
  } finally {
    acting.value = ''
  }
}

async function onLock() {
  try {
    await ElMessageBox.confirm('锁定后三视图将定妆，下游生成以此为准。是否锁定？', '锁定定妆', {
      confirmButtonText: '锁定',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  acting.value = 'lock'
  try {
    await api.post(`/characters/${props.character.id}/lock`, casBody())
    ElMessage.success('已提交锁定任务')
    emit('refresh')
  } catch (e: any) {
    ElMessage.error('锁定失败: ' + extractError(e))
  } finally {
    acting.value = ''
  }
}

async function onUnlock() {
  try {
    await ElMessageBox.confirm('解锁会使已定妆内容失效，下游产物将标记为过期。是否解锁？', '解锁', {
      confirmButtonText: '解锁',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  acting.value = 'unlock'
  try {
    const res: any = await api.post(`/characters/${props.character.id}/unlock`, casBody())
    ElMessage.success(`已解锁，${res.stale_artifact_count ?? 0} 个产物标记过期`)
    emit('refresh')
  } catch (e: any) {
    ElMessage.error('解锁失败: ' + extractError(e))
  } finally {
    acting.value = ''
  }
}

function openHistory() {
  historyVisible.value = true
}
async function loadHistory() {
  history.value = []
  try {
    const res: any = await api.get(`/artifacts/${props.character.id}/history`, {
      params: { kind: 'character_portrait' },
    })
    history.value = Array.isArray(res) ? res : []
  } catch (e: any) {
    ElMessage.error('加载历史失败: ' + extractError(e))
  }
}

function extractError(e: any): string {
  const status = e?.response?.status
  if (status === 401 || status === 403) return '请重新登录'
  if (status && status >= 500) return '后端错误，请稍后重试'
  const detail = e?.response?.data?.detail
  if (Array.isArray(detail)) {
    return detail
      .map((d: any) => `${(d.loc || []).join('.')}: ${d.msg}`)
      .join('; ')
  }
  if (detail && typeof detail === 'object') return detail.message || JSON.stringify(detail)
  return detail || e?.message || '未知错误'
}
</script>

<style scoped>
.sheet-card {
  font-size: 13px;
}
.card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.head-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.char-name {
  font-weight: 600;
  font-size: 15px;
}
.lock-time {
  font-size: 12px;
  color: #909399;
  margin-top: 4px;
}
.emb-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin: 10px 0;
  flex-wrap: wrap;
}
.views-scroll {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
}
.view-cell {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
}
.view-title {
  font-size: 12px;
  color: #606266;
}
.thumb {
  width: 100%;
  aspect-ratio: 3 / 4;
  background: #f5f7fa;
  border-radius: 6px;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  cursor: pointer;
}
.thumb img {
  width: 100%;
  height: 100%;
  object-fit: contain;
}
.state-chip {
  width: 100%;
  text-align: center;
}
.view-actions {
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
  justify-content: center;
}
.view-actions :deep(.el-button) {
  margin-left: 0;
}
.card-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 12px;
}
.card-actions :deep(.el-button) {
  margin-left: 0;
}
.preview-img {
  width: 100%;
  max-height: 80vh;
  object-fit: contain;
}

@media (max-width: 768px) {
  .views-scroll {
    display: flex;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    grid-template-columns: none;
  }
  .view-cell {
    flex: 0 0 80vw;
  }
  .card-actions :deep(.el-button) {
    flex: 1 1 100%;
  }
  .cc-dialog {
    width: 90vw !important;
  }
}
</style>
