/**
 * Agnes Video 2.5 提示词模板 — 前端客户端。
 *
 * 与后端 backend/app/api/agnes_prompt.py 对齐：
 * - POST /agnes-prompt/preview        单条预览
 * - POST /agnes-prompt/preview-batch  批量预览
 * - GET  /agnes-prompt/presets        列出预设
 * - GET  /agnes-prompt/skeleton       空模板 + 可用标签
 */
import api from './index'

export type AgnesMode = 'multimodal' | 'image_to_video' | 'text_only'
export type AgnesAspect = '9:16' | '16:9' | '1:1'
export type AgnesMaterialKind = 'image' | 'video' | 'audio'

export interface AgnesMaterial {
  index: number
  kind: AgnesMaterialKind
  role: string
  description?: string
  is_keyframe_head?: boolean
  is_keyframe_tail?: boolean
  audio_lyrics?: string
}

export interface AgnesShot {
  start_sec: number
  end_sec: number
  scale?: string
  camera?: string
  action?: string
  dialogue?: string
  dialogue_is_offscreen?: boolean
  continues_from_prev?: boolean
  sound?: string
  no_bgm?: boolean
}

export interface AgnesPromptRequest {
  mode: AgnesMode
  duration_sec: number
  aspect_ratio: AgnesAspect
  style?: string
  is_one_cut?: boolean
  subject?: string
  location?: string
  event?: string
  camera_special?: string
  materials: AgnesMaterial[]
  shots: AgnesShot[]
  no_bgm?: boolean
  no_readable_text?: boolean
  no_extra_people?: boolean
  extras?: string[]
  label?: string
}

export interface AgnesPromptResponse {
  prompt: string
  mode: AgnesMode
  duration_sec: number
  aspect_ratio: AgnesAspect
  fingerprint: string
  word_count: number
}

export interface AgnesPreset {
  key: string
  label: string
  style: string
  aspect_ratio: AgnesAspect
  is_one_cut: boolean
  no_bgm: boolean
  description: string
}

export interface AgnesSkeleton {
  materials: AgnesMaterial[]
  shots: AgnesShot[]
  shot_scales: string[]
  camera_moves: string[]
  material_roles: string[]
  presets: AgnesPreset[]
}

export const agnesPromptApi = {
  presets: () => api.get<AgnesPreset[]>('/agnes-prompt/presets'),
  skeleton: () => api.get<AgnesSkeleton>('/agnes-prompt/skeleton'),
  preview: (req: AgnesPromptRequest) =>
    api.post<AgnesPromptResponse>('/agnes-prompt/preview', req),
  previewBatch: (items: AgnesPromptRequest[]) =>
    api.post<{ items: AgnesPromptResponse[] }>(
      '/agnes-prompt/preview-batch',
      { items },
    ),
}

export default agnesPromptApi
