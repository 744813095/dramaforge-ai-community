<template>
  <aside class="inspector">
    <h4>当前步骤详情</h4>
    <template v-if="run">
      <div class="kv"><span>步骤</span><b>{{ run.stage }}</b></div><div class="kv"><span>状态</span><b>{{ run.status }}</b></div><div class="kv"><span>进度</span><b>{{ run.progress }}%</b></div><div class="kv"><span>当前</span><span>{{ run.current_item || '—' }}</span></div>
      <div v-if="run.output_summary?.video_provider" class="kv"><span>视频服务</span><b>{{ run.output_summary.video_provider }}</b></div>
      <div v-if="run.output_summary?.storyboard_progress && run.status !== 'running'" class="kv"><span>分镜进度</span><span>{{ run.output_summary.storyboard_progress.message }}</span></div>
      <div v-if="run.output_summary?.storyboard_progress?.model_requests != null" class="kv"><span>本次拆镜</span><span>模型请求 {{ run.output_summary.storyboard_progress.model_requests }} 次，其中定点修稿 {{ run.output_summary.storyboard_progress.repair_requests || 0 }} 次</span></div>
      <div v-if="run.output_summary?.video_model" class="kv"><span>视频模型</span><b>{{ run.output_summary.video_model }}</b></div>
      <el-progress :percentage="run.progress" :status="run.status === 'failed' ? 'exception' : undefined" />
      <div v-if="run.output_summary?.quality_blocked" class="gate-note">
        <el-tag size="small" type="danger">质量门禁阻断</el-tag>
        <div class="gate-note-score">
          分镜得分 {{ run.output_summary.storyboard_quality?.score ?? '—' }} / {{ run.output_summary.storyboard_quality?.threshold ?? 80 }}
        </div>
        <div v-for="b in run.output_summary.storyboard_quality?.blockers || []" :key="b.code">· {{ b.message }}</div>
        <div v-if="!run.output_summary.storyboard_quality?.blockers?.length" class="gate-note-score">
          {{ (run.output_summary.repair_codes || []).join('、') }}
        </div>
        <div class="gate-note-foot">未调用图像/视频服务 · 未产生费用</div>
      </div>
      <div v-if="run.output_summary?.pending" class="api-status">
        <el-tag size="small" type="warning">API 生成中</el-tag>
        <div v-for="item in run.output_summary.items || []" :key="item.storyboard_id">镜头 {{ item.shot_number }} · {{ item.api_task_id || item.status }}</div>
      </div>
      <el-alert v-if="run.error_message" type="error" :closable="false" :title="run.error_message" show-icon class="run-error"><pre>{{ run.error_detail }}</pre></el-alert>
      <div class="logs"><div v-for="(event, i) in run.log_events || []" :key="i">[{{ event.level }}] {{ event.message }}</div></div>
      <div class="inspector-actions"><el-button v-if="['failed','partial'].includes(run.status)" size="small" type="primary" @click="$emit('retry')">重试失败项</el-button><el-button v-if="['queued','running'].includes(run.status)" size="small" @click="$emit('cancel')">取消</el-button></div>
    </template>
    <el-empty v-else description="选择步骤查看运行详情" :image-size="60" />
  </aside>
</template>
<script setup lang="ts">import type { ComicProductionRun } from '../../types/comicProduction';defineProps<{run:ComicProductionRun|null}>();defineEmits<{retry:[];cancel:[]}>()</script>
<style scoped>.inspector{border:1px solid #e4e7ed;border-radius:12px;padding:14px;background:#fff;min-width:0}.inspector h4{margin:0 0 12px}.kv{display:flex;justify-content:space-between;gap:12px;padding:7px 0;border-bottom:1px dashed #ebeef5;font-size:12px}.api-status{margin-top:12px;padding:9px;border-radius:8px;background:#fdf6ec;color:#b88230;font:11px/1.6 monospace;overflow-wrap:anywhere}.api-status .el-tag{margin-bottom:5px}.run-error{margin-top:12px}.run-error pre{white-space:pre-wrap;font-size:11px}.logs{margin-top:12px;padding:10px;background:#182033;color:#c7d2e5;border-radius:8px;font:11px/1.6 monospace;max-height:180px;overflow:auto}.inspector-actions{margin-top:12px}.gate-note{margin-top:12px;padding:10px;border:1px solid #fbc4c4;border-left:3px solid #f56c6c;border-radius:8px;background:#fef0f0;font-size:11px;line-height:1.7;color:#7a2e2e}.gate-note-score{margin-top:6px;color:#a05252;font-variant-numeric:tabular-nums}.gate-note-foot{margin-top:6px;color:#a05252}</style>
