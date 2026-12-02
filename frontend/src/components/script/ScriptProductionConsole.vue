<template>
  <section v-if="state" class="production-console" v-loading="loading">
    <header class="console-head">
      <div>
        <h3>分步生产控制台</h3>
        <p>剧本 → 分镜 → 分镜图 → 镜头视频 → 合成成片，每一步可独立执行</p>
      </div>
      <el-dropdown @command="onCommand">
        <el-button>
          高级操作
          <el-icon class="el-icon--right"><ArrowDown /></el-icon>
        </el-button>
        <template #dropdown>
          <el-dropdown-menu>
            <el-dropdown-item command="autopilot">一键成片</el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </header>

    <el-steps :active="activeIndex" finish-status="success" align-center class="stage-overview">
      <el-step
        v-for="item in definitions"
        :key="item.name"
        :title="item.title"
        :status="stepStatus(state.stages[item.name].status)"
        @click="$emit('select-stage', item.name)"
      />
    </el-steps>

    <div class="console-body">
      <main class="stage-list">
        <div
          v-for="(item, index) in definitions"
          :key="item.name"
          class="stage-row"
          :class="[`is-${state.stages[item.name].status}`, { selected: selectedStage === item.name }]"
          @click="$emit('select-stage', item.name)"
        >
          <div class="stage-index">{{ index + 1 }}</div>
          <div class="stage-copy">
            <strong>{{ item.title }}</strong>
            <span>{{ stageSummary(state.stages[item.name]) }}</span>
          </div>
          <el-tag size="small" :type="tagType(state.stages[item.name].status)">
            {{ statusLabel(state.stages[item.name].status) }}
          </el-tag>
          <div class="stage-actions">
            <el-button
              size="small"
              type="primary"
              :disabled="action(item.name).disabled"
              :title="action(item.name).disabledReason"
              @click.stop="$emit('run-stage', item.name)"
            >
              {{ buttonLabel(item.name) }}
            </el-button>
          </div>
        </div>
      </main>

      <aside class="inspector">
        <h4>当前步骤详情</h4>
        <template v-if="displayedRun">
          <div class="kv"><span>步骤</span><b>{{ stageTitle(displayedRun.stage) }}</b></div>
          <div class="kv"><span>状态</span><b>{{ statusLabel(displayedRun.status) }}</b></div>
          <div class="kv"><span>进度</span><b>{{ displayedRun.progress }}%</b></div>
          <div class="kv"><span>当前</span><span>{{ displayedRun.current_item || '—' }}</span></div>
          <el-progress
            :percentage="displayedRun.progress"
            :status="displayedRun.status === 'failed' ? 'exception' : undefined"
          />
          <el-alert
            v-if="displayedRun.error_message"
            type="error"
            :closable="false"
            :title="displayedRun.error_message"
            show-icon
            class="run-error"
          />
          <div v-if="displayedRun.log_events?.length" class="logs">
            <div v-for="(event, i) in displayedRun.log_events" :key="i">
              [{{ event.level }}] {{ event.message }}
            </div>
          </div>
        </template>
        <el-empty v-else description="选择步骤查看运行详情" :image-size="60" />
      </aside>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { ArrowDown } from '@element-plus/icons-vue'
import type { ScriptProductionState, ScriptStageName, ScriptStageState } from '../../types/scriptProduction'
import { SCRIPT_STAGE_TITLES } from '../../types/scriptProduction'
import { displayedRunForScriptStage, scriptStageActionState } from '../../utils/scriptProduction'

const props = defineProps<{
  state: ScriptProductionState
  selectedStage: ScriptStageName
  loading?: boolean
}>()

const emit = defineEmits<{
  'run-stage': [stage: ScriptStageName]
  'select-stage': [stage: ScriptStageName]
  autopilot: []
}>()

const definitions = ([
  { name: 'script', title: '剧本' },
  { name: 'storyboard', title: '分镜' },
  { name: 'images', title: '分镜图' },
  { name: 'clips', title: '镜头视频' },
  { name: 'compose', title: '合成成片' },
] as Array<{ name: ScriptStageName; title: string }>)

const activeIndex = computed(() =>
  Math.max(0, definitions.findIndex((item) => props.state.stages[item.name].status !== 'succeeded')),
)

const displayedRun = computed(() => displayedRunForScriptStage(props.state, props.selectedStage))

