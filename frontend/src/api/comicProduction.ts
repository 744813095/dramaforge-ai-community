import api from '../api'
import type { ClipMode, ComicProductionRun, ComicProductionState, ComicStageName } from '../types/comicProduction'

export interface StageRunRequest {
  scope?: 'all' | 'missing' | 'failed' | 'selected'
  mode?: ClipMode
  shot_numbers?: number[]
  options?: Record<string, unknown>
}

export const loadProductionState = (episodeId: number) =>
  api.get(`/comic/episodes/${episodeId}/production-state`) as Promise<ComicProductionState>

export const startStageRun = (episodeId: number, stage: ComicStageName, body: StageRunRequest) =>
  api.post(`/comic/episodes/${episodeId}/stages/${stage}/runs`, body) as Promise<ComicProductionRun>

export const loadProductionRun = (runId: string) =>
  api.get(`/comic/production-runs/${runId}`) as Promise<ComicProductionRun>

export const cancelProductionRun = (runId: string) =>
  api.post(`/comic/production-runs/${runId}/cancel`) as Promise<ComicProductionRun>

export const retryProductionRun = (runId: string) =>
  api.post(`/comic/production-runs/${runId}/retry`) as Promise<ComicProductionRun>
