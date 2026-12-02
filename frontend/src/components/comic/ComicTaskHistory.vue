<template>
  <details class="task-history" @toggle="onToggle">
    <summary>本集一键制片记录</summary>
    <p v-if="loadError">{{ loadError }} <button @click="load">重新加载</button></p>
    <p v-else-if="loading && !tasks.length">正在读取记录…</p>
    <p v-else-if="!tasks.length">本集暂无一键任务。</p>
    <details v-if="receipts?.events?.length" class="history-item">
      <summary>横屏动作视频回执 · 确认受理 {{ receipts.accepted }} 次 · 复用 {{ receipts.reuses }} 次 · 续查 {{ receipts.resumptions }} 次</summary>
      <p v-if="receipts.legacy_receipts">其中 {{ receipts.legacy_receipts }} 次受理由旧任务号证实，原始受理时间未留存。</p>
      <p v-if="receipts.priced">供应商已报金额 {{ receipts.priced }}/{{ receipts.accepted }} 笔：
        <span v-for="(amount, currency) in receipts.reported_costs" :key="currency"> {{ amount }} {{ currency }} </span>
      </p>
      <p v-else>供应商尚未回报可核对的金额。</p>
      <ul><li v-for="(event, index) in receipts.events" :key="index">
        {{ date(event.recorded_at) }} · 镜 {{ event.shot_number }} · {{ receiptNames[event.kind] || event.kind }}
        <span v-if="event.provider || event.model"> · {{ [event.provider, event.model].filter(Boolean).join(' / ') }}</span>
        <span v-if="event.config_id != null"> · 配置 {{ event.config_id }}</span>
        <span v-if="event.provider_task_id"> · 供应商任务 {{ event.provider_task_id }}</span>
        <span v-if="event.run_id"> · 平台任务 {{ event.run_id }}</span>
      </li></ul>
    </details>
    <details v-for="task in tasks" :key="task.task_id" class="history-item">
      <summary>{{ date(task.created_at) }} · {{ depthNames[task.depth] || task.depth }} · {{ states[task.status] || task.status }}（{{ task.progress }}%）</summary>
      <p>任务 {{ task.task_id }}</p>
      <p>创建 {{ date(task.created_at) }}<span v-if="task.started_at"> · 开始 {{ date(task.started_at) }}</span>
        · {{ task.finished_at ? '结束 ' + date(task.finished_at) : '最后更新 ' + date(task.updated_at) }}</p>
      <p v-if="task.error || task.message">{{ task.error || task.message }}</p>
      <p v-if="task.storyboard_progress">分镜 {{ task.storyboard_progress.completed_segments }}/{{ task.storyboard_progress.total_segments }} 段，已规划 {{ task.storyboard_progress.planned_shots }} 镜。</p>
      <p v-if="task.storyboard_progress?.model_requests != null">分镜模型请求 {{ task.storyboard_progress.model_requests }} 次，其中定点修稿 {{ task.storyboard_progress.repair_requests || 0 }} 次。</p>
      <a v-if="task.version_url" :href="task.version_url" :download="`分集-${episodeId}-${task.task_id}.mp4`">下载此任务成片</a>
      <p v-else-if="task.status === 'done' && ['compose','full'].includes(task.depth)">此任务没有留存可核实的独立版本。</p>
      <ul v-if="task.items?.length">
        <li v-for="item in task.items" :key="item.shot_number">
          镜 {{ item.shot_number }} · {{ item.message || item.status }}
          <span v-if="item.submissions != null"> · 已提交 {{ item.submissions }} 次</span>
          <span v-if="item.retry_at"> · 可续跑时间 {{ new Date(item.retry_at * 1000).toLocaleString() }}</span>
          <span v-if="item.wait_deadline"> · 等待截止 {{ new Date(item.wait_deadline * 1000).toLocaleString() }}</span>
          <ul v-if="item.errors?.length"><li v-for="(reason, index) in item.errors" :key="index">
            第 {{ reason.attempt }} 次检查 · {{ reason.error }}
          </li></ul>
        </li>
      </ul>
    </details>
  </details>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import api from '../../api'

const props = defineProps<{ episodeId: number, taskStatus: string }>()
const opened = ref(false)
const loading = ref(false)
const loadError = ref('')
const tasks = ref<any[]>([])
const receipts = ref<any>(null)
let generation = 0
const depthNames: Record<string, string> = { prep: '拆分镜', images: '生成首帧', compose: '合成', full: '一键制片' }
const states: Record<string, string> = { pending: '排队中', running: '运行中', done: '完成', failed: '失败' }
const receiptNames: Record<string, string> = { accepted: '供应商受理', direct: '供应商直接返回成片', resumed: '续查原回执',
  completed: '成片已落盘', failed: '供应商报告生成失败', reused: '复用已有素材', recovered: '恢复已落盘素材' }

function date(stamp: string) {
  return new Date(stamp).toLocaleString()
}

function onToggle(event: Event) {
  opened.value = (event.target as HTMLDetailsElement).open
}

async function load() {
  const request = ++generation
  loadError.value = ''
  if (!opened.value) return
  loading.value = true
  try {
    const response: any = await api.get(`/comic/episodes/${props.episodeId}/task-history`)
    if (request === generation) {
      tasks.value = response.tasks || []
      receipts.value = response.video_receipts || null
    }
  } catch {
    if (request === generation) loadError.value = '制片记录加载失败'
  } finally {
    if (request === generation) loading.value = false
  }
}

watch(() => [opened.value, props.episodeId, props.taskStatus], load)
</script>

<style scoped>
.task-history { margin: 12px 0; font-size: 13px; overflow-wrap: anywhere; }
.task-history summary { cursor: pointer; }
.history-item { padding: 8px 0 8px 12px; border-bottom: 1px solid var(--el-border-color-lighter); }
.history-item p { margin: 6px 0; }
</style>
