<template>
  <div v-loading="loading">
    <div style="display: flex; align-items: center; gap: 12px; margin-bottom: 20px">
      <el-button text @click="$router.back()"><el-icon><ArrowLeft /></el-icon> 返回</el-button>
      <h2 style="margin: 0">📝 剧本工作台</h2>
      <el-tag>{{ project.title }}</el-tag>
    </div>

    <el-row :gutter="20">
      <!-- 左侧：分集列表 -->
      <el-col :span="6">
        <el-card>
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>分集列表</span>
              <el-button size="small" type="primary" plain @click="openBatchDialog">
                批量生成
              </el-button>
            </div>
          </template>

          <!-- 批量进度条 -->
          <div v-if="batchTask" style="margin-bottom: 12px; padding: 8px; background: #f5f7fa; border-radius: 4px">
            <div style="display: flex; justify-content: space-between; font-size: 12px; color: #666; margin-bottom: 4px">
              <span>{{ batchTask.current }}</span>
              <span>{{ batchTask.done }}/{{ batchTask.total }}</span>
            </div>
            <el-progress
              :percentage="batchTask.total > 0 ? Math.round(batchTask.done / batchTask.total * 100) : 0"
              :status="batchTask.status === 'failed' ? 'exception' : batchTask.status === 'done' ? 'success' : undefined"
              :stroke-width="10"
            />
            <div v-if="batchTask.error" style="font-size: 12px; color: #f56c6c; margin-top: 4px">{{ batchTask.error }}</div>
          </div>

          <!-- 分集列表 -->
          <div style="max-height: 600px; overflow-y: auto; display: grid; grid-template-columns: repeat(4, 1fr); gap: 4px">
          <div v-for="ep in allEpisodes" :key="ep.episode_number"
            style="padding: 6px 8px; cursor: pointer; border-radius: 4px; text-align: center"
            :style="{ background: currentEpisode?.episode_number === ep.episode_number ? '#ecf5ff' : (ep.has_script ? '#f0f9eb' : '#fafafa') }"
            @click="selectEpisode(ep)">
            <div style="font-size: 12px; font-weight: 500">第{{ ep.episode_number }}集</div>
            <el-tag size="small" :type="epStatusType(ep.status)" style="margin: 2px 0">{{ epStatusLabel(ep.status) }}</el-tag>
            <!-- 进度条：每集都显示 -->
            <div>
              <template v-if="singleTasks[ep.episode_number]">
                <el-progress
                  :percentage="singleTasks[ep.episode_number].status === 'done' ? 100 : (singleTasks[ep.episode_number].done > 0 ? 70 : 30)"
                  :status="singleTasks[ep.episode_number].status === 'failed' ? 'exception' : singleTasks[ep.episode_number].status === 'done' ? 'success' : undefined"
                  :stroke-width="3"
                  :show-text="false"
                />
              </template>
              <template v-else-if="ep.has_script">
                <el-progress :percentage="100" status="success" :stroke-width="3" :show-text="false" />
              </template>
              <template v-else>
                <el-progress :percentage="0" :stroke-width="3" :show-text="false" />
              </template>
            </div>
          </div>
          </div>
        </el-card>
      </el-col>

      <!-- 右侧：剧本内容 -->
      <el-col :span="18">
        <el-card v-if="currentEpisode">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>第 {{ currentEpisode.episode_number }} 集 — {{ currentEpisode.title || '未命名' }}</span>
              <div style="display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end">
                <el-button size="small" @click="reviewEpisode" :loading="reviewing" plain
                  :disabled="!currentEpisode.script_content">
                  质量自检
                </el-button>
                <el-button size="small" @click="polishEpisode" :loading="polishing" plain
                  :disabled="!currentEpisode.script_content">
                  爆款润色
                </el-button>
                <el-button size="small" @click="checkRelease" :loading="checkingRelease" plain
                  :disabled="!currentEpisode.script_content">
                  发布检查
                </el-button>
                <el-button size="small" type="warning" plain @click="showIPScan = true">
                  IP 安全扫描
                </el-button>
                <el-button size="small" type="warning" plain @click="exportProject" :loading="exportingProject">
                  导出全集
                </el-button>
              </div>
            </div>
          </template>

          <ScriptProductionConsole
            v-if="productionState"
            :state="productionState"
            :selected-stage="selectedProductionStage"
            @select-stage="selectedProductionStage = $event"
            @run-stage="runProductionStage"
            @autopilot="runAutopilot"
          />

          <!-- 大纲 -->
          <div v-if="currentEpisode.outline" style="margin-bottom: 16px">
            <h4 style="margin: 0 0 8px">📋 分集大纲</h4>
            <div style="background: #f9f9f9; padding: 12px; border-radius: 4px; white-space: pre-wrap; font-size: 14px">
              {{ currentEpisode.outline }}
            </div>
          </div>

          <!-- 剧本 -->
          <div v-if="currentEpisode.script_content">
            <h4 style="margin: 0 0 8px">📜 剧本内容</h4>
            <div style="background: #1a1a2e; color: #e0e0e0; padding: 16px; border-radius: 4px; white-space: pre-wrap; font-size: 13px; line-height: 1.8; max-height: 500px; overflow-y: auto">
              {{ currentEpisode.script_content }}
            </div>
          </div>

          <!-- 分镜与视频 -->
          <div v-if="currentEpisode.script_content" style="margin-top: 16px; border-top: 1px solid #eee; padding-top: 16px">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; gap: 8px; flex-wrap: wrap">
              <h4 style="margin: 0">🎬 分镜 / 视频</h4>
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                <el-select v-model="agnesStyle" size="small" style="width: 150px">
                  <el-option label="写实电影质感" value="写实电影质感" />
                  <el-option label="国漫彩漫风格" value="国漫彩漫风格, 鲜明色彩, 干净线条, 电影感光影" />
                  <el-option label="日式漫画风格" value="日式漫画风格, 精细线稿, 网点阴影" />
                  <el-option label="写实广告片" value="写实广告片质感, 干净布光, 产品高光" />
                </el-select>
                <el-select v-model="agnesAspect" size="small" style="width: 100px">
                  <el-option label="竖屏 9:16" value="9:16" />
                  <el-option label="横屏 16:9" value="16:9" />
                  <el-option label="方形 1:1" value="1:1" />
                </el-select>
                <el-button size="small" type="success" plain @click="batchBuildAgnesPrompts"
                  :loading="agnesBatchLoading">
                  <el-icon><MagicStick /></el-icon>
                  批量 Agnes 提示词
                </el-button>
                <span style="font-size: 12px; color: #909399">单镜可在下方卡片重试</span>
              </div>
            </div>

            <!-- 分镜列表 -->
            <div v-if="storyboards.length > 0" style="display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px">
              <el-card v-for="sb in storyboards" :key="sb.id" shadow="hover" style="font-size: 13px">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px">
                  <el-tag size="small">{{ sb.shot_type || '中景' }}</el-tag>
                  <span style="font-size: 11px; color: #999">镜头 {{ sb.shot_number }} · {{ sb.duration }}s</span>
                </div>
                <div style="min-height: 40px; margin-bottom: 8px; font-size: 12px; color: #666; line-height: 1.5">
                  {{ sb.description || sb.action || sb.dialogue || '—' }}
                </div>
                <div v-if="sb.dialogue" style="font-size: 12px; color: #409eff; margin-bottom: 8px; font-style: italic">
                  "{{ sb.dialogue }}"
                </div>
                <!-- 分镜首尾帧 -->
                <div v-if="sb.first_frame_image || sb.last_frame_image" style="margin-bottom: 8px">
                  <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 6px">
                    <div v-if="sb.first_frame_image">
                      <div style="font-size: 11px; color: #999; margin-bottom: 4px">首帧</div>
                      <img :src="sb.first_frame_image" style="width: 100%; border-radius: 4px; max-height: 100px; object-fit: cover" />
                    </div>
                    <div v-if="sb.last_frame_image">
                      <div style="font-size: 11px; color: #999; margin-bottom: 4px">尾帧</div>
                      <img :src="sb.last_frame_image" style="width: 100%; border-radius: 4px; max-height: 100px; object-fit: cover" />
                    </div>
                  </div>
                </div>
                <!-- 视频状态 -->
                <div style="display: flex; justify-content: space-between; align-items: center; gap: 6px">
                  <el-tag size="small" :type="videoStatusType(sb)">{{ videoStatusLabel(sb) }}</el-tag>
                  <div style="display: flex; gap: 4px; flex-wrap: wrap">
                    <el-button size="small" plain @click="generateSingleFrames(sb)"
                      :loading="sb._generatingFrames">
                      {{ sb.first_frame_image ? '重出图' : '出分镜图' }}
                    </el-button>
                    <el-button size="small" type="success" plain @click="buildAgnesPrompt(sb)"
                      :loading="agnesLoading">
                      Agnes词
                    </el-button>
                    <el-button v-if="sb.video_candidate_url" size="small" type="warning" plain
                      @click="acceptVideoCandidate(sb)" :loading="sb._acceptingCandidate"
                      :disabled="sb.status === 'video_pending'">
                      仍然采用
                    </el-button>
                    <el-button size="small" type="primary" plain @click="generateSingleVideo(sb)"
                      :loading="sb._generating"
                      :disabled="!sb.first_frame_image || !sb.video_prompt || sb.status === 'video_pending'">
                      {{ videoGenerateLabel(sb) }}
                    </el-button>
                  </div>
                </div>
                <!-- 持久化失败原因 -->
                <div v-if="sb.video_failure" style="margin-top: 8px; padding: 8px; background: #fef0f0; border: 1px solid #fde2e2; border-radius: 4px; color: #c45656; font-size: 11px; line-height: 1.6">
                  <div>{{ sb.video_failure.message || '视频生成失败' }}</div>
                  <ul v-if="videoFailureReasons(sb).length" style="margin: 4px 0 0; padding-left: 18px">
                    <li v-for="reason in videoFailureReasons(sb)" :key="reason">{{ reason }}</li>
                  </ul>
                </div>
                <!-- 视频生成进度详情 -->
                <div v-if="sb._videoProgress" style="margin-top: 6px; padding: 6px 8px; background: #fdf6ec; border-radius: 4px; font-size: 11px; color: #996600; line-height: 1.6">
                  <div style="display: flex; justify-content: space-between">
                    <span>{{ sb._videoProgress.message }}</span>
                  </div>
                  <div style="display: flex; justify-content: space-between; margin-top: 2px; color: #bbb">
                    <span>查询第 {{ sb._videoProgress.attempt }} 次</span>
                    <span>已等待 {{ sb._videoProgress.elapsed_seconds }}s</span>
                  </div>
                </div>
                <!-- 已生成但质检未通过的付费候选 -->
                <div v-if="sb.video_candidate_url" style="margin-top: 8px">
                  <div style="font-size: 11px; color: #e6a23c; margin-bottom: 4px">已保存候选视频（尚未通过质检）</div>
                  <video :src="sb.video_candidate_url" controls preload="metadata" style="width: 100%; border-radius: 4px; max-height: 180px; background: #000" />
                </div>
                <!-- 视频预览 -->
                <div v-if="sb.video_url" style="margin-top: 8px">
                  <video :src="sb.video_url" controls style="width: 100%; border-radius: 4px; max-height: 150px" />
                </div>
              </el-card>
            </div>
            <el-empty v-else description="暂无分镜，请在上方控制台点击「生成分镜」" :image-size="60" />
          </div>

          <!-- 批量分镜图进度 -->
          <div v-if="imagesBatchTask" style="margin-top: 12px; padding: 8px; background: #ecf5ff; border-radius: 4px">
            <div style="display: flex; justify-content: space-between; font-size: 12px; color: #666; margin-bottom: 4px">
              <span>{{ imagesBatchTask.current }}</span>
              <span>{{ imagesBatchTask.done }}/{{ imagesBatchTask.total }} · 已用时{{ imagesBatchTask.elapsed_seconds || 0 }}s</span>
            </div>
            <el-progress
              :percentage="imagesBatchTask.total > 0 ? Math.round(imagesBatchTask.done / imagesBatchTask.total * 100) : 0"
              :status="imagesBatchTask.status === 'failed' ? 'exception' : imagesBatchTask.status === 'done' ? 'success' : undefined"
              :stroke-width="10"
            />
          </div>

          <!-- 批量视频进度 -->
          <div v-if="videoBatchTask" style="margin-top: 12px; padding: 8px; background: #f0f9eb; border-radius: 4px">
            <div style="display: flex; justify-content: space-between; font-size: 12px; color: #666; margin-bottom: 4px">
              <span>{{ videoBatchTask.current }}</span>
              <span>{{ videoBatchTask.done }}/{{ videoBatchTask.total }} · 已用时{{ videoBatchTask.elapsed_seconds || 0 }}s</span>
            </div>
            <el-progress
              :percentage="videoBatchTask.total > 0 ? Math.round(videoBatchTask.done / videoBatchTask.total * 100) : 0"
              :status="videoBatchTask.status === 'failed' ? 'exception' : videoBatchTask.status === 'done' ? 'success' : undefined"
              :stroke-width="10"
            />
          </div>

          <!-- 成片合成进度与预览 -->
          <div v-if="composeTask || composedVideoUrl" style="margin-top: 12px; padding: 10px; background: #fdf6ec; border-radius: 4px">
            <template v-if="composeTask">
              <div style="display: flex; justify-content: space-between; font-size: 12px; color: #666; margin-bottom: 4px">
                <span>{{ composeTask.current }}</span>
                <span>{{ composeTask.done }}/{{ composeTask.total }} · 已用时{{ composeTask.elapsed_seconds || 0 }}s</span>
              </div>
              <el-progress
                :percentage="composeTask.total > 0 ? Math.round(composeTask.done / composeTask.total * 100) : 0"
                :status="composeTask.status === 'failed' ? 'exception' : composeTask.status === 'done' ? 'success' : undefined"
                :stroke-width="10"
              />
              <div v-if="composeTask.error" style="font-size: 12px; color: #f56c6c; margin-top: 6px">{{ composeTask.error }}</div>
            </template>
            <div v-if="composedVideoUrl" style="margin-top: 10px">
              <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px">
                <strong style="font-size: 13px">成片预览</strong>
                <div style="display: flex; gap: 8px">
                  <el-link v-if="subtitleUrl" :href="subtitleUrl" target="_blank" type="info">字幕 SRT</el-link>
                  <el-link :href="composedVideoUrl" target="_blank" type="primary">打开 MP4</el-link>
                </div>
              </div>
              <video :src="composedVideoUrl" controls style="width: 100%; max-height: 420px; border-radius: 4px; background: #000" />
            </div>
          </div>

          <!-- 全集导出进度 -->
          <div v-if="exportTask || exportZipUrl" style="margin-top: 12px; padding: 10px; background: #ecf5ff; border-radius: 4px">
            <template v-if="exportTask">
              <div style="display: flex; justify-content: space-between; font-size: 12px; color: #666; margin-bottom: 4px">
                <span>{{ exportTask.current }}</span>
                <span>{{ exportTask.done }}/{{ exportTask.total }} · 已用时{{ exportTask.elapsed_seconds || 0 }}s</span>
              </div>
              <el-progress
                :percentage="exportTask.total > 0 ? Math.round(exportTask.done / exportTask.total * 100) : 0"
                :status="exportTask.status === 'failed' ? 'exception' : exportTask.status === 'done' ? 'success' : undefined"
                :stroke-width="10"
              />
              <div v-if="exportTask.error" style="font-size: 12px; color: #f56c6c; margin-top: 6px">{{ exportTask.error }}</div>
            </template>
            <div v-if="exportZipUrl" style="margin-top: 8px; display: flex; gap: 10px">
              <el-link :href="exportZipUrl" target="_blank" type="primary">打开全集 ZIP</el-link>
              <el-link v-if="exportManifestUrl" :href="exportManifestUrl" target="_blank" type="info">导出清单</el-link>
            </div>
          </div>

          <!-- 发布检查 -->
          <div v-if="releaseCheck" style="margin-top: 12px; padding: 10px; background: #f5f7fa; border-radius: 4px">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px">
              <strong style="font-size: 13px">发布检查</strong>
              <el-tag :type="releaseCheck.ready ? 'success' : 'danger'">{{ releaseCheck.ready ? '可发布' : '需处理' }}</el-tag>
            </div>
            <div v-if="releaseCheck.issues?.length" style="font-size: 12px; color: #f56c6c; line-height: 1.8">
              <div v-for="item in releaseCheck.issues" :key="item">· {{ item }}</div>
            </div>
            <div v-if="releaseCheck.warnings?.length" style="font-size: 12px; color: #e6a23c; line-height: 1.8; margin-top: 4px">
              <div v-for="item in releaseCheck.warnings" :key="item">· {{ item }}</div>
            </div>
            <div v-if="releaseCheck.passed?.length" style="font-size: 12px; color: #67c23a; line-height: 1.8; margin-top: 4px">
              <div v-for="item in releaseCheck.passed" :key="item">· {{ item }}</div>
            </div>
          </div>

          <!-- 质量评分 -->
          <div v-if="reviewData" style="margin-top: 16px">
            <h4 style="margin: 0 0 8px">📊 质量评分</h4>
            <el-descriptions :column="5" border size="small" v-if="reviewData.scores">
              <el-descriptions-item v-for="(val, key) in reviewData.scores" :key="key" :label="scoreLabels[key]">
                <el-progress :percentage="(val.score || 0) * 10" :color="scoreColor(val.score)" :stroke-width="16" :text-inside="true" />
              </el-descriptions-item>
            </el-descriptions>
            <p v-if="reviewData.overall_comment" style="margin-top: 8px; color: #666">{{ reviewData.overall_comment }}</p>
          </div>

          <el-empty v-if="!currentEpisode.outline && !currentEpisode.script_content" description="在上方分步控制台点击「生成剧本」开始创作" />
        </el-card>
        <el-empty v-else description="请从左侧选择一集" />
      </el-col>
    </el-row>

    <!-- 批量生成对话框 -->
    <el-dialog v-model="showBatchDialog" title="批量生成" width="400px">
      <el-form label-width="80px">
        <el-form-item label="起始集">
          <el-input-number v-model="batchForm.start" :min="1" />
        </el-form-item>
        <el-form-item label="结束集">
          <el-input-number v-model="batchForm.end" :min="batchForm.start" />
        </el-form-item>
        <el-form-item label="跳过已有">
          <el-switch v-model="batchForm.skipExisting" />
          <span style="margin-left: 8px; color: #666; font-size: 12px">跳过已有剧本的集</span>
        </el-form-item>
      </el-form>
      <div v-if="batchSkipCount > 0 && batchForm.skipExisting" style="margin-bottom: 12px; padding: 8px; background: #fdf6ec; border-radius: 4px; font-size: 13px; color: #e6a23c">
        其中 {{ batchSkipCount }} 集已有剧本，将自动跳过
      </div>
      <template #footer>
        <el-button @click="showBatchDialog = false">取消</el-button>
        <el-button type="primary" @click="startBatchGenerate">开始生成</el-button>
      </template>
    </el-dialog>

    <!-- IP 安全扫描对话框 -->
    <ScriptIPScanDialog
      v-model="showIPScan"
      :initial-text="currentEpisode?.script_content || ''"
      @apply="onIPScanApply"
    />

    <!-- Agnes Video 2.5 三段式提示词预览 -->
    <el-dialog v-model="agnesDialogVisible" title="Agnes Video 2.5 提示词" width="720px" class="agnes-dialog">
      <div v-if="agnesPreview">
        <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 12px; flex-wrap: wrap">
          <el-tag size="small">镜头 {{ agnesPreview.shot_number }}</el-tag>
          <el-tag size="small" type="info">{{ agnesPreview.word_count }} 字</el-tag>
          <el-tag v-if="agnesPreview.reused" size="small" type="warning">已复用历史提示词</el-tag>
          <span style="font-size: 12px; color: #909399">三段式：参考素材 + 核心创意 + 画面过程</span>
        </div>
        <pre class="agnes-prompt-box">{{ agnesPreview.prompt }}</pre>
        <div style="margin-top: 12px; font-size: 12px; color: #909399; line-height: 1.7">
          该提示词已落库到分镜，点击「生成视频」会直接使用它。<br />
          若同镜头因质检失败需要重试，系统会自动追加 QC 约束并保证与上次提示词不同（防重复扣费）。
        </div>
      </div>
      <template #footer>
        <el-button @click="agnesDialogVisible = false">关闭</el-button>
        <el-button type="primary" @click="copyAgnesPrompt">复制提示词</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import api from '../api'
