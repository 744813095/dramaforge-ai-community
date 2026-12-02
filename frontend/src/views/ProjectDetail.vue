<template>
  <div v-loading="loading">
    <div style="display: flex; align-items: center; gap: 12px; margin-bottom: 20px">
      <el-button text @click="$router.push('/projects')"><el-icon><ArrowLeft /></el-icon> 返回</el-button>
      <h2 style="margin: 0">{{ project.title }}</h2>
      <el-tag v-if="isComicProject" type="warning">AI 漫剧</el-tag>
      <el-tag>{{ statusLabel(project.status) }}</el-tag>
    </div>

    <!-- 项目信息 -->
    <el-card style="margin-bottom: 20px">
      <el-descriptions :column="4" border size="small">
        <el-descriptions-item label="题材">{{ project.genre }}</el-descriptions-item>
        <el-descriptions-item label="受众">{{ project.audience }}</el-descriptions-item>
        <el-descriptions-item label="基调">{{ project.tone }}</el-descriptions-item>
        <el-descriptions-item label="集数">{{ project.total_episodes }} 集</el-descriptions-item>
      </el-descriptions>
    </el-card>

    <el-alert
      v-if="isComicProject && !project.story_structure"
      type="info"
      :closable="false"
      show-icon
      style="margin-bottom: 16px"
      title="漫剧项目可不生成故事骨架，直接进入「剧本工作台」写分集剧本，再到「AI 漫剧工作台」拆分镜与合成。"
    />
    <el-alert
      v-else-if="hasScripts && !project.story_structure"
      type="warning"
      :closable="false"
      show-icon
      style="margin-bottom: 16px"
      title="已有分集剧本但缺少故事骨架。请点击「根据剧本生成故事骨架」，生成后方可进入剧本工作台。"
    />

    <!-- 操作按钮 -->
    <el-card style="margin-bottom: 20px">
      <div style="display: flex; justify-content: space-between; gap: 16px; flex-wrap: wrap; align-items: center">
        <div style="display: flex; gap: 10px; flex-wrap: wrap">
        <el-tooltip :content="planDisabledReason" :disabled="canGeneratePlan">
          <span>
            <el-button type="primary" @click="generatePlan" :loading="generating" :disabled="!canGeneratePlan">
              <el-icon><MagicStick /></el-icon>
              {{ hasScripts && !project.story_structure ? '根据剧本生成故事骨架' : '生成故事骨架' }}
            </el-button>
          </span>
        </el-tooltip>
        <el-tooltip :content="!project.story_structure ? '请先生成故事骨架' : ''" :disabled="!!project.story_structure">
          <el-button :type="characters.length > 0 ? 'warning' : 'success'" @click="generateCharacters" :loading="generatingChars" :disabled="!project.story_structure" plain>
            <el-icon><User /></el-icon> {{ characters.length > 0 ? '重新生成角色' : '生成角色' }}
          </el-button>
        </el-tooltip>
        </div>
        <el-button v-if="isComicProject" type="success" plain @click="$router.push('/comic')">
          <el-icon><Film /></el-icon> AI 漫剧工作台
        </el-button>
        <el-button @click="goAutopilot">
          <el-icon><MagicStick /></el-icon> 自动制片
        </el-button>
        <el-tooltip
          :content="workshopDisabledReason"
          :disabled="canEnterWorkshop"
        >
          <span>
            <el-button type="primary" @click="goWorkshop" :disabled="!canEnterWorkshop">
              <el-icon><EditPen /></el-icon> 进入剧本工作台
            </el-button>
          </span>
        </el-tooltip>
      </div>
    </el-card>

    <!-- 故事骨架展示 -->
    <el-card v-if="project.story_structure" style="margin-bottom: 20px">
      <template #header><span style="font-weight: 600">📖 故事骨架</span></template>
      <el-tabs>
        <el-tab-pane label="剧名候选">
          <div v-for="(t, i) in planData.title_candidates" :key="i" style="margin-bottom: 8px">
            <el-tag type="primary">{{ t.title }}</el-tag>
            <span style="margin-left: 8px; color: #666">{{ t.reason }}</span>
          </div>
        </el-tab-pane>
        <el-tab-pane label="故事线">
          <p><strong>一句话故事线：</strong>{{ planData.logline }}</p>
          <p><strong>核心冲突：</strong>{{ planData.core_conflict }}</p>
        </el-tab-pane>
        <el-tab-pane label="三幕结构">
          <el-descriptions :column="1" border v-if="planData.three_act_structure">
            <el-descriptions-item label="第一幕（建置）">
              {{ planData.three_act_structure.act1?.episodes }}<br/>
              {{ planData.three_act_structure.act1?.core_events }}
            </el-descriptions-item>
            <el-descriptions-item label="第二幕（对抗）">
              {{ planData.three_act_structure.act2?.episodes }}<br/>
              {{ planData.three_act_structure.act2?.conflict_escalation }}
            </el-descriptions-item>
            <el-descriptions-item label="第三幕（高潮）">
              {{ planData.three_act_structure.act3?.episodes }}<br/>
              {{ planData.three_act_structure.act3?.climax }}
            </el-descriptions-item>
          </el-descriptions>
        </el-tab-pane>
        <el-tab-pane label="节奏与付费卡点">
          <p>{{ planData.rhythm_curve }}</p>
          <div v-for="(pw, i) in planData.paywall_points" :key="i" style="margin-top: 8px">
            <el-tag>{{ pw.type }}</el-tag>
            <span style="margin-left: 8px">第{{ pw.episode }}集：{{ pw.hook }}</span>
          </div>
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <!-- 角色列表 -->
    <el-card v-if="characters.length > 0">
      <template #header>
        <div style="display: flex; justify-content: space-between; align-items: center">
          <span style="font-weight: 600">🎭 人物管理</span>
          <div v-if="activeCharacterTab === 'appearance'" style="display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end">
            <el-button size="small" @click="regenerateAllAppearances" :loading="regeneratingAllAppearances">
              一键生成外貌
            </el-button>
            <el-button size="small" type="primary" plain @click="generateAllImages" :loading="generatingImages">
              一键生成画像
            </el-button>
          </div>
        </div>
      </template>

      <div v-if="appearanceTask" style="margin-bottom: 12px; padding: 10px; background: #f5f7fa; border-radius: 6px">
        <div style="display: flex; justify-content: space-between; font-size: 12px; color: #606266; margin-bottom: 6px">
          <span>{{ appearanceTask.current }}</span>
          <span>{{ appearanceTask.done }}/{{ appearanceTask.total }} · 已用时{{ appearanceTask.elapsed_seconds || 0 }}s</span>
        </div>
        <el-progress
          :percentage="appearanceTask.total > 0 ? Math.round(appearanceTask.done / appearanceTask.total * 100) : 0"
          :status="appearanceTask.status === 'failed' ? 'exception' : appearanceTask.status === 'done' ? 'success' : undefined"
          :stroke-width="10"
        />
        <div v-if="appearanceTask.errors?.length" style="font-size: 12px; color: #e6a23c; margin-top: 6px">
          {{ appearanceTask.errors.join('；') }}
        </div>
      </div>

      <el-tabs v-model="activeCharacterTab">
        <el-tab-pane label="人物外貌列表" name="appearance">
          <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 16px">
            <el-card v-for="char in characters" :key="`appearance-${char.id}`" shadow="hover" style="font-size: 13px; cursor: pointer" @click="openCharDetail(char)">
              <div style="display: flex; gap: 12px">
                <!-- 头像（竖版全身缩略图） -->
                <div style="flex-shrink: 0; width: 72px; height: 108px; border-radius: 6px; overflow: hidden; background: #f5f7fa; display: flex; align-items: center; justify-content: center"
                  @click.stop="previewImage(characterImageUrl(char))">
                  <img v-if="characterImageUrl(char)" :src="characterImageUrl(char)" style="width: 100%; height: 100%; object-fit: contain; background: #eee" @error="markImageBroken(char)" />
                  <el-icon v-else :size="28" color="#c0c4cc"><User /></el-icon>
                </div>
                <!-- 外貌信息 -->
                <div style="flex: 1; min-width: 0">
                  <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px">
                    <span style="font-weight: 600; font-size: 15px">{{ char.name }}</span>
                    <el-tag size="small" :type="char.role_type === 'protagonist' ? 'success' : char.role_type === 'antagonist' ? 'danger' : 'info'">
                      {{ { protagonist: '主角', antagonist: '反派', supporting: '配角', minor: '次要' }[char.role_type] || char.role_type }}
                    </el-tag>
                  </div>
                  <div style="font-size: 12px; color: #909399; margin-bottom: 4px">{{ char.age || '年龄未设定' }}</div>
                  <div style="font-size: 13px; color: #303133; line-height: 1.6; display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden">
                    {{ char.appearance || '暂无外貌描述' }}
                  </div>
                  <div style="display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap">
                    <el-button size="small" @click.stop="regenerateAppearance(char)" :loading="regeneratingAppearance">
                      重新生成外貌
                    </el-button>
                    <el-button size="small" type="primary" @click.stop="generateCharImage(char)" :loading="char._generating">
                      {{ char.image_url ? '重新生成画像' : '生成画像' }}
                    </el-button>
                  </div>
                </div>
              </div>
            </el-card>
          </div>
        </el-tab-pane>

        <el-tab-pane label="人物设定列表" name="profile">
          <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); gap: 16px">
            <el-card v-for="char in characters" :key="`profile-${char.id}`" shadow="never" style="font-size: 13px">
              <template #header>
                <div style="display: flex; justify-content: space-between; align-items: center">
                  <span style="font-weight: 600">{{ char.name }}</span>
                  <el-tag size="small" :type="char.role_type === 'protagonist' ? 'success' : char.role_type === 'antagonist' ? 'danger' : 'info'">
                    {{ { protagonist: '主角', antagonist: '反派', supporting: '配角', minor: '次要' }[char.role_type] || char.role_type }}
                  </el-tag>
                </div>
              </template>
              <el-descriptions :column="1" border size="small">
                <el-descriptions-item label="年龄">{{ char.age || '—' }}</el-descriptions-item>
                <el-descriptions-item label="身份">{{ char.role_description || '—' }}</el-descriptions-item>
                <el-descriptions-item label="性格">{{ char.personality || '—' }}</el-descriptions-item>
                <el-descriptions-item label="动机">{{ char.motivation || '—' }}</el-descriptions-item>
                <el-descriptions-item label="冲突">{{ char.conflict || '—' }}</el-descriptions-item>
                <el-descriptions-item label="爽点角色">{{ char.satisfaction_role || '—' }}</el-descriptions-item>
                <el-descriptions-item label="口头禅">{{ char.catchphrase || '—' }}</el-descriptions-item>
              </el-descriptions>
            </el-card>
          </div>
        </el-tab-pane>

        <el-tab-pane label="角色一致性 (v3)" name="consistency-v3">
          <CharacterConsistencyPanel :project-id="project.id" />
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <!-- 外貌详情对话框 -->
    <el-dialog v-model="showCharDetail" :title="currentChar ? `${currentChar.name} · 外貌详情` : '外貌详情'" width="560px">
      <div v-if="currentChar" style="display: flex; gap: 16px">
        <div v-if="characterImageUrl(currentChar)" style="flex-shrink: 0; width: 160px; cursor: pointer" @click="previewImage(characterImageUrl(currentChar))">
          <img :src="characterImageUrl(currentChar)" style="width: 100%; border-radius: 8px; object-fit: contain; background: #f5f7fa" @error="markImageBroken(currentChar)" />
        </div>
        <div style="flex: 1; min-width: 0">
          <el-descriptions :column="1" border size="small">
            <el-descriptions-item label="类型">
              <el-tag size="small" :type="currentChar.role_type === 'protagonist' ? 'success' : currentChar.role_type === 'antagonist' ? 'danger' : 'info'">
                {{ { protagonist: '主角', antagonist: '反派', supporting: '配角', minor: '次要' }[currentChar.role_type] || currentChar.role_type }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="年龄">{{ currentChar.age || '—' }}</el-descriptions-item>
            <el-descriptions-item label="外貌">{{ currentChar.appearance || '—' }}</el-descriptions-item>
          </el-descriptions>
        </div>
      </div>
      <template #footer>
        <el-button @click="showCharDetail = false">关闭</el-button>
        <el-button @click="regenerateAppearance(currentChar)" :loading="regeneratingAppearance">
          重新生成外貌
        </el-button>
        <el-button @click="generateCharImage(currentChar)" :loading="currentChar?._generating" type="primary">
          {{ currentChar?.image_url ? '重新生成画像' : '生成画像' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 图片预览 -->
    <el-dialog v-model="showImagePreview" :show-close="true" width="auto" style="max-width: 90vw">
      <img :src="previewImageUrl" style="width: 100%; max-height: 80vh; object-fit: contain" />
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api from '../api'
import { ElMessage, ElMessageBox } from 'element-plus'
import CharacterConsistencyPanel from '../components/character/CharacterConsistencyPanel.vue'

const route = useRoute()
const router = useRouter()
const id = Number(route.params.id)
const loading = ref(false)
const generating = ref(false)
const generatingChars = ref(false)
const generatingImages = ref(false)
const regeneratingAppearance = ref(false)
const regeneratingAllAppearances = ref(false)
const appearanceTask = ref<any>(null)
const project = ref<any>({})
const characters = ref<any[]>([])
const activeCharacterTab = ref('appearance')
const showImagePreview = ref(false)
const previewImageUrl = ref('')
const showCharDetail = ref(false)
const currentChar = ref<any>(null)

function previewImage(url: string) {
  if (!url) return
  previewImageUrl.value = url
  showImagePreview.value = true
}

function characterImageUrl(char: any) {
  if (!char || char._imageBroken) return ''
  return char.image_preview_url || char.image_url || ''
}

function markImageBroken(char: any) {
  if (!char) return
  char._imageBroken = true
}

function openCharDetail(char: any) {
  currentChar.value = char
  showCharDetail.value = true
}

const planData = computed(() => project.value.story_structure || {})
const episodes = ref<any[]>([])
const hasScripts = computed(() => episodes.value.some((ep: any) => ep.has_script))
const isComicProject = computed(() => project.value.production_mode === 'comic')
/** 已有剧本且已有骨架时不可覆盖；无骨架时可创作或从剧本反推 */
const canGeneratePlan = computed(
  () => !(hasScripts.value && !!project.value.story_structure),
)
const planDisabledReason = computed(() => {
  if (canGeneratePlan.value) return ''
  return '已有剧本与故事骨架，不能重新生成。如需重做请先删除剧本。'
})
/** 漫剧可直接写剧本；短剧需先有故事骨架（无骨架时可从已有剧本反推） */
const canEnterWorkshop = computed(
  () => isComicProject.value || !!project.value.story_structure,
)
const workshopDisabledReason = computed(() => {
  if (canEnterWorkshop.value) return ''
  if (hasScripts.value) return '请先点击「根据剧本生成故事骨架」，再进入工作台'
  return '请先生成故事骨架，或改用 AI 漫剧项目（漫剧可直接进剧本工作台）'
})

function goWorkshop() {
  router.push(`/workshop/${id}`)
}

function goAutopilot() {
  router.push({ path: '/autopilot', query: { project: String(id) } })
}

const statusLabel = (s: string) => {
  const map: Record<string, string> = { draft: '草稿', planning: '规划中', writing: '创作中', done: '已完成' }
  return map[s] || s
}

async function loadProject() {
  loading.value = true
  try {
    project.value = await api.get(`/projects/${id}`)
    const charList: any[] = await api.get(`/characters/project/${id}`)
    characters.value = charList.map((c: any) => ({ ...c, _generating: false }))
    episodes.value = await api.get(`/projects/${id}/episodes`)
  } finally {
    loading.value = false
  }
}

async function generatePlan() {
  generating.value = true
  try {
    const res: any = await api.post('/scripts/plan', { project_id: id })
    project.value.story_structure = res.story_plan
    if (res.source === 'scripts') {
      ElMessage.success('已根据剧本反推故事骨架！')
    } else {
      characters.value = []
      episodes.value = []
      ElMessage.success('故事骨架生成成功！')
    }
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '生成失败，请检查 AI 配置')
  } finally {
    generating.value = false
  }
}

async function generateCharacters() {
  if (characters.value.length > 0) {
    try {
      await ElMessageBox.confirm('重新生成角色会覆盖当前人物列表、外貌和画像关联，确定继续吗？', '确认重新生成角色', {
        confirmButtonText: '重新生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  generatingChars.value = true
  try {
    await api.post('/scripts/characters', { project_id: id })
    characters.value = await api.get(`/characters/project/${id}`)
    ElMessage.success('角色生成成功！')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '生成失败')
  } finally {
    generatingChars.value = false
  }
}

async function generateCharImage(char: any) {
  if (char?.image_url) {
    try {
      await ElMessageBox.confirm(`将重新生成「${char.name}」的画像，旧图会被替换。`, '确认重新生成画像', {
        confirmButtonText: '重新生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  char._generating = true
  try {
    const res: any = await api.post(`/characters/${char.id}/generate-image`)
    char.image_url = res.image_url
    char.image_preview_url = res.image_preview_url || res.image_url
    char._imageBroken = false
    ElMessage.success(`${char.name} 画像生成成功`)
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '画像生成失败')
  } finally {
    char._generating = false
  }
}

async function generateAllImages() {
  const existingCount = characters.value.filter((c: any) => c.image_url).length
  if (existingCount > 0) {
    try {
      await ElMessageBox.confirm(`已有 ${existingCount} 个角色存在画像，一键生成会替换它们。确定继续吗？`, '确认批量生成画像', {
        confirmButtonText: '继续生成',
        cancelButtonText: '取消',
        type: 'warning',
      })
    } catch {
      return
    }
  }
  generatingImages.value = true
  try {
    const res: any = await api.post(`/characters/project/${id}/generate-all-images`)
    ElMessage.success(`画像生成完成：${res.success}/${res.total}`)
    characters.value = (await api.get(`/characters/project/${id}`)).map((c: any) => ({ ...c, _generating: false }))
    if (res.errors && res.errors.length > 0) {
      ElMessage.warning(`部分失败：${res.errors.join('; ')}`)
    }
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '批量生成失败')
  } finally {
    generatingImages.value = false
  }
}

async function regenerateAllAppearances() {
  try {
    await ElMessageBox.confirm('将为所有角色重新生成外貌描述。已有画像不会自动更新，建议生成外貌后再一键生成画像。', '确认一键生成外貌', {
      confirmButtonText: '开始生成',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  regeneratingAllAppearances.value = true
  try {
    const res: any = await api.post(`/characters/project/${id}/regenerate-all-appearances/start`)
    appearanceTask.value = {
      id: res.task_id,
      status: 'running',
      total: res.total,
      done: 0,
      success: 0,
      errors: [],
      current: '准备生成外貌...',
      elapsed_seconds: 0,
    }
    pollAppearanceTask(res.task_id)
  } catch (e: any) {
    regeneratingAllAppearances.value = false
    ElMessage.error(e.response?.data?.detail || '一键生成外貌失败')
  }
}

function pollAppearanceTask(taskId: string) {
  const timer = setInterval(async () => {
    try {
      const task: any = await api.get(`/characters/appearance-task/${taskId}`)
      appearanceTask.value = task
      if (task.status === 'done') {
        clearInterval(timer)
        regeneratingAllAppearances.value = false
        ElMessage.success(`外貌生成完成：${task.success}/${task.total}`)
        characters.value = (await api.get(`/characters/project/${id}`)).map((c: any) => ({ ...c, _generating: false }))
        setTimeout(() => { appearanceTask.value = null }, 3000)
      } else if (task.status === 'failed') {
        clearInterval(timer)
        regeneratingAllAppearances.value = false
        ElMessage.error(task.errors?.join('；') || '一键生成外貌失败')
      }
    } catch (e: any) {
      clearInterval(timer)
      regeneratingAllAppearances.value = false
      ElMessage.error(e.response?.data?.detail || '查询外貌任务失败')
    }
  }, 1500)
}

async function regenerateAppearance(char: any) {
  if (!char) return
  try {
    await ElMessageBox.confirm(`将重新生成「${char.name}」的外貌描述，建议随后重新生成画像。`, '确认重新生成外貌', {
      confirmButtonText: '重新生成',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  regeneratingAppearance.value = true
  try {
    const res: any = await api.post(`/characters/${char.id}/regenerate-appearance`)
    char.appearance = res.appearance
    ElMessage.success(`${char.name} 外貌已更新`)
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '生成外貌失败')
  } finally {
    regeneratingAppearance.value = false
  }
}

onMounted(loadProject)
</script>
