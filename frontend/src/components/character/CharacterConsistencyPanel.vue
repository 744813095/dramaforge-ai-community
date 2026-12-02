<template>
  <div v-loading="loading">
    <!-- 顶部操作条 -->
    <div class="cc-toolbar">
      <div class="cc-stat">
        已定妆
        <strong>{{ lockedCount }}</strong>
        / {{ characters.length }} 个角色
      </div>
      <div class="cc-toolbar-actions">
        <el-button
          type="primary"
          size="small"
          :loading="batchGenerating"
          :disabled="unlockedCharacters.length === 0"
          @click="generateAllViews"
        >批量生成所有角色视图</el-button>
        <el-button size="small" :loading="loading" @click="loadAll">刷新</el-button>
      </div>
    </div>

    <!-- stale 警告条 -->
    <el-alert
      v-if="staleCharacters.length > 0"
      type="error"
      :closable="false"
      show-icon
      class="cc-alert"
      :title="`${staleCharacters.length} 个角色尚未就绪：` + staleNames"
    />

    <!-- 空态 -->
    <el-empty
      v-if="!loading && characters.length === 0"
      description="该项目暂无角色，请先在上方生成角色"
    />

    <!-- 角色卡片网格 -->
    <div v-else class="cc-grid">
      <CharacterSheetCard
        v-for="char in characters"
        :key="char.id"
        :character="char"
        @refresh="loadAll"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../../api'
import CharacterSheetCard from './CharacterSheetCard.vue'
import type { ConsistencyCharacter } from '../../types/characterConsistency'

const props = defineProps<{ projectId: number }>()

const loading = ref(false)
const batchGenerating = ref(false)
const characters = ref<ConsistencyCharacter[]>([])

const lockedCount = computed(
  () => characters.value.filter(c => c.sheet_phase === 'confirmed').length,
)
const unlockedCharacters = computed(
  () => characters.value.filter(c => c.sheet_phase !== 'confirmed'),
)
const staleCharacters = computed(() =>
  characters.value.filter(
    c => c.sheet_phase !== 'confirmed' || c.face_anchor_status !== 'ready',
  ),
)
const staleNames = computed(() => staleCharacters.value.map(c => c.name).join('、'))

function extractError(e: any): string {
  const status = e?.response?.status
  if (status === 401 || status === 403) return '请重新登录'
  if (status && status >= 500) return '后端错误，请稍后重试'
  const detail = e?.response?.data?.detail
  if (Array.isArray(detail)) {
    return detail.map((d: any) => `${(d.loc || []).join('.')}: ${d.msg}`).join('; ')
  }
  if (detail && typeof detail === 'object') return detail.message || JSON.stringify(detail)
  return detail || e?.message || '未知错误'
}

async function loadAll() {
  if (!props.projectId) return
  loading.value = true
  try {
    const list: any = await api.get(`/characters/project/${props.projectId}`)
    const base: ConsistencyCharacter[] = Array.isArray(list) ? list : []
    await Promise.all(
      base.map(async char => {
        const [views, embeddings, artifact] = await Promise.all([
          api.get(`/characters/${char.id}/views`).catch(() => null),
          api.get(`/characters/${char.id}/embeddings`).catch(() => null),
          api
            .get(`/artifacts/${char.id}/current`, { params: { kind: 'character_portrait' } })
            .catch(() => null),
        ])
        char._views = views as any
        char._embeddings = embeddings as any
        char._artifact = artifact as any
        char._busy = false
      }),
    )
    characters.value = base
  } catch (e: any) {
    ElMessage.error('加载角色一致性数据失败: ' + extractError(e))
  } finally {
    loading.value = false
  }
}

async function generateAllViews() {
  const targets = unlockedCharacters.value
  if (targets.length === 0) return
  try {
    await ElMessageBox.confirm(
      `将为 ${targets.length} 个未定妆角色生成三视图，消耗 provider 配额，是否继续？`,
      '批量生成角色视图',
      { confirmButtonText: '继续', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  batchGenerating.value = true
  let ok = 0
  const errors: string[] = []
  for (const char of targets) {
    try {
      await api.post(`/characters/${char.id}/views/generate`, {
        expected_sheet_revision: char._views?.sheet_revision ?? char.sheet_revision,
        expected_row_version: char._views?.sheet_row_version ?? char.sheet_row_version,
        retry_failed: false,
      })
      ok++
    } catch (e: any) {
      errors.push(`${char.name}: ${extractError(e)}`)
    }
  }
  batchGenerating.value = false
  if (ok > 0) ElMessage.success(`已提交 ${ok}/${targets.length} 个角色的三视图任务`)
  if (errors.length > 0) ElMessage.error('部分失败: ' + errors.join('；'))
  await loadAll()
}

watch(() => props.projectId, loadAll)
onMounted(loadAll)
</script>

<style scoped>
.cc-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.cc-stat {
  font-size: 14px;
  color: #606266;
}
.cc-stat strong {
  color: #67c23a;
  font-size: 16px;
}
.cc-toolbar-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.cc-alert {
  margin-bottom: 12px;
}
.cc-grid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 16px;
}
@media (max-width: 1199px) {
  .cc-grid {
    grid-template-columns: repeat(2, 1fr);
  }
}
@media (max-width: 768px) {
  .cc-grid {
    grid-template-columns: 1fr;
  }
  .cc-toolbar-actions {
    width: 100%;
  }
  .cc-toolbar-actions :deep(.el-button) {
    flex: 1 1 auto;
  }
}
</style>