import { ElMessage, ElMessageBox } from 'element-plus'
import ScriptProductionConsole from '../components/script/ScriptProductionConsole.vue'
import ScriptIPScanDialog from '../components/comic/ScriptIPScanDialog.vue'
import type { ScriptStageName } from '../types/scriptProduction'
import { buildScriptProductionState } from '../utils/scriptProduction'
import {
  PAID_RETRY_CONFIRMATION,
  requiresPaidRetryConfirmation,
  videoFailureReasons,
  videoStatusPresentation,
} from '../utils/videoFailure.mjs'
import { videoAgnesApi } from '../api/videoAgnes'

const route = useRoute()
const projectId = Number(route.params.id)
const loading = ref(false)
const reviewing = ref(false)
const polishing = ref(false)
const checkingRelease = ref(false)
const exportingProject = ref(false)
const project = ref<any>({})
const episodes = ref<any[]>([])
const currentEpisode = ref<any>(null)
const reviewData = ref<any>(null)
const showBatchDialog = ref(false)
const batchForm = ref({ start: 1, end: 10, skipExisting: true })
const showIPScan = ref(false)

function onIPScanApply(safeText: string) {
  if (currentEpisode.value?.script_content) {
    currentEpisode.value.script_content = safeText
    ElMessage.success('已应用改写文本到当前剧本')
  }
  showIPScan.value = false
}

