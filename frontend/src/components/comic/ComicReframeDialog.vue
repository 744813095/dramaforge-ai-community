<template>
  <el-dialog :model-value="true" :title="`镜 ${shot.shot_number} · 局部取景`" width="min(880px, 95vw)" @close="$emit('close')">
    <div class="frames">
      <figure>
        <figcaption>{{ shot.video_url ? '原始动作视频' : '原始首帧' }}</figcaption>
        <video v-if="shot.video_url" ref="video" :src="shot.video_url" controls preload="auto"
               @loadeddata="draw" @seeked="draw" @timeupdate="draw" @play="animate" @pause="draw" />
        <img v-else ref="still" :src="shot.first_frame_image" alt="原始首帧" @load="draw" />
      </figure>
      <figure>
        <figcaption>成片取景</figcaption>
        <canvas ref="canvas" width="640" height="360" />
      </figure>
    </div>
    <el-form label-width="80px" size="small">
      <el-form-item label="放大倍率"><el-slider v-model="framing.zoom" :min="1" :max="3" :step="0.01" show-input /></el-form-item>
      <el-form-item label="水平中心"><el-slider v-model="framing.x" :min="0" :max="100" :step="0.1" show-input :disabled="framing.zoom === 1" /></el-form-item>
      <el-form-item label="垂直中心"><el-slider v-model="framing.y" :min="0" :max="100" :step="0.1" show-input :disabled="framing.zoom === 1" /></el-form-item>
    </el-form>
    <template #footer>
      <el-button @click="Object.assign(framing, { zoom: 1, x: 50, y: 50 })">重置原画</el-button>
      <el-button @click="$emit('close')">取消</el-button>
      <el-button type="primary" :loading="saving" @click="save">保存取景</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { reactive, ref, watch, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import api from '../../api'

const props = defineProps<{ episodeId: number; shot: any }>()
const emit = defineEmits(['close', 'saved'])
const existing = props.shot.motion?.reframe
const framing = reactive({ zoom: existing?.zoom ?? 1, x: (existing?.center_x ?? 0.5) * 100, y: (existing?.center_y ?? 0.5) * 100 })
const video = ref<HTMLVideoElement | null>(null)
const still = ref<HTMLImageElement | null>(null)
const canvas = ref<HTMLCanvasElement | null>(null)
const saving = ref(false)
let frameRequest = 0

function draw() {
  const source = video.value || still.value
  const target = canvas.value
  const context = target?.getContext('2d')
  if (!source || !target || !context) return
  const width = video.value?.videoWidth || still.value?.naturalWidth || 0
  const height = video.value?.videoHeight || still.value?.naturalHeight || 0
  if (!width || !height) return
  context.fillStyle = '#101114'
  context.fillRect(0, 0, target.width, target.height)
  if (framing.zoom === 1) {
    const scale = Math.min(target.width / width, target.height / height)
    const w = width * scale, h = height * scale
    context.drawImage(source, (target.width - w) / 2, (target.height - h) / 2, w, h)
    return
  }
  const aspect = target.width / target.height
  const w = Math.max(2, Math.floor(Math.min(width, height * aspect) / framing.zoom / 2) * 2)
  const h = Math.max(2, Math.floor(Math.min(height, width / aspect) / framing.zoom / 2) * 2)
  const x = Math.max(0, Math.min(width - w, width * framing.x / 100 - w / 2))
  const y = Math.max(0, Math.min(height - h, height * framing.y / 100 - h / 2))
  context.drawImage(source, x, y, w, h, 0, 0, target.width, target.height)
}
function animate() {
  cancelAnimationFrame(frameRequest)
  draw()
  if (video.value && !video.value.paused && !video.value.ended) frameRequest = requestAnimationFrame(animate)
}
watch(framing, draw)
onBeforeUnmount(() => cancelAnimationFrame(frameRequest))

async function save() {
  saving.value = true
  try {
    const reframe = framing.zoom === 1 ? null : { zoom: framing.zoom, center_x: framing.x / 100, center_y: framing.y / 100 }
    await api.put(`/comic/episodes/${props.episodeId}/shots/${props.shot.shot_number}/direction`, { reframe })
    emit('saved')
    emit('close')
  } catch (err: any) {
    ElMessage.error(err?.response?.data?.detail || err?.message || '取景保存失败')
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.frames { display:grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap:12px; margin-bottom:18px; }
figure { margin:0; }
figcaption { margin-bottom:5px; }
video, img, canvas { display:block; width:100%; aspect-ratio:16/9; object-fit:contain; background:#101114; }
@media (max-width: 600px) { .frames { grid-template-columns:1fr; } }
</style>
