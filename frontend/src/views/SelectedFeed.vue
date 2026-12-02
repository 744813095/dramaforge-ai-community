<template>
  <div class="selected-feed" v-loading="loading">
    <div class="feed-head">
      <div>
        <h2>精选视频流</h2>
        <p>{{ videos.length }} 条可发布竖屏样片</p>
      </div>
      <el-button @click="loadFeed" :loading="loading">
        <el-icon><RefreshRight /></el-icon>
        刷新
      </el-button>
    </div>

    <div v-if="videos.length" class="feed-layout">
      <section class="feed-stage" @scroll.passive="syncActive">
        <article v-for="(item, index) in videos" :key="item.video_url" class="feed-item">
          <video
            class="feed-video"
            :src="item.video_url"
            controls
            playsinline
            preload="metadata"
          />
          <div class="feed-shade" />
          <div class="feed-copy">
            <div class="feed-kicker">
              <el-tag size="small" :type="item.selected_ready ? 'success' : 'warning'">
                {{ item.selected_ready ? '精选级' : '待复核' }}
              </el-tag>
              <span>EP{{ item.episode_number }}</span>
            </div>
            <h3>{{ item.episode_title || item.project_title }}</h3>
            <div class="feed-meta">
              <span>{{ item.media?.width || '-' }}x{{ item.media?.height || '-' }}</span>
              <span>{{ formatDuration(item.media?.duration) }}</span>
              <span>{{ item.media?.fps || 0 }}fps</span>
              <span>{{ item.media?.has_audio ? '有音轨' : '无音轨' }}</span>
            </div>
          </div>
          <div class="feed-actions">
            <a class="rail-button" :href="item.video_url" target="_blank" aria-label="打开 MP4">
              <el-icon><VideoPlay /></el-icon>
            </a>
            <button class="rail-button" type="button" aria-label="质量分">
              <strong>{{ item.quality_average || '-' }}</strong>
            </button>
            <button class="rail-button" type="button" aria-label="连续性">
              <strong>{{ item.continuity_score || '-' }}</strong>
            </button>
          </div>
          <div class="feed-index">{{ index + 1 }}/{{ videos.length }}</div>
        </article>
      </section>

      <aside class="delivery-panel">
        <div class="panel-top">
          <span>当前样片</span>
          <strong>{{ activeVideo?.episode_title || activeVideo?.project_title }}</strong>
        </div>
        <div class="score-pair">
          <div>
            <span>质量</span>
            <strong>{{ activeVideo?.quality_average || '-' }}</strong>
          </div>
          <div>
            <span>连续性</span>
            <strong>{{ activeVideo?.continuity_score || '-' }}</strong>
          </div>
        </div>
        <div class="check-list">
          <span v-for="item in activeVideo?.passed || []" :key="item">{{ item }}</span>
        </div>
        <el-link v-if="activeVideo?.video_url" :href="activeVideo.video_url" target="_blank" type="primary">
          下载 MP4
        </el-link>
      </aside>
    </div>

    <el-empty v-else description="暂无精选样片" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import api from '../api'

const loading = ref(false)
const dashboard = ref<any>({})
const activeIndex = ref(0)

const videos = computed<any[]>(() => dashboard.value.sample_videos || [])
const activeVideo = computed(() => videos.value[activeIndex.value] || videos.value[0])

function formatDuration(value: number) {
  if (!value) return '-'
  return `${Math.round(value)}s`
}

function syncActive(event: Event) {
  const el = event.currentTarget as HTMLElement
  const itemHeight = el.clientHeight || 1
  activeIndex.value = Math.min(videos.value.length - 1, Math.max(0, Math.round(el.scrollTop / itemHeight)))
}

async function loadFeed() {
  loading.value = true
  try {
    dashboard.value = await api.get('/release/dashboard')
    activeIndex.value = 0
  } finally {
    loading.value = false
  }
}

onMounted(loadFeed)
</script>

<style scoped>
.selected-feed {
  min-width: 0;
  color: #f8fafc;
}

.feed-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 16px;
  color: #1f2937;
}

.feed-head h2 {
  margin: 0;
  font-size: 24px;
}

