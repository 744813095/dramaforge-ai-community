<template>
  <div class="stage-row" :class="[`is-${stage.status}`, { selected }]" @click="$emit('select', stage.stage)">
    <div class="stage-index">{{ index }}</div>
    <div class="stage-copy">
      <strong>{{ title }}</strong>
      <span>{{ summary }}</span>
    </div>
    <el-tag size="small" :type="tagType">{{ statusLabel }}</el-tag>
    <div class="stage-actions"><slot /></div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { ComicStageState } from '../../types/comicProduction'
const props = defineProps<{ stage: ComicStageState; index: number; title: string; selected: boolean }>()
defineEmits<{ select: [stage: string] }>()
const statusLabel = computed(() => ({ succeeded: '已完成', running: '运行中', queued: '排队中', partial: '部分完成', stale: '已过期', failed: '失败', interrupted: '已中断', ready: '可执行', waiting: '等待前置' }[props.stage.status] || props.stage.status))
const tagType = computed(() => ({ succeeded: 'success', failed: 'danger', partial: 'warning', stale: 'warning', running: 'primary', queued: 'primary' }[props.stage.status] || 'info'))
const summary = computed(() => `${props.stage.completed_count}/${props.stage.total_count}${props.stage.missing_count ? ` · 缺失 ${props.stage.missing_count}` : ''}`)
</script>

<style scoped>
.stage-row{display:grid;grid-template-columns:32px minmax(90px,1fr) auto minmax(96px,auto);gap:9px;align-items:center;padding:13px;border:1px solid #e4e7ed;border-radius:10px;cursor:pointer;background:#fff}.stage-row.selected{border-color:#409eff;box-shadow:0 0 0 2px #409eff18}.stage-index{width:28px;height:28px;border-radius:8px;background:#ecf5ff;color:#409eff;display:grid;place-items:center;font-weight:700}.stage-copy{display:flex;flex-direction:column;gap:3px}.stage-copy span{font-size:12px;color:#909399}.stage-actions{display:flex;align-items:center;justify-content:flex-end;gap:7px;flex-wrap:wrap}.is-failed{background:#fef0f0}.is-partial{background:#fdf6ec}@media(max-width:620px){.stage-row{grid-template-columns:32px 1fr auto}.stage-actions{grid-column:2/-1;justify-content:flex-start}}
</style>
