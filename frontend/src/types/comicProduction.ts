export type ComicStageName = 'script' | 'storyboard' | 'images' | 'clips' | 'compose'
export type ClipMode = 'local' | 'ai'

export interface ComicProductionRun {
  id: string
  episode_id: number
  stage: ComicStageName
  mode?: ClipMode | null
  status: string
  scope: string
  progress: number
  total_count: number
  completed_count: number
  failed_count: number
  current_item?: string | null
  output_summary?: Record<string, any> | null
  error_code?: string | null
  error_message?: string | null
  error_detail?: string | null
  error_context?: Record<string, any>
  log_events?: Array<Record<string, any>>
}

export interface ComicStageState {
  stage: ComicStageName
  status: string
  completed_count: number
  total_count: number
  missing_count: number
  failed_count: number
  latest_run?: ComicProductionRun | null
}

export interface ComicProductionState {
  episode_id: number
  stages: Record<ComicStageName, ComicStageState>
  active_run?: ComicProductionRun | null
  shots: Array<{
    storyboard_id: number
    shot_number: number
    image_url?: string
    video_url?: string
    status: string
    duration?: number
    /** Present when shot is held for quality review (not a transport failure). */
    quality_review?: boolean
    score?: number
    issue_codes?: string[]
    candidate_count?: number
  }>
  final_video_url?: string | null
  review_count?: number
}