// 分镜与视频
const storyboards = ref<any[]>([])
const generatingStoryboards = ref(false)
const generatingFrames = ref(false)
const generatingVideo = ref(false)
const composingVideo = ref(false)
const imagesBatchTask = ref<TaskProgress | null>(null)
const videoBatchTask = ref<TaskProgress | null>(null)
const composeTask = ref<TaskProgress | null>(null)
const composedVideoUrl = ref('')
const subtitleUrl = ref('')
const releaseCheck = ref<any>(null)
const exportTask = ref<TaskProgress | null>(null)
const exportZipUrl = ref('')
const exportManifestUrl = ref('')

const scoreLabels: Record<string, string> = { rhythm: '节奏', satisfaction: '爽点', dialogue: '台词', format: '格式', continuity: '连贯性' }
const scoreColor = (s: number) => s >= 8 ? '#67c23a' : s >= 6 ? '#e6a23c' : '#f56c6c'
const epStatusLabel = (s: string) => ({ draft: '草稿', outlined: '已大纲', written: '已写', reviewed: '已审' }[s] || s)
const epStatusType = (s: string) => ({ draft: 'info', outlined: '', written: 'success', reviewed: 'success' }[s] || 'info')
const videoStatusLabel = (sb: any) => videoStatusPresentation(sb).label
const videoStatusType = (sb: any) => videoStatusPresentation(sb).type
const videoGenerateLabel = (sb: any) => (
  sb.video_url || sb.video_candidate_url || sb.status === 'video_failed'
    ? '重新生成'
    : '生成视频'
)
const canCompose = computed(() => storyboards.value.length > 0 && storyboards.value.every(sb => !!sb.video_url))
const selectedProductionStage = ref<ScriptStageName>('script')
const autopilotRunning = ref(false)