function action(name: ScriptStageName) {
  return scriptStageActionState(props.state.stages[name], props.state.stages)
}

function buttonLabel(name: ScriptStageName) {
  const stage = props.state.stages[name]
  if (name === 'script') return stage.status === 'succeeded' ? '重新生成剧本' : '生成剧本'
  if (name === 'storyboard') return stage.status === 'succeeded' ? '重新生成分镜' : '生成分镜'
  if (name === 'images') return stage.missing_count > 0 || stage.status !== 'succeeded' ? '批量生成分镜图' : '重新生成分镜图'
  if (name === 'clips') return stage.missing_count > 0 || stage.status !== 'succeeded' ? '批量生成视频' : '重新生成视频'
  return stage.status === 'succeeded' ? '重新合成' : '合成成片'
}

function stageTitle(name: ScriptStageName) {
  return SCRIPT_STAGE_TITLES[name] || name
}

function statusLabel(status: string) {
  return ({
    succeeded: '已完成',
    running: '运行中',
    queued: '排队中',
    partial: '部分完成',
    failed: '失败',
    ready: '可执行',
    waiting: '等待前置',
  } as Record<string, string>)[status] || status
}

function tagType(status: string) {
  return ({
    succeeded: 'success',
    failed: 'danger',
    partial: 'warning',
    running: 'primary',
    queued: 'primary',
  } as Record<string, string>)[status] || 'info'
}

function stepStatus(status: string) {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  if (status === 'running' || status === 'queued') return 'process'
  return 'wait'
}

function stageSummary(stage: ScriptStageState) {
  if (stage.stage === 'script' || stage.stage === 'storyboard' || stage.stage === 'compose') {
    return stage.status === 'succeeded' ? '1/1' : '0/1'
  }
  return `${stage.completed_count}/${stage.total_count}${stage.missing_count ? ` · 缺失 ${stage.missing_count}` : ''}`
}

function onCommand(cmd: string) {
  if (cmd === 'autopilot') emit('autopilot')
}
</script>

<style scoped>
.production-console {
  container-type: inline-size;
  margin-bottom: 18px;
  padding: 16px;
  background: #f5f7fa;
  border: 1px solid #dfe4ea;
  border-radius: 14px;
}
.console-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.console-head h3 { margin: 0; font-size: 16px; }
.console-head p { margin: 4px 0 0; color: #909399; font-size: 12px; }
.stage-overview { margin: 18px 0; }
.console-body {
  display: grid;
  grid-template-columns: minmax(0, 1.45fr) minmax(220px, 0.65fr);
  gap: 12px;
}
.stage-list { display: flex; flex-direction: column; gap: 9px; }
.stage-row {
  display: grid;
  grid-template-columns: 32px minmax(90px, 1fr) auto minmax(96px, auto);
  gap: 9px;
  align-items: center;
  padding: 13px;
  border: 1px solid #e4e7ed;
  border-radius: 10px;
  cursor: pointer;
  background: #fff;
}
.stage-row.selected {
  border-color: #409eff;
  box-shadow: 0 0 0 2px #409eff18;
}
.stage-index {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  background: #ecf5ff;
  color: #409eff;
  display: grid;
  place-items: center;
  font-weight: 700;
}
.stage-copy { display: flex; flex-direction: column; gap: 3px; }
.stage-copy span { font-size: 12px; color: #909399; }
.stage-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 7px;
  flex-wrap: wrap;
}
.is-failed { background: #fef0f0; }
.is-partial { background: #fdf6ec; }
.inspector {
  border: 1px solid #e4e7ed;
  border-radius: 12px;
  padding: 14px;
  background: #fff;
  min-width: 0;
}
.inspector h4 { margin: 0 0 12px; }
.kv {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 7px 0;
  border-bottom: 1px dashed #ebeef5;
  font-size: 12px;
}
.run-error { margin-top: 12px; }
.logs {
  margin-top: 12px;
  padding: 10px;
  background: #182033;
  color: #c7d2e5;
  border-radius: 8px;
  font: 11px/1.6 monospace;
  max-height: 180px;
  overflow: auto;
}
@container (max-width: 760px) {
  .console-body { grid-template-columns: 1fr; }
  .stage-overview { margin: 14px 0; }
}
@media (max-width: 620px) {
  .stage-row { grid-template-columns: 32px 1fr auto; }
  .stage-actions { grid-column: 2 / -1; justify-content: flex-start; }
}
</style>
