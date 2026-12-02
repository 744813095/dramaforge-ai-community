<template>
  <el-container class="app-shell">
    <el-aside width="220px" class="app-aside">
      <div class="brand-block">
        <div class="brand-name">DramaForge</div>
        <div class="brand-subtitle">AI 短剧创作平台</div>
      </div>
      <el-menu
        :default-active="route.path"
        router
        background-color="#1a1a2e"
        text-color="#ccc"
        active-text-color="#409eff"
        class="side-menu"
      >
        <el-menu-item index="/">
          <el-icon><DataBoard /></el-icon>
          <span>仪表盘</span>
        </el-menu-item>
        <el-menu-item index="/feed">
          <el-icon><VideoPlay /></el-icon>
          <span>精选视频流</span>
        </el-menu-item>
        <el-menu-item index="/autopilot">
          <el-icon><MagicStick /></el-icon>
          <span>AI 导演台</span>
        </el-menu-item>
        <el-menu-item index="/ai-video">
          <el-icon><VideoCamera /></el-icon>
          <span>AI 知识视频</span>
        </el-menu-item>
        <el-menu-item index="/agnes-prompt">
          <el-icon><EditPen /></el-icon>
          <span>Agnes 提示词工坊</span>
        </el-menu-item>
        <el-menu-item index="/projects">
          <el-icon><Film /></el-icon>
          <span>项目管理</span>
        </el-menu-item>
        <el-menu-item index="/comic">
          <el-icon><Picture /></el-icon>
          <span>AI 漫剧</span>
        </el-menu-item>
        <el-menu-item index="/quality-review">
          <el-icon><WarningFilled /></el-icon>
          <span>异常镜头复核</span>
        </el-menu-item>
        <el-menu-item index="/settings">
          <el-icon><Setting /></el-icon>
          <span>AI 配置</span>
        </el-menu-item>
      </el-menu>
    </el-aside>

    <el-main class="main-area">
      <router-view />
    </el-main>
  </el-container>
</template>

<script setup lang="ts">
import { useRoute } from 'vue-router'
const route = useRoute()
</script>

<style scoped>
.app-shell {
  min-height: 100vh;
  background: #f5f7fa;
}

.app-aside {
  color: #fff;
  background: #1a1a2e;
}

.brand-block {
  padding: 20px 16px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.1);
}

.brand-name {
  font-size: 20px;
  font-weight: 700;
  letter-spacing: 0;
}

.brand-subtitle {
  margin-top: 4px;
  color: #aaa;
  font-size: 12px;
}

.side-menu {
  border-right: none;
}

.main-area {
  min-width: 0;
  padding: 24px;
  background: #f5f7fa;
}

@media (max-width: 720px) {
  .app-shell {
    display: flex;
    flex-direction: column;
  }

  .app-aside {
    width: 100% !important;
    flex: 0 0 auto;
  }

  .brand-block {
    padding: 14px 16px 10px;
  }

  .brand-name {
    font-size: 18px;
  }

  .side-menu {
    display: flex;
    width: 100%;
    overflow-x: auto;
    overflow-y: hidden;
    white-space: nowrap;
  }

  :deep(.side-menu .el-menu-item) {
    flex: 0 0 auto;
    height: 44px;
    padding: 0 14px;
  }

  .main-area {
    width: 100%;
    padding: 16px;
  }
}
</style>
