// 角色一致性 (v3) 前端类型 —— 严格对齐后端 P0-B / P0-C 响应结构
// 参考 backend/app/api/schemas/character_consistency.py + media_artifacts.py

export type ViewType = 'front' | 'side' | 'back' | 'face45'

export type SheetPhase =
  | 'none'
  | 'queued'
  | 'generating'
  | 'pending_confirm'
  | 'confirmed'
  | 'failed'

export type ViewState =
  | 'candidate'
  | 'accepted'
  | 'historical'
  | 'rejected'
  | 'stale_dependency'
  | 'failed'

export type FacePresenceStatus =
  | 'unchecked'
  | 'pending'
  | 'detected'
  | 'no_face'
  | 'unavailable'

export type FaceAnchorStatus =
  | 'none'
  | 'pending'
  | 'partial_ready'
  | 'ready'
  | 'unavailable'

export type EmbeddingStatus =
  | 'pending'
  | 'ready'
  | 'extract_failed'
  | 'unavailable'
  | 'invalid'

export interface CharacterView {
  id: string
  character_id: number
  sheet_revision: number
  view_type: ViewType
  attempt: number
  state: ViewState
  based_on_view_id: string | null
  artifact_id: string | null
  url: string | null
  thumbnail_url: string | null
  asset_sha256: string | null
  face_presence_status: FacePresenceStatus
  row_version: number
  task_id: number | null
  created_at: string
  decided_at: string | null
  prompt: string | null
}

export interface CharacterViewSlot {
  view_type: ViewType
  current: CharacterView | null
  candidate: CharacterView | null
  history: CharacterView[]
  history_count: number
}

export interface CharacterViewsResponse {
  character_id: number
  sheet_revision: number
  sheet_row_version: number
  sheet_phase: SheetPhase
  views: Record<string, CharacterViewSlot>
}

export interface FaceEmbedding {
  id: number
  character_id: number
  sheet_revision: number
  source_view_id: string | null
  source_view_type: ViewType | null
  source_asset_sha256: string | null
  model: string
  dim: number
  endian: 'little'
  status: EmbeddingStatus
  quality: Record<string, unknown> | null
  embedding_present: boolean
  created_at: string
}

export interface FaceEmbeddingStatus {
  character_id: number
  sheet_revision: number
  face_anchor_status: FaceAnchorStatus
  model: string
  anchors: FaceEmbedding[]
}

export interface ArtifactSummary {
  id: string
  kind: string
  source_op: string | null
  refs_count: number
  refs_hash: string | null
  status: string
  created_at: string
  finalized_at: string | null
}

export interface ConsistencyCharacter {
  id: number
  name: string
  role_type: string | null
  age: string | null
  appearance: string | null
  image_url: string | null
  image_preview_url: string
  sheet_phase: SheetPhase
  sheet_revision: number
  sheet_row_version: number
  face_anchor_status: FaceAnchorStatus
  sheet_locked_at: string | null
  // 前端注入的运行时字段
  _views?: CharacterViewsResponse | null
  _embeddings?: FaceEmbeddingStatus | null
  _artifact?: ArtifactSummary | null
  _busy?: boolean
}
