/**
 * 分镜 → Agnes Video 2.5 三段式提示词 — 前端客户端。
 *
 * 与后端 backend/app/api/video.py 对齐：
 * - POST /video/build-agnes-prompt       单分镜编译（可落库）
 * - POST /video/batch-agnes-prompts      整集批量编译
 */
import api from './index'

export type AgnesAspect = '9:16' | '16:9' | '1:1'

export interface BuildAgnesPromptBody {
  storyboard_id: number
  style?: string
  aspect_ratio?: AgnesAspect
  no_bgm?: boolean
  no_readable_text?: boolean
  persist?: boolean
  force?: boolean
}

export interface BuildAgnesPromptResult {
  storyboard_id: number
  shot_number: number
  prompt: string
  word_count: number
  format: string
  reused: boolean
  persisted: boolean
}

export interface BatchAgnesPromptsBody {
  episode_id: number
  style?: string
  aspect_ratio?: AgnesAspect
  no_bgm?: boolean
  no_readable_text?: boolean
  persist?: boolean
  force?: boolean
  start_shot?: number | null
  end_shot?: number | null
}

export interface BatchAgnesPromptsResult {
  episode_id: number
  format: string
  count: number
  reused_count: number
  items: Omit<BuildAgnesPromptResult, 'format' | 'persisted'>[]
}

export const videoAgnesApi = {
  /** 为单个分镜编译 Agnes 三段式提示词 */
  build: (body: BuildAgnesPromptBody) =>
    api.post<BuildAgnesPromptResult>('/video/build-agnes-prompt', {
      style: '写实电影质感',
      aspect_ratio: '9:16',
      no_bgm: true,
      no_readable_text: true,
      persist: true,
      force: false,
      ...body,
    }),

  /** 为一集所有分镜批量编译 */
  buildBatch: (body: BatchAgnesPromptsBody) =>
    api.post<BatchAgnesPromptsResult>('/video/batch-agnes-prompts', {
      style: '写实电影质感',
      aspect_ratio: '9:16',
      no_bgm: true,
      no_readable_text: true,
      persist: true,
      force: false,
      ...body,
    }),
}

export default videoAgnesApi
