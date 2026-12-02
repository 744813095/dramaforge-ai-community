<template>
  <section class="repair-queue">
    <header>
      <h3>待修镜头</h3>
      <el-button size="small" :loading="loading" @click="load">刷新</el-button>
    </header>

    <el-alert
      v-for="blocker in queue.episode_blockers"
      :key="blocker.code + blocker.detail"
      type="error"
      :closable="false"
      :title="blocker.detail || blocker.code"
      class="blocker"
    />
    <div v-if="queue.episode_blockers.length" class="blocker-actions">
      <el-button size="small" type="primary" @click="recompose">重新合成</el-button>
    </div>

    <el-empty v-if="!queue.shots.length && !queue.episode_blockers.length" description="这一集没有待修镜头" :image-size="72" />

    <article v-for="shot in queue.shots" :key="shot.storyboard_id" class="shot">
      <div class="shot-head">
        <strong>镜头 {{ shot.shot_number }}</strong>
        <el-tag size="small" type="danger">{{ shot.qc_detail?.code || shot.qc_status }}</el-tag>
      </div>
      <p class="reason">{{ shot.qc_detail?.message || "需要处理后再合成" }}</p>
      <el-input v-model="drafts[shot.storyboard_id]" type="textarea" :rows="2" />
      <div class="actions">
        <el-button size="small" @click="saveDialogue(shot)">保存台词</el-button>
        <el-button size="small" type="warning" plain @click="overrideShot(shot)">人工放行</el-button>
        <el-button size="small" type="primary" @click="recompose">重试合成</el-button>
      </div>
    </article>
  </section>
</template>

<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus'
import api from '../../api'
import { retryProductionRun, startStageRun } from '../../api/comicProduction'

const props = defineProps<{ episodeId: number }>()
const emit = defineEmits<{ changed: [] }>()

const loading = ref(false)
const drafts = reactive<Record<number, string>>({})
const queue = ref<{
  shots: Array<{ storyboard_id: number; shot_number: number; dialogue: string; qc_status: string; qc_detail?: { code?: string; message?: string } }>
  episode_blockers: Array<{ code: string; detail: string }>
  compose_run_id: string | null
  compose_run_status: string | null
}>({ shots: [], episode_blockers: [], compose_run_id: null, compose_run_status: null })

async function load() {
  loading.value = true
  try {
    const data = await api.get(`/comic/episodes/${props.episodeId}/repair-queue`)
    queue.value = data
    for (const shot of data.shots || []) drafts[shot.storyboard_id] = shot.dialogue || ''
  } finally {
    loading.value = false
  }
}

async function saveDialogue(shot: { storyboard_id: number }) {
  await api.patch(`/comic/storyboards/${shot.storyboard_id}`, { dialogue: drafts[shot.storyboard_id] || '' })
  await load()
  emit('changed')
}

async function overrideShot(shot: { storyboard_id: number }) {
  let note = ''
  try {
    const result = await ElMessageBox.prompt('写下放行原因', '人工放行', {
      inputValidator: (value) => {
        const text = (value || '').trim()
        if (!text || text.length > 200) return '请填写 1 到 200 字'
        return true
      },
    })
    note = result.value.trim()
  } catch {
    return
  }
  await api.post(`/comic/storyboards/${shot.storyboard_id}/qc-override`, { note })
  await load()
  emit('changed')
}

async function recompose() {
  const status = queue.value.compose_run_status
  if (queue.value.compose_run_id && status && ['failed', 'interrupted', 'partial'].includes(status)) {
    await retryProductionRun(queue.value.compose_run_id)
  } else {
    await startStageRun(props.episodeId, 'compose', { scope: 'all' })
  }
  emit('changed')
  await load()
}

watch(() => props.episodeId, () => load(), { immediate: true })
</script>

<style scoped>
.repair-queue { margin: 0 0 16px; padding: 14px; background: #fff; border: 1px solid #e4e7ed; border-radius: 12px; }
.repair-queue header { display: flex; justify-content: space-between; align-items: center; }
.repair-queue h3 { margin: 0; font-size: 15px; }
.blocker { margin-top: 10px; }
.blocker-actions { margin: 8px 0 12px; }
.shot { margin-top: 12px; padding-top: 12px; border-top: 1px solid #ebeef5; }
.shot-head { display: flex; gap: 8px; align-items: center; }
.reason { margin: 6px 0; color: #909399; font-size: 12px; }
.actions { display: flex; gap: 8px; margin-top: 8px; }
</style>
