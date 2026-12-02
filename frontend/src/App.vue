<template>
  <div v-loading="globalLoading" element-loading-text="处理中...">
    <router-view />
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { onLoadingChange } from './api'

const globalLoading = ref(false)
onLoadingChange((loading) => {
  globalLoading.value = loading
})
</script>

<style>
*,
*::before,
*::after {
  box-sizing: border-box;
}

body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
  background: #f5f7fa;
}
</style>
