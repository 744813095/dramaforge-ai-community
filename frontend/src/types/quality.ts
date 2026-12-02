export type QualityDomain = 'comic' | 'knowledge_video'
export type ReviewStatus = 'pending' | 'accepted' | 'regenerate_requested' | 'abandoned'
export type FindingSeverity = 'info' | 'warning' | 'blocking'
export type ReviewActionName = 'accept' | 'regenerate' | 'switch_model' | 'edit_prompt' | 'abandon'

export type JsonPrimitive = string | number | boolean | null
export type JsonValue = JsonPrimitive | JsonValue[] | { [key: string]: JsonValue }
export type JsonObject = { [key: string]: JsonValue }

export interface PublicArtifact {
  id: string
  job_id: string
  shot_id: string | null
  kind: string
  parent_version_id: string | null
  provider: string | null
  model: string | null
  model_version: string | null
  dependency_ids: JsonValue[]
  media_fingerprint: string | null
  estimated_cost: number | null
  actual_cost: number | null
  retry_reason: string | null
  is_current: boolean
  is_stale: boolean
  status: string
  created_at: string
  url?: string
}

export interface ReviewFinding {
  id: string
  artifact_version_id: string
  shot_id: string | null
  code: string
  severity: FindingSeverity
  detector: string
  payload: JsonObject
  blocks_publish: boolean
  created_at: string
}

export interface ReviewResolution {
  action?: ReviewActionName
  strategy?: string
  artifact_version_id?: string
  provider_config_id?: number
}

export interface QualityReviewItem {
  id: string
  job_id: string
  domain: QualityDomain
  shot_id: string | null
  status: ReviewStatus
  current_artifact_id: string
  candidate_artifact_ids: string[]
  finding_ids: string[]
  current_artifact: PublicArtifact
  candidate_artifacts: PublicArtifact[]
  findings: ReviewFinding[]
  retry_count: number
  accumulated_cost: number
  last_failure_reason: string | null
  resume_from: string
  resolution: ReviewResolution | null
  created_at: string
  resolved_at: string | null
}

export type ReviewActionPayload =
  | { action: 'accept'; artifact_version_id: string }
  | { action: 'regenerate' }
  | { action: 'switch_model'; provider_config_id: number }
  | { action: 'edit_prompt'; prompt: string }
  | { action: 'abandon' }

export interface FinalReportFinding {
  code: string
  severity: FindingSeverity
  domain: QualityDomain
  shot_id: string | null
  time_range: [number, number] | null
  detector: string
  score: number | null
  threshold: number | null
  message: string
  evidence: JsonObject
  suggested_action: string
  blocks_publish: boolean
}

export interface FinalMediaReport {
  job_id: string
  artifact_version_id: string
  domain: QualityDomain
  media: JsonObject
  captions: {
    burned: boolean
    spoken_duration: number
    covered_duration: number
    safe_region_ok: boolean
    cue_count: number
    coverage: number
    manifest_path?: string | null
  }
  findings: FinalReportFinding[]
  dimensions: Record<string, number>
  delivery_score: number
  grade: 'A' | 'B' | 'C' | 'D'
  hard_gates_passed: boolean
  publishable: boolean
  detector_versions: Record<string, string>
}
