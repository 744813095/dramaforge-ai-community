<template>
  <el-dialog v-model="visible" title="剧本 IP 安全扫描" width="720px" @close="onClose">
    <div v-if="!result">
      <el-form label-position="top">
        <el-form-item label="待扫描文本">
          <el-input
            v-model="inputText"
            type="textarea"
            :rows="8"
            placeholder="把剧本粘进来，自动检测知名 IP 关键词..."
          />
        </el-form-item>
        <el-form-item>
          <el-checkbox v-model="replaceHigh">替换 HIGH 风险（默认）</el-checkbox>
          <el-checkbox v-model="replaceMedium">替换 MEDIUM 风险</el-checkbox>
        </el-form-item>
      </el-form>
      <div class="actions">
        <el-button type="primary" :loading="scanning" @click="runScan">
          开始扫描
        </el-button>
      </div>
    </div>

    <div v-else class="scan-result">
      <el-alert
        v-if="result.high_count > 0"
        type="error"
        :closable="false"
        :title="`检测到 ${result.high_count} 个高风险 IP 关键词`"
        show-icon
      />
      <el-alert
        v-else-if="result.medium_count > 0"
        type="warning"
        :closable="false"
        :title="`检测到 ${result.medium_count} 个中风险关键词，建议关注`"
        show-icon
      />
      <el-alert
        v-else
        type="success"
        :closable="false"
        title="未检测到风险 IP"
        show-icon
      />

      <div v-if="result.flags.length > 0" class="flag-list">
        <h4>检测到的关键词：</h4>
        <el-table :data="result.flags" stripe size="small">
          <el-table-column prop="original" label="原文" width="100" />
          <el-table-column label="风险" width="80">
            <template #default="{ row }">
              <el-tag
                :type="row.risk === 'HIGH' ? 'danger' : row.risk === 'MEDIUM' ? 'warning' : 'info'"
                size="small"
              >
                {{ row.risk }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="source_ip" label="来源 IP" width="120" />
          <el-table-column prop="replacement" label="替换词" width="100" />
          <el-table-column prop="context" label="上下文" />
        </el-table>
      </div>

      <div v-if="result.safe_text !== result.original_text" class="safe-text">
        <h4>改写后：</h4>
        <el-input
          v-model="result.safe_text"
          type="textarea"
          :rows="6"
          readonly
        />
        <el-button-group class="copy-btn">
          <el-button size="small" @click="copySafeText">复制改写文本</el-button>
          <el-button size="small" @click="reset">重新扫描</el-button>
        </el-button-group>
      </div>
      <div v-else class="copy-btn">
        <el-button size="small" @click="reset">重新扫描</el-button>
      </div>
    </div>
  </el-dialog>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { scanScriptIP, type IPScanResult } from '../../api/comic'

const props = defineProps<{ modelValue: boolean; initialText?: string }>()
const emit = defineEmits<{
  (e: 'update:modelValue', val: boolean): void
  (e: 'apply', text: string): void
}>()

const visible = ref(props.modelValue)
const inputText = ref(props.initialText || '')
const replaceHigh = ref(true)
const replaceMedium = ref(false)
const scanning = ref(false)
const result = ref<IPScanResult | null>(null)

watch(() => props.modelValue, (v) => {
  visible.value = v
  if (v && !inputText.value && props.initialText) {
    inputText.value = props.initialText
  }
})
watch(() => props.initialText, (v) => {
  if (!result.value) inputText.value = v || ''
})
watch(visible, (v) => emit('update:modelValue', v))

async function runScan() {
  if (!inputText.value.trim()) {
    ElMessage.warning('请输入待扫描文本')
    return
  }
  scanning.value = true
  try {
    result.value = await scanScriptIP(inputText.value, replaceHigh.value, replaceMedium.value)
  } catch (e: any) {
    ElMessage.error(`扫描失败：${e?.message || e}`)
  } finally {
    scanning.value = false
  }
}

function copySafeText() {
  if (result.value) {
    navigator.clipboard.writeText(result.value.safe_text)
    ElMessage.success('已复制到剪贴板')
    emit('apply', result.value.safe_text)
  }
}

function reset() {
  result.value = null
}

function onClose() {
  result.value = null
}
</script>

<style scoped>
.actions {
  display: flex;
  justify-content: flex-end;
}
.scan-result {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.flag-list h4, .safe-text h4 {
  margin: 12px 0 8px;
  font-size: 14px;
}
.copy-btn {
  margin-top: 8px;
}
</style>
