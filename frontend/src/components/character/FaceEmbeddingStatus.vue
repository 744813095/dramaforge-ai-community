<template>
  <el-tooltip :content="tooltip" placement="top" :disabled="!tooltip">
    <el-tag :type="tagType" size="small" effect="light">{{ label }}</el-tag>
  </el-tooltip>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { FaceEmbeddingStatus } from '../../types/characterConsistency'

const props = defineProps<{ status: FaceEmbeddingStatus | null }>()

const anchorCount = computed(() => props.status?.anchors?.length ?? 0)
const faceStatus = computed(() => props.status?.face_anchor_status ?? 'none')

const isReady = computed(() => faceStatus.value === 'ready' && anchorCount.value > 0)
const isFailed = computed(() =>
  faceStatus.value === 'unavailable' ||
  (props.status?.anchors ?? []).some(a => a.status === 'extract_failed' || a.status === 'invalid'),
)

const tagType = computed<'success' | 'warning' | 'danger' | 'info'>(() => {
  if (isReady.value) return 'success'
  if (isFailed.value) return 'danger'
  if (faceStatus.value === 'partial_ready') return 'warning'
  if (faceStatus.value === 'pending') return 'warning'
  return 'info'
})

const label = computed(() => {
  if (isReady.value) return '✓ 人脸已锚定'
  if (isFailed.value) return '✗ 锚定失败'
  if (faceStatus.value === 'partial_ready') return '⏳ 部分就绪'
  if (faceStatus.value === 'pending') return '⏳ 待生成'
  return '— 未锚定'
})

const tooltip = computed(() => {
  if (!props.status) return ''
  const parts: string[] = [`状态: ${faceStatus.value}`, `锚点: ${anchorCount.value}`]
  if (props.status.model) parts.push(`模型: ${props.status.model}`)
  const failed = (props.status.anchors ?? []).find(
    a => a.status === 'extract_failed' || a.status === 'invalid',
  )
  if (failed) parts.push(`失败锚点: ${failed.status}`)
  return parts.join(' · ')
})
</script>