const productionState = computed(() => {
  const epNum = currentEpisode.value?.episode_number
  return buildScriptProductionState({
    episode: currentEpisode.value,
    storyboards: storyboards.value,
    composedVideoUrl: composedVideoUrl.value,
    scriptTask: epNum ? (singleTasks[epNum] || null) : null,
    storyboardRunning: generatingStoryboards.value,
    imagesBatchTask: imagesBatchTask.value,
    videoBatchTask: videoBatchTask.value,
    composeTask: composeTask.value,
  })
})

watch(
  () => productionState.value?.stages,
  (stages) => {
    if (!stages) return
    if (stages[selectedProductionStage.value]) return
    selectedProductionStage.value = 'script'
  },
)

// 批量生成时将跳过的集数
const batchSkipCount = computed(() => {
  if (!batchForm.value.skipExisting) return 0
  return episodes.value.filter(ep =>
    ep.episode_number >= batchForm.value.start &&
    ep.episode_number <= batchForm.value.end &&
    ep.has_script
  ).length
})

// ── 任务进度（持久化到 localStorage）──

interface TaskProgress {
  id: string
  status: string
  total: number
  done: number
  current: string
  error: string | null
  elapsed_seconds?: number
  result?: {
    video_url?: string
    srt_url?: string
    zip_url?: string
    manifest_url?: string
  }
}

const STORAGE_KEY = `df_tasks_${projectId}`

interface PersistedTasks {
  batch: TaskProgress | null
  singles: Record<number, TaskProgress>
}

function loadPersistedTasks(): PersistedTasks {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (raw) return JSON.parse(raw)
  } catch {}
  return { batch: null, singles: {} }
}

function savePersistedTasks() {
  const data: PersistedTasks = { batch: batchTask.value, singles: {} }
  for (const [k, v] of Object.entries(singleTasks)) {
    data.singles[Number(k)] = v
  }
  localStorage.setItem(STORAGE_KEY, JSON.stringify(data))
}

function clearPersistedTask(type: 'batch' | 'single', epNum?: number) {
  const persisted = loadPersistedTasks()
  if (type === 'batch') persisted.batch = null
  else if (epNum !== undefined) delete persisted.singles[epNum]
  localStorage.setItem(STORAGE_KEY, JSON.stringify(persisted))
}

const batchTask = ref<TaskProgress | null>(null)
const singleTasks = reactive<Record<number, TaskProgress>>({})
const isGenerating = ref(false)
let pollTimers: ReturnType<typeof setInterval>[] = []

// 生成完整的集数列表（1 到 total_episodes）
const allEpisodes = computed(() => {
  const total = project.value.total_episodes || 60
  const existing = new Map(episodes.value.map(ep => [ep.episode_number, ep]))
  const result = []
  for (let i = 1; i <= total; i++) {
    const existingEp = existing.get(i)
    result.push({
      episode_number: i,
      has_script: existingEp?.has_script || false,
      status: existingEp?.status || 'empty',
      title: existingEp?.title || null,
    })
  }
  return result
})