.feed-head p {
  margin: 6px 0 0;
  color: #667085;
  font-size: 14px;
}

.feed-layout {
  display: grid;
  grid-template-columns: minmax(320px, 430px) minmax(260px, 1fr);
  gap: 20px;
  min-height: calc(100vh - 128px);
}

.feed-stage {
  height: calc(100vh - 128px);
  min-height: 620px;
  overflow-y: auto;
  scroll-snap-type: y mandatory;
  border-radius: 8px;
  background: #050505;
}

.feed-item {
  position: relative;
  height: 100%;
  min-height: 100%;
  scroll-snap-align: start;
  overflow: hidden;
  background: #050505;
}

.feed-video {
  position: absolute;
  inset: 0;
  display: block;
  width: 100%;
  height: 100%;
  min-height: 0;
  object-fit: cover;
  background: #050505;
}

.feed-shade {
  position: absolute;
  inset: 0;
  pointer-events: none;
  background:
    linear-gradient(180deg, rgba(0, 0, 0, 0.18), transparent 35%),
    linear-gradient(0deg, rgba(0, 0, 0, 0.78), transparent 48%);
}

.feed-copy {
  position: absolute;
  right: 86px;
  bottom: 24px;
  left: 20px;
  display: grid;
  gap: 10px;
}

.feed-kicker,
.feed-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.feed-kicker span,
.feed-meta span {
  color: rgba(255, 255, 255, 0.86);
  font-size: 12px;
}

.feed-copy h3 {
  margin: 0;
  font-size: 22px;
  line-height: 1.25;
  letter-spacing: 0;
}

.feed-meta span {
  border: 1px solid rgba(255, 255, 255, 0.22);
  border-radius: 6px;
  padding: 4px 8px;
  background: rgba(15, 23, 42, 0.62);
}

.feed-actions {
  position: absolute;
  right: 18px;
  bottom: 116px;
  display: grid;
  gap: 12px;
}

.rail-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 46px;
  height: 46px;
  border: 1px solid rgba(255, 255, 255, 0.22);
  border-radius: 50%;
  color: #fff;
  background: rgba(15, 23, 42, 0.72);
  text-decoration: none;
  cursor: pointer;
}

.rail-button strong {
  font-size: 15px;
}

.feed-index {
  position: absolute;
  top: 18px;
  right: 18px;
  border-radius: 999px;
  padding: 5px 10px;
  color: rgba(255, 255, 255, 0.88);
  background: rgba(15, 23, 42, 0.66);
  font-size: 12px;
}

.delivery-panel {
  display: grid;
  align-content: start;
  gap: 18px;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 20px;
  color: #1f2937;
  background: #fff;
}

.panel-top {
  display: grid;
  gap: 6px;
}

.panel-top span,
.score-pair span {
  color: #667085;
  font-size: 13px;
}

.panel-top strong {
  font-size: 22px;
}

.score-pair {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.score-pair > div {
  display: grid;
  gap: 4px;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 14px;
  background: #f8fafc;
}

.score-pair strong {
  font-size: 30px;
}

.check-list {
  display: grid;
  gap: 8px;
}

.check-list span {
  border-radius: 6px;
  padding: 8px 10px;
  color: #067647;
  background: #ecfdf3;
  font-size: 13px;
  line-height: 1.45;
}

@media (max-width: 900px) {
  .feed-layout {
    grid-template-columns: 1fr;
  }

  .delivery-panel {
    display: none;
  }
}

@media (max-width: 720px) {
  .feed-head {
    align-items: stretch;
    flex-direction: column;
    padding: 0 0 0;
  }

  .feed-head h2 {
    font-size: 22px;
  }

  .feed-head .el-button {
    width: 100%;
    margin-left: 0;
  }

  .feed-stage {
    height: calc(100vh - 196px);
    min-height: 560px;
  }

  .feed-copy {
    right: 74px;
    bottom: 22px;
    left: 16px;
  }

  .feed-copy h3 {
    font-size: 20px;
  }

  .feed-actions {
    right: 14px;
    bottom: 104px;
  }
}
</style>
