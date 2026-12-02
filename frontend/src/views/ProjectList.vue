<template>
  <div class="project-list-page">
    <div class="page-head">
      <h2>我的项目</h2>
      <el-button type="primary" @click="showCreateDialog = true">
        <el-icon><Plus /></el-icon> 新建项目
      </el-button>
    </div>

    <el-row :gutter="20" class="project-grid" v-loading="loading">
      <el-col :xs="24" :sm="12" :lg="8" v-for="p in projects" :key="p.id" class="project-col">
        <el-card shadow="hover" style="cursor: pointer" @click="$router.push(`/project/${p.id}`)">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span style="font-weight: 600; font-size: 16px">{{ p.title }}</span>
              <el-tag size="small" :type="statusType(p.status)">{{ statusLabel(p.status) }}</el-tag>
            </div>
          </template>
          <p style="color: #999; font-size: 13px; margin: 0">
            {{ p.genre || '未设定' }} · {{ p.total_episodes }}集 · {{ p.audience }}
          </p>
          <p style="color: #bbb; font-size: 12px; margin: 8px 0 0">
            {{ p.updated_at?.slice(0, 10) }}
          </p>
        </el-card>
      </el-col>
    </el-row>

    <el-empty v-if="!loading && projects.length === 0" description="还没有项目，点击右上角新建" />

    <!-- 新建对话框 -->
    <el-dialog v-model="showCreateDialog" title="新建短剧项目" width="520px">
      <el-form :model="form" label-width="80px">
        <el-form-item label="剧名" required>
          <el-input v-model="form.title" placeholder="给你的短剧起个名字" />
        </el-form-item>
        <el-form-item label="题材">
          <el-select v-model="form.genre" placeholder="选择题材" style="width: 100%">
            <el-option-group label="热门题材">
              <el-option label="都市情感" value="都市情感" />
              <el-option label="霸道总裁" value="霸道总裁" />
              <el-option label="甜宠" value="甜宠" />
              <el-option label="重生穿越" value="重生穿越" />
              <el-option label="战神归来" value="战神归来" />
              <el-option label="古装宫廷" value="古装宫廷" />
            </el-option-group>
            <el-option-group label="更多题材">
              <el-option label="励志逆袭" value="励志逆袭" />
              <el-option label="家庭伦理" value="家庭伦理" />
              <el-option label="萌宝" value="萌宝" />
              <el-option label="悬疑探案" value="悬疑探案" />
              <el-option label="软科幻" value="软科幻" />
              <el-option label="校园青春" value="校园青春" />
            </el-option-group>
            <el-option-group label="组合题材">
              <el-option label="战神+萌宝" value="战神+萌宝" />
              <el-option label="重生+复仇" value="重生+复仇" />
              <el-option label="总裁+甜宠" value="总裁+甜宠" />
            </el-option-group>
          </el-select>
        </el-form-item>
        <el-form-item label="受众">
          <el-radio-group v-model="form.audience">
            <el-radio-button value="女频">女频</el-radio-button>
            <el-radio-button value="男频">男频</el-radio-button>
            <el-radio-button value="全年龄">全年龄</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="基调">
          <el-radio-group v-model="form.tone">
            <el-radio-button value="爽燃">爽燃</el-radio-button>
            <el-radio-button value="甜虐">甜虐</el-radio-button>
            <el-radio-button value="搞笑">搞笑</el-radio-button>
            <el-radio-button value="暗黑">暗黑</el-radio-button>
            <el-radio-button value="温情">温情</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="结局">
          <el-radio-group v-model="form.ending_type">
            <el-radio-button value="大团圆">大团圆</el-radio-button>
            <el-radio-button value="开放式">开放式</el-radio-button>
            <el-radio-button value="反转式">反转式</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="集数">
          <el-slider v-model="form.total_episodes" :min="20" :max="100" :step="10" show-stops />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showCreateDialog = false">取消</el-button>
        <el-button type="primary" @click="createProject" :loading="creating">创建并进入</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import api from '../api'
import { ElMessage } from 'element-plus'

const router = useRouter()
const loading = ref(false)
const creating = ref(false)
const projects = ref<any[]>([])
const showCreateDialog = ref(false)

const form = ref({
  title: '',
  genre: '都市情感',
  audience: '女频',
  tone: '爽燃',
  ending_type: '大团圆',
  total_episodes: 60,
})

const statusLabel = (s: string) => {
  const map: Record<string, string> = { draft: '草稿', planning: '规划中', writing: '创作中', recording: '录制中', done: '已完成' }
  return map[s] || s
}
const statusType = (s: string) => {
  const map: Record<string, string> = { draft: 'info', planning: 'warning', writing: '', done: 'success' }
  return map[s] || 'info'
}

async function loadProjects() {
  loading.value = true
  try {
    projects.value = await api.get('/projects')
  } finally {
    loading.value = false
  }
}

async function createProject() {
  if (!form.value.title) return ElMessage.warning('请输入剧名')
  creating.value = true
  try {
    const res: any = await api.post('/projects', form.value)
    ElMessage.success('创建成功！')
    showCreateDialog.value = false
    router.push(`/project/${res.id}`)
  } catch (e: any) {
    ElMessage.error('创建失败')
  } finally {
    creating.value = false
  }
}

onMounted(loadProjects)
</script>

<style scoped>
.project-list-page {
  min-width: 0;
}

.page-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.page-head h2 {
  margin: 0;
  font-size: 24px;
}

.project-grid {
  margin-top: 20px;
}

.project-col {
  margin-bottom: 20px;
}

@media (max-width: 720px) {
  .page-head {
    align-items: stretch;
    flex-direction: column;
  }

  .page-head h2 {
    font-size: 22px;
  }
}
</style>
