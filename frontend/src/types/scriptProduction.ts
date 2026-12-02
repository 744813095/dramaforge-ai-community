export type ScriptStageName = 'script' | 'storyboard' | 'images' | 'clips' | 'compose'

export interface ScriptStageState {
  stage: ScriptStageName
  status: string
  completed_count: number
  total_count: number
  missing_count: number
  failed_count: number
  latest_run?: ScriptProductionRun | null
}

export interface ScriptProductionRun {
  id: string
  stage: ScriptStageName
  status: string
  progress: number
  total_count: number
  completed_count: number
  failed_count: number
  current_item?: string | null
  error_message?: string | null
  log_events?: Array<{ level: string; message: string }>
}

export interface ScriptProductionState {
  episode_number: number
  stages: Record<ScriptStageName, ScriptStageState>
  active_run?: ScriptProductionRun | null
  final_video_url?: string | null
}

export const SCRIPT_STAGE_ORDER: ScriptStageName[] = [
  'script',
  'storyboard',
  'images',
  'clips',
  'compose',
]

export const SCRIPT_STAGE_TITLES: Record<ScriptStageName, string> = {
  script: '剧本',
  storyboard: '分镜',
  images: '分镜图',
  clips: '镜头视频',
  compose: '合成成片',
}
