import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      component: () => import('./views/Layout.vue'),
      children: [
        { path: '', name: 'dashboard', component: () => import('./views/Dashboard.vue') },
        { path: 'feed', name: 'selected-feed', component: () => import('./views/SelectedFeed.vue') },
        { path: 'autopilot', name: 'autopilot', component: () => import('./views/AutoPilot.vue') },
        { path: 'ai-video', name: 'ai-knowledge-video', component: () => import('./views/AiKnowledgeVideo.vue') },
        { path: 'agnes-prompt', name: 'agnes-prompt', component: () => import('./views/AgnesPromptBuilder.vue') },
        { path: 'projects', name: 'projects', component: () => import('./views/ProjectList.vue') },
        { path: 'comic', name: 'comic-studio', component: () => import('./views/ComicStudio.vue') },
        { path: 'quality-review', name: 'quality-review', component: () => import('./views/QualityReviewQueue.vue') },
        { path: 'project/:id', name: 'project-detail', component: () => import('./views/ProjectDetail.vue') },
        { path: 'workshop/:id', name: 'script-workshop', component: () => import('./views/ScriptWorkshop.vue') },
        { path: 'settings', name: 'settings', component: () => import('./views/Settings.vue') },
      ],
    },
  ],
})

export default router
