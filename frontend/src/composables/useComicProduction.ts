import { onUnmounted, ref, watch, type Ref } from 'vue'
import { cancelProductionRun, loadProductionRun, loadProductionState, retryProductionRun, startStageRun, type StageRunRequest } from '../api/comicProduction'
import type { ClipMode, ComicProductionRun, ComicProductionState, ComicStageName } from '../types/comicProduction'
import { displayedRunForStage, focusStageForError, hasPendingAiClips } from '../utils/comicProduction.mjs'

export function useComicProduction(episodeId: Ref<number | null>) {
  const productionState = ref<ComicProductionState | null>(null)
  const activeRun = ref<ComicProductionRun | null>(null)
  const selectedStage = ref<ComicStageName>('script')
  const clipMode = ref<ClipMode>('local')
  const loading = ref(false)
  const loadError = ref('')
  let timer: ReturnType<typeof setInterval> | null = null

  const stopPolling = () => { if (timer) clearInterval(timer); timer = null }
  const refresh = async (managePolling = true) => {
    if (!episodeId.value) { productionState.value = null; return }
    loading.value = true
    try {
      productionState.value = await loadProductionState(episodeId.value)
      loadError.value = ''
      if (productionState.value.active_run) selectedStage.value = productionState.value.active_run.stage
      activeRun.value = displayedRunForStage(productionState.value, selectedStage.value)
      if (managePolling) {
        if (productionState.value.active_run) startPolling(productionState.value.active_run.id)
        else if (hasPendingAiClips(productionState.value)) startAssetPolling()
      }
    } catch (error: any) {
      productionState.value = null
      activeRun.value = null
      loadError.value = error?.response?.status === 404
        ? '分步生产接口尚未加载，请重启后端服务'
        : (error?.response?.data?.detail?.message || error?.message || '生产状态加载失败')
    } finally { loading.value = false }
  }
  const startPolling = (runId: string) => {
    stopPolling()
    timer = setInterval(async () => {
      const run = await loadProductionRun(runId)
      activeRun.value = run
      if (!['queued', 'running'].includes(run.status)) {
        stopPolling()
        if (['failed', 'partial'].includes(run.status)) selectedStage.value = (focusStageForError(run) || run.stage) as ComicStageName
        await refresh()
      }
    }, 2000)
  }
  const startAssetPolling = () => {
    stopPolling()
    timer = setInterval(async () => {
      await refresh(false)
      if (!hasPendingAiClips(productionState.value)) stopPolling()
    }, 3000)
  }
  const runStage = async (stage: ComicStageName, request: StageRunRequest = {}) => {
    if (!episodeId.value) return
    selectedStage.value = stage
    const body = { scope: 'missing', ...request, ...(stage === 'clips' ? { mode: request.mode || clipMode.value } : {}) }
    activeRun.value = await startStageRun(episodeId.value, stage, body)
    startPolling(activeRun.value.id)
    await refresh()
  }
  const retryRun = async () => {
    if (!activeRun.value) return
    activeRun.value = await retryProductionRun(activeRun.value.id)
    startPolling(activeRun.value.id)
  }
  const cancelRun = async () => { if (activeRun.value) activeRun.value = await cancelProductionRun(activeRun.value.id) }

  watch(episodeId, () => refresh(), { immediate: true })
  watch(selectedStage, (stage) => {
    activeRun.value = displayedRunForStage(productionState.value, stage)
  })
  onUnmounted(stopPolling)
  return { productionState, activeRun, selectedStage, clipMode, loading, loadError, refresh, runStage, retryRun, cancelRun, stopPolling }
}