function startPolling(taskId: string, callback: (task: TaskProgress) => void, apiPath: string = '/scripts/task') {
  const timer = setInterval(async () => {
    try {
      const task: TaskProgress = await api.get(`${apiPath}/${taskId}`)
      callback(task)
      if (task.status === 'done' || task.status === 'failed') {
        clearInterval(timer)
        pollTimers = pollTimers.filter(t => t !== timer)
      }
    } catch {
      clearInterval(timer)
      pollTimers = pollTimers.filter(t => t !== timer)
    }
  }, 1500)
  pollTimers.push(timer)
}

function pollTaskUntilDone(taskId: string, apiPath: string = '/scripts/task', onUpdate?: (task: TaskProgress) => void): Promise<TaskProgress> {
  return new Promise((resolve, reject) => {
    startPolling(taskId, (task) => {
      onUpdate?.(task)
      if (task.status === 'done') resolve(task)
      else if (task.status === 'failed') reject(new Error(task.error || '任务失败'))
    }, apiPath)
  })
}

function stopAllPolling() {
  pollTimers.forEach(t => clearInterval(t))
  pollTimers = []
}

// ── 恢复未完成的任务 ──

function restoreTasks() {
  const persisted = loadPersistedTasks()

  // 恢复批量任务
  if (persisted.batch && persisted.batch.status === 'running') {
    batchTask.value = persisted.batch
    startPolling(persisted.batch.id, (task) => {
      batchTask.value = task
      savePersistedTasks()
      if (task.status === 'done') {
        ElMessage.success('批量生成完成！')
        loadEpisodes()
        setTimeout(() => { batchTask.value = null; clearPersistedTask('batch') }, 3000)
      } else if (task.status === 'failed') {
        ElMessage.error(`批量生成失败: ${task.error}`)
        clearPersistedTask('batch')
      }
    })
  }

  // 恢复单集任务
  for (const [epNumStr, task] of Object.entries(persisted.singles)) {
    const epNum = Number(epNumStr)
    if (task.status === 'running') {
      singleTasks[epNum] = task
      if (epNum === currentEpisode.value?.episode_number) isGenerating.value = true

      startPolling(task.id, (t) => {
        singleTasks[epNum] = t
        savePersistedTasks()
        if (t.status === 'done') {
          isGenerating.value = false
          ElMessage.success(`第 ${epNum} 集生成完成！`)
          loadEpisode(epNum)
          delete singleTasks[epNum]
          clearPersistedTask('single', epNum)
          loadEpisodes()
        } else if (t.status === 'failed') {
          isGenerating.value = false
          ElMessage.error(`第 ${epNum} 集生成失败: ${t.error}`)
          delete singleTasks[epNum]
          clearPersistedTask('single', epNum)
        }
      })
    }
  }
}

// ── 单集异步生成 ──

