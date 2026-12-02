<template>
  <section v-if="state" class="production-console" v-loading="loading">
    <header class="console-head"><div><h3>分步生产控制台</h3><p>每一步独立生成、诊断和重试；质检复核不计入传输失败</p></div>
      <div class="console-head-actions">
        <el-tag v-if="reviewCount>0" type="danger" effect="dark" class="review-count">待复核 {{ reviewCount }}</el-tag>
        <el-dropdown @command="$emit('autopilot')"><el-button>高级操作<el-icon><ArrowDown/></el-icon></el-button><template #dropdown><el-dropdown-menu><el-dropdown-item command="autopilot">一键成片</el-dropdown-item></el-dropdown-menu></template></el-dropdown>
      </div>
    </header>
    <el-steps :active="activeIndex" finish-status="success" align-center class="stage-overview"><el-step v-for="item in definitions" :key="item.name" :title="item.title" :status="stepStatus(state.stages[item.name].status)" @click="$emit('select-stage', item.name)"/></el-steps>
    <div class="console-body"><main class="stage-list"><ComicStageRow v-for="(item,index) in definitions" :key="item.name" :index="index+1" :title="item.title" :stage="state.stages[item.name]" :selected="selectedStage===item.name" @select="$emit('select-stage', item.name)">
      <template v-if="item.name==='clips'"><el-radio-group :model-value="clipMode" size="small" @update:model-value="$emit('update:clipMode',$event)"><el-radio-button v-if="!landscapeDrama" value="local">本地运镜</el-radio-button><el-radio-button value="ai">AI 视频</el-radio-button></el-radio-group></template>
      <el-button size="small" type="primary" :disabled="action(item.name).disabled" :title="action(item.name).disabledReason" @click.stop="$emit('run-stage', item.name, defaultRequest(item.name))">{{ buttonLabel(item.name) }}</el-button>
    </ComicStageRow></main><ComicRunInspector :run="run" @retry="$emit('retry')" @cancel="$emit('cancel')"/></div>
    <ComicShotAssetGrid v-if="selectedStage==='images'||selectedStage==='clips'" :shots="state.shots" :mode="clipMode" :stage="selectedStage" @run-action="action=>$emit('run-stage',action.stage,action.request)"/>
  </section>
</template>
<script setup lang="ts">
import { computed } from 'vue';import { ArrowDown } from '@element-plus/icons-vue';import ComicStageRow from './ComicStageRow.vue';import ComicRunInspector from './ComicRunInspector.vue';import ComicShotAssetGrid from './ComicShotAssetGrid.vue';import type { ClipMode, ComicProductionRun, ComicProductionState, ComicStageName } from '../../types/comicProduction';import { stageActionState } from '../../utils/comicProduction.mjs'
const props=defineProps<{state:ComicProductionState;run:ComicProductionRun|null;selectedStage:ComicStageName;clipMode:ClipMode;landscapeDrama?:boolean;loading:boolean}>();defineEmits(['run-stage','select-stage','update:clipMode','retry','cancel','autopilot']);const definitions=[{name:'script',title:'剧本'},{name:'storyboard',title:'分镜'},{name:'images',title:'分镜图片'},{name:'clips',title:'镜头视频'},{name:'compose',title:'合成成片'}] as Array<{name:ComicStageName;title:string}>;const activeIndex=computed(()=>Math.max(0,definitions.findIndex(i=>props.state.stages[i.name].status!=='succeeded')));const action=(name:ComicStageName)=>stageActionState(props.state.stages[name],props.state.stages,props.landscapeDrama);const defaultRequest=(name:ComicStageName)=>({scope:'missing',...(name==='clips'?{mode:props.clipMode}:{})});const buttonLabel=(name:ComicStageName)=>({script:'生成剧本',storyboard:'生成分镜',images:'生成缺失图片',clips:'生成缺失镜头',compose:'合成视频'}[name]);
// quality_review is a non-success stage hold for human QA, not transport failure.
const stepStatus=(s:string)=>s==='succeeded'?'success':s==='failed'?'error':(s==='running'||s==='quality_review')?'process':'wait'
const reviewCount=computed(()=> (props.state.shots||[]).filter((shot:any)=>String(shot.status||'').includes('quality_review')||String(shot.status||'').includes('review')).length)
</script>
<style scoped>.production-console{container-type:inline-size;margin-bottom:18px;padding:16px;background:#f5f7fa;border:1px solid #dfe4ea;border-radius:14px}.console-head{display:flex;justify-content:space-between;align-items:center}.console-head-actions{display:flex;align-items:center;gap:10px}.review-count{margin-right:2px}.console-head h3{margin:0}.console-head p{margin:4px 0 0;color:#909399;font-size:12px}.stage-overview{margin:18px 0}.console-body{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(220px,.65fr);gap:12px}.stage-list{display:flex;flex-direction:column;gap:9px}@container(max-width:760px){.console-body{grid-template-columns:1fr}.stage-overview{margin:14px 0}}</style>