async function generateSingleAsync(options: { awaitDone?: boolean; skipConfirm?: boolean } = {}) {
  if (!currentEpisode.value) return
  const epNum = currentEpisode.value.episode_number
  if (currentEpisode.value.script_content && !options.skipConfirm) {
    try {
      await ElMessageBox.confirm(`第 ${epNum} 集已有剧本，重新生成会覆盖当前内容并需要重新生成分镜。`, '确认重新生成剧本', {
        confirmButtonText: '重新生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }

  try {
    const res: any = await api.post('/scripts/episode/async', {
      project_id: projectId,
      episode_number: epNum,
    })

    singleTasks[epNum] = {
      id: res.task_id,
      status: 'running',
      total: 1,
      done: 0,
      current: '正在生成...',
      error: null,
    }
    isGenerating.value = true
    savePersistedTasks()

    const onUpdate = (task: TaskProgress) => {
      singleTasks[epNum] = task
      savePersistedTasks()
    }

    if (options.awaitDone) {
      try {
        await pollTaskUntilDone(res.task_id, '/scripts/task', onUpdate)
        isGenerating.value = false
        ElMessage.success(`第 ${epNum} 集生成完成！`)
        await loadEpisode(epNum)
        delete singleTasks[epNum]
        clearPersistedTask('single', epNum)
        await loadEpisodes()
      } catch (err: any) {
        isGenerating.value = false
        delete singleTasks[epNum]
        clearPersistedTask('single', epNum)
        throw err
      }
      return
    }

    startPolling(res.task_id, (task) => {
      onUpdate(task)

      if (task.status === 'done') {
        isGenerating.value = false
        ElMessage.success(`第 ${epNum} 集生成完成！`)
        loadEpisode(epNum)
        delete singleTasks[epNum]
        clearPersistedTask('single', epNum)
        loadEpisodes()
      } else if (task.status === 'failed') {
        isGenerating.value = false
        ElMessage.error(`第 ${epNum} 集生成失败: ${task.error}`)
        delete singleTasks[epNum]
        clearPersistedTask('single', epNum)
      }
    })
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || e.message || '启动生成失败')
    if (options.awaitDone) throw e
  }
}

// ── 批量异步生成 ──

function openBatchDialog() {
  batchForm.value.end = Math.min(project.value.total_episodes || 60, 10)
  showBatchDialog.value = true
}

async function startBatchGenerate() {
  const existingCount = episodes.value.filter(ep =>
    ep.episode_number >= batchForm.value.start &&
    ep.episode_number <= batchForm.value.end &&
    ep.has_script
  ).length
  if (!batchForm.value.skipExisting && existingCount > 0) {
    try {
      await ElMessageBox.confirm(`范围内已有 ${existingCount} 集剧本，不跳过会覆盖旧内容。确定继续吗？`, '确认批量覆盖', {
        confirmButtonText: '继续生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  showBatchDialog.value = false

  try {
    const res: any = await api.post('/scripts/batch/async', {
      project_id: projectId,
      start_episode: batchForm.value.start,
      end_episode: batchForm.value.end,
      skip_existing: batchForm.value.skipExisting,
    })

    batchTask.value = {
      id: res.task_id,
      status: 'running',
      total: res.total,
      done: 0,
      current: '准备中...',
      error: null,
    }
    savePersistedTasks()

    startPolling(res.task_id, (task) => {
      batchTask.value = task
      savePersistedTasks()

      if (task.status === 'done') {
        ElMessage.success('批量生成完成！')
        loadEpisodes()
        setTimeout(() => { batchTask.value = null; clearPersistedTask('batch') }, 3000)
      } else if (task.status === 'failed') {
        ElMessage.error(`批量生成失败: ${task.error}`)
        clearPersistedTask('batch')
      }
    })
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '启动批量生成失败')
  }
}

// ── 数据加载 ──

async function loadEpisodes() {
  const list: any[] = await api.get(`/projects/${projectId}/episodes`)
  // 前端也做一次去重（以防万一）
  const seen = new Set<number>()
  episodes.value = list.filter(ep => {
    if (seen.has(ep.episode_number)) return false
    seen.add(ep.episode_number)
    return true
  })
}

async function loadEpisode(epNum: number) {
  currentEpisode.value = await api.get(`/projects/${projectId}/episodes/${epNum}`)
  reviewData.value = null
  releaseCheck.value = null
}

async function selectEpisode(ep: any) {
  await loadEpisode(ep.episode_number)
  // 如果当前集有正在生成的任务，显示 loading
  if (singleTasks[ep.episode_number]) {
    isGenerating.value = true
  } else {
    isGenerating.value = false
  }
  // 加载分镜
  await loadStoryboards()
  // 默认聚焦到第一个未完成步骤
  const state = productionState.value
  if (state) {
    const next = (['script', 'storyboard', 'images', 'clips', 'compose'] as ScriptStageName[])
      .find((name) => state.stages[name].status !== 'succeeded')
    selectedProductionStage.value = next || 'compose'
  } else {
    selectedProductionStage.value = 'script'
  }
}

async function load() {
  loading.value = true
  try {
    project.value = await api.get(`/projects/${projectId}`)
    await loadEpisodes()
  } finally {
    loading.value = false
  }
}

async function reviewEpisode() {
  if (!currentEpisode.value) return
  reviewing.value = true
  try {
    const res: any = await api.post('/scripts/review', {
      project_id: projectId,
      episode_number: currentEpisode.value.episode_number,
    })
    reviewData.value = res.review
  } catch (e: any) {
    ElMessage.error('自检失败')
  } finally {
    reviewing.value = false
  }
}

async function polishEpisode() {
  if (!currentEpisode.value) return
  try {
    await ElMessageBox.confirm('爆款润色会直接替换当前剧本文本，并需要重新生成分镜。确定继续吗？', '确认润色', {
      confirmButtonText: '润色',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  polishing.value = true
  try {
    const res: any = await api.post('/scripts/polish', {
      project_id: projectId,
      episode_number: currentEpisode.value.episode_number,
    })
    currentEpisode.value.script_content = res.script
    reviewData.value = null
    releaseCheck.value = null
    ElMessage.success('剧本润色完成，请重新生成分镜')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '润色失败')
  } finally {
    polishing.value = false
  }
}

// ── 分镜与视频 ──

// Agnes 三段式提示词工坊状态
const agnesLoading = ref(false)
const agnesBatchLoading = ref(false)
const agnesDialogVisible = ref(false)
const agnesPreview = ref<{
  shot_number: number
  prompt: string
  word_count: number
  reused: boolean
} | null>(null)
const agnesStyle = ref('写实电影质感')
const agnesAspect = ref<'9:16' | '16:9' | '1:1'>('9:16')

async function buildAgnesPrompt(sb: any) {
  agnesLoading.value = true
  try {
    const res: any = await videoAgnesApi.build({
      storyboard_id: sb.id,
      style: agnesStyle.value,
      aspect_ratio: agnesAspect.value,
    })
    // 落库后同步本地状态，让「生成视频」按钮的 disabled 判断立刻更新
    sb.video_prompt = res.prompt
    agnesPreview.value = {
      shot_number: res.shot_number,
      prompt: res.prompt,
      word_count: res.word_count,
      reused: res.reused,
    }
    agnesDialogVisible.value = true
    ElMessage.success(
      res.reused ? '已有 Agnes 提示词，直接复用' : `已生成 Agnes 提示词（${res.word_count} 字）`,
    )
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || 'Agnes 提示词生成失败')
  } finally {
    agnesLoading.value = false
  }
}

async function batchBuildAgnesPrompts() {
  if (!currentEpisode.value) return
  agnesBatchLoading.value = true
  try {
    const res: any = await videoAgnesApi.buildBatch({
      episode_id: currentEpisode.value.id,
      style: agnesStyle.value,
      aspect_ratio: agnesAspect.value,
    })
    await loadStoryboards()
    ElMessage.success(
      `已生成 ${res.count} 个镜头的 Agnes 提示词（复用 ${res.reused_count} 个）`,
    )
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '批量 Agnes 提示词生成失败')
  } finally {
    agnesBatchLoading.value = false
  }
}

async function copyAgnesPrompt() {
  if (!agnesPreview.value) return
  try {
    await navigator.clipboard.writeText(agnesPreview.value.prompt)
    ElMessage.success('已复制到剪贴板')
  } catch {
    ElMessage.warning('复制失败，请手动选择文本')
  }
}

async function loadStoryboards() {
  if (!currentEpisode.value) return
  try {
    const epId = currentEpisode.value.id
    storyboards.value = await api.get(`/storyboards/episode/${epId}`)
    const composed = storyboards.value.find(sb => sb.composed_video_url)
    if (composed?.composed_video_url) composedVideoUrl.value = composed.composed_video_url
  } catch {
    storyboards.value = []
  }
}

async function generateStoryboards(options: { skipConfirm?: boolean } = {}) {
  if (!currentEpisode.value) return
  if (storyboards.value.length > 0 && !options.skipConfirm) {
    try {
      await ElMessageBox.confirm('当前集已有分镜，重新生成可能覆盖已有分镜和视频关联。确定继续吗？', '确认重新生成分镜', {
        confirmButtonText: '重新生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  generatingStoryboards.value = true
  try {
    ElMessage.info('正在生成整集分镜，AI 拆镜通常需要 1–3 分钟，请稍候…')
    await api.post('/storyboards/generate', {
      episode_id: currentEpisode.value.id,
    })
    ElMessage.success('分镜生成完成')
    await loadStoryboards()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '分镜生成失败')
    if (options.skipConfirm) throw e
  } finally {
    generatingStoryboards.value = false
  }
}

async function generateSingleFrames(sb: any) {
  if (!currentEpisode.value) return
  if (sb.first_frame_image) {
    try {
      await ElMessageBox.confirm(`镜头 ${sb.shot_number} 已有分镜图，重新生成会替换首尾帧。`, '确认重新生成分镜图', {
        confirmButtonText: '重新生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  sb._generatingFrames = true
  try {
    const res: any = await api.post('/video/batch-first-frames', {
      episode_id: currentEpisode.value.id,
      force: Boolean(sb.first_frame_image),
      start_shot: sb.shot_number,
      end_shot: sb.shot_number,
      generate_last_frame: true,
    })
    await pollTaskUntilDone(res.task_id, '/video/task')
    await loadStoryboards()
    ElMessage.success(`镜头 ${sb.shot_number} 分镜图已生成`)
  } catch (e: any) {
    ElMessage.error(e?.message || e.response?.data?.detail || '分镜图生成失败')
  } finally {
    sb._generatingFrames = false
  }
}

async function batchGenerateFrames(options: { awaitDone?: boolean; skipConfirm?: boolean; force?: boolean } = {}) {
  if (!currentEpisode.value) return
  const existingCount = storyboards.value.filter((sb) => !!sb.first_frame_image).length
  const force = Boolean(options.force)
  if (existingCount > 0 && !options.skipConfirm) {
    try {
      await ElMessageBox.confirm(
        force || existingCount === storyboards.value.length
          ? `已有 ${existingCount} 个镜头存在分镜图，重新生成会替换首尾帧。确定继续吗？`
          : `已有 ${existingCount} 张分镜图，将只补齐缺失镜头。确定继续吗？`,
        '确认生成分镜图',
        {
          confirmButtonText: '继续生成',
          cancelButtonText: '取消',
          type: 'warning',
        },
      )
    } catch {
      return
    }
  }
  generatingFrames.value = true
  try {
    const res: any = await api.post('/video/batch-first-frames', {
      episode_id: currentEpisode.value.id,
      force: force || existingCount === storyboards.value.length,
      generate_last_frame: true,
    })
    imagesBatchTask.value = {
      id: res.task_id,
      status: 'running',
      total: 0,
      done: 0,
      current: '准备生成分镜图...',
      error: null,
    }
    const onUpdate = (task: TaskProgress) => { imagesBatchTask.value = task }
    if (options.awaitDone) {
      const task = await pollTaskUntilDone(res.task_id, '/video/task', onUpdate)
      generatingFrames.value = false
      await loadStoryboards()
      if (task.status === 'failed') {
        ElMessage.error(`分镜图生成失败: ${task.error}`)
        throw new Error(task.error || '分镜图生成失败')
      }
      ElMessage.success('分镜图生成完成')
      setTimeout(() => { imagesBatchTask.value = null }, 3000)
      return
    }
    startPolling(res.task_id, (task) => {
      onUpdate(task)
      if (task.status === 'done') {
        generatingFrames.value = false
        ElMessage.success('分镜图生成完成')
        loadStoryboards()
        setTimeout(() => { imagesBatchTask.value = null }, 3000)
      } else if (task.status === 'failed') {
        generatingFrames.value = false
        ElMessage.error(`分镜图失败: ${task.error}`)
        imagesBatchTask.value = null
      }
    }, '/video/task')
  } catch (e: any) {
    generatingFrames.value = false
    ElMessage.error(e.response?.data?.detail || e.message || '启动分镜图生成失败')
    if (options.awaitDone || options.skipConfirm) throw e
  }
}

async function generateSingleVideo(sb: any) {
  const isRetry = Boolean(
    sb.video_url || requiresPaidRetryConfirmation(sb),
  )
  if (isRetry) {
    try {
      const replacementNote = sb.video_url ? '当前正式视频会在新视频通过质检后被替换。' : '当前候选视频会继续保留，直到新视频通过质检。'
      await ElMessageBox.confirm(`${PAID_RETRY_CONFIRMATION}${replacementNote}`, '确认付费重新生成', {
        confirmButtonText: '重新生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  sb._generating = true
  sb._videoProgress = null
  try {
    await api.post('/video/generate', {
      storyboard_id: sb.id,
      force: isRetry,
    })
    sb.status = 'video_pending'
    sb.video_failure = null
    sb._videoProgress = { attempt: 0, elapsed_seconds: 0, message: '已提交，等待AI处理...' }
    ElMessage.success('视频任务已提交，后台生成中')
    // 开始轮询该分镜状态
    const timer = setInterval(async () => {
      try {
        const status: any = await api.get(`/video/status/${sb.id}`)
        sb.status = status.status
        sb.video_url = status.video_url
        sb.video_candidate_url = status.video_candidate_url
        sb.video_failure = status.video_failure
        if (status.progress) {
          sb._videoProgress = status.progress
        }
        if (status.status === 'video_ready' || status.status === 'video_failed' || status.status === 'composed') {
          clearInterval(timer)
          sb._generating = false
          if (status.status === 'video_ready') {
            ElMessage.success('视频生成完成')
            sb._videoProgress = null
          }
          if (status.status === 'video_failed') {
            ElMessage.error(status.video_failure?.message || '视频生成失败')
            setTimeout(() => { sb._videoProgress = null }, 5000)
          }
        }
      } catch {
        clearInterval(timer)
        sb._generating = false
        sb._videoProgress = null
      }
    }, 5000)
  } catch (e: any) {
    sb._generating = false
    sb._videoProgress = null
    ElMessage.error(e.response?.data?.detail || '提交视频任务失败')
  }
}

async function acceptVideoCandidate(sb: any) {
  try {
    await ElMessageBox.confirm(
      `镜头 ${sb.shot_number} 的候选视频未通过质量检查。仍然采用会绕过本次质检并使后续成片失效，确定继续吗？`,
      '确认采用候选视频',
      {
        confirmButtonText: '仍然采用',
        cancelButtonText: '取消',
        type: 'warning',
      },
    )
  } catch {
    return
  }

  sb._acceptingCandidate = true
  try {
    const status: any = await api.post(`/video/${sb.id}/accept-candidate`, {})
    sb.status = status.status
    sb.video_url = status.video_url
    sb.video_candidate_url = status.video_candidate_url
    sb.video_failure = status.video_failure
    sb._videoProgress = null
    ElMessage.success('已采用候选视频，本次操作不会再次调用付费视频模型')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '采用候选视频失败')
  } finally {
    sb._acceptingCandidate = false
  }
}

async function batchGenerateVideo(options: { awaitDone?: boolean; skipConfirm?: boolean } = {}) {
  if (!currentEpisode.value) return
  const existingCount = storyboards.value.filter(sb => sb.video_url).length
  if (existingCount > 0 && !options.skipConfirm) {
    try {
      await ElMessageBox.confirm(`已有 ${existingCount} 个镜头存在视频，批量生成可能替换旧视频。确定继续吗？`, '确认批量生成视频', {
        confirmButtonText: '继续生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  generatingVideo.value = true
  try {
    const res: any = await api.post('/video/batch', { episode_id: currentEpisode.value.id })
    videoBatchTask.value = {
      id: res.task_id,
      status: 'running',
      total: 0,
      done: 0,
      current: '准备中...',
      error: null,
    }

    const onUpdate = (task: TaskProgress) => { videoBatchTask.value = task }

    if (options.awaitDone) {
      try {
        await pollTaskUntilDone(res.task_id, '/video/task', onUpdate)
        generatingVideo.value = false
        ElMessage.success('批量视频生成完成')
        await loadStoryboards()
        setTimeout(() => { videoBatchTask.value = null }, 3000)
      } catch (err: any) {
        generatingVideo.value = false
        videoBatchTask.value = null
        throw err
      }
      return
    }

    startPolling(res.task_id, (task) => {
      onUpdate(task)
      if (task.status === 'done') {
        generatingVideo.value = false
        ElMessage.success('批量视频生成完成')
        loadStoryboards()
        setTimeout(() => { videoBatchTask.value = null }, 3000)
      } else if (task.status === 'failed') {
        generatingVideo.value = false
        ElMessage.error(`批量视频失败: ${task.error}`)
        videoBatchTask.value = null
      }
    }, '/video/task')
  } catch (e: any) {
    generatingVideo.value = false
    ElMessage.error(e.response?.data?.detail || e.message || '启动批量视频失败')
    if (options.awaitDone || options.skipConfirm) throw e
  }
}

async function composeEpisode(options: { silentConfirm?: boolean } = {}) {
  if (!currentEpisode.value) return
  if (composedVideoUrl.value && !options.silentConfirm) {
    try {
      await ElMessageBox.confirm('当前集已有成片，重新合成会生成新的成片文件。确定继续吗？', '确认重新合成', {
        confirmButtonText: '重新合成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  composingVideo.value = true
  composedVideoUrl.value = ''
  subtitleUrl.value = ''
  try {
    const res: any = await api.post('/video/compose', {
      episode_id: currentEpisode.value.id,
      burn_subtitles: true,
      include_tts: true,
      include_bgm: true,
    })
    composeTask.value = {
      id: res.task_id,
      status: 'running',
      total: 0,
      done: 0,
      current: '准备合成...',
      error: null,
    }
    const task = await pollTaskUntilDone(res.task_id, '/video/task', (t) => { composeTask.value = t })
    composingVideo.value = false
    composedVideoUrl.value = task.result?.video_url || ''
    subtitleUrl.value = task.result?.srt_url || ''
    ElMessage.success('成片合成完成')
    await loadStoryboards()
    setTimeout(() => { composeTask.value = null }, 3000)
  } catch (e: any) {
    composingVideo.value = false
    ElMessage.error(e?.message || e.response?.data?.detail || '启动成片合成失败')
    if (options.silentConfirm) throw e
  }
}

async function runProductionStage(stage: ScriptStageName) {
  selectedProductionStage.value = stage
  if (stage === 'script') return generateSingleAsync()
  if (stage === 'storyboard') return generateStoryboards()
  if (stage === 'images') {
    const stageState = productionState.value?.stages.images
    const force = stageState?.status === 'succeeded'
    return batchGenerateFrames({ force })
  }
  if (stage === 'clips') return batchGenerateVideo()
  if (stage === 'compose') return composeEpisode()
}

async function runAutopilot() {
  if (!currentEpisode.value || autopilotRunning.value) return
  try {
    await ElMessageBox.confirm(
      '将按 剧本 → 分镜 → 分镜图 → 镜头视频 → 合成成片 顺序补齐缺失步骤（已完成步骤会跳过）。可能消耗 AI 额度。',
      '一键成片',
      { confirmButtonText: '开始', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }

  autopilotRunning.value = true
  const epNum = currentEpisode.value.episode_number
  try {
    if (!(currentEpisode.value.script_content || '').trim()) {
      selectedProductionStage.value = 'script'
      await generateSingleAsync({ awaitDone: true, skipConfirm: true })
      await loadEpisode(epNum)
    }
    if (storyboards.value.length === 0) {
      selectedProductionStage.value = 'storyboard'
      await generateStoryboards({ skipConfirm: true })
    }
    const missingFrames = storyboards.value.some((sb) => !sb.first_frame_image)
    if (missingFrames) {
      selectedProductionStage.value = 'images'
      await batchGenerateFrames({ awaitDone: true, skipConfirm: true })
    }
    const missingVideos = storyboards.value.some((sb) => !sb.video_url)
    if (missingVideos) {
      selectedProductionStage.value = 'clips'
      await batchGenerateVideo({ awaitDone: true, skipConfirm: true })
    }
    if (!composedVideoUrl.value) {
      selectedProductionStage.value = 'compose'
      if (!canCompose.value) {
        throw new Error('镜头视频未全部就绪，无法合成')
      }
      await composeEpisode({ silentConfirm: true })
    }
    ElMessage.success('一键成片流程完成')
  } catch (e: any) {
    if (e !== 'cancel') ElMessage.error(e?.message || '一键成片中断')
  } finally {
    autopilotRunning.value = false
  }
}

async function checkRelease() {
  if (!currentEpisode.value) return
  checkingRelease.value = true
  try {
    releaseCheck.value = await api.get(`/release/episode/${currentEpisode.value.id}`)
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '发布检查失败')
  } finally {
    checkingRelease.value = false
  }
}

async function exportProject() {
  try {
    await ElMessageBox.confirm('将导出当前项目全集成片和清单，缺失成片的集会被跳过。确定开始吗？', '确认导出全集', {
      confirmButtonText: '开始导出',
      cancelButtonText: '取消',
      type: 'info',
    })
  } catch {
    return
  }
  exportingProject.value = true
  exportZipUrl.value = ''
  exportManifestUrl.value = ''
  try {
    const res: any = await api.post('/video/export-project', {
      project_id: projectId,
      start_episode: 1,
      end_episode: project.value.total_episodes || undefined,
    })
    exportTask.value = {
      id: res.task_id,
      status: 'running',
      total: 0,
      done: 0,
      current: '准备导出...',
      error: null,
    }
    startPolling(res.task_id, (task) => {
      exportTask.value = task
      if (task.status === 'done') {
        exportingProject.value = false
        exportZipUrl.value = task.result?.zip_url || ''
        exportManifestUrl.value = task.result?.manifest_url || ''
        ElMessage.success('全集导出完成')
        setTimeout(() => { exportTask.value = null }, 3000)
      } else if (task.status === 'failed') {
        exportingProject.value = false
        ElMessage.error(`全集导出失败: ${task.error}`)
      }
    }, '/video/task')
  } catch (e: any) {
    exportingProject.value = false
    ElMessage.error(e.response?.data?.detail || '启动全集导出失败')
  }
}

onMounted(async () => {
  await load()
  restoreTasks()
})
onUnmounted(stopAllPolling)
</script>

<style scoped>
.agnes-prompt-box {
  margin: 0;
  padding: 12px;
  background: #f8f9fb;
  border: 1px solid #e4e7ed;
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 13px;
  line-height: 1.7;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 52vh;
  overflow: auto;
}

@media (max-width: 720px) {
  :deep(.agnes-dialog) {
    width: 94vw !important;
  }
  .agnes-prompt-box {
    max-height: 45vh;
  }
}
</style>
