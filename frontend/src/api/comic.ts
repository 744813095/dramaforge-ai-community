import api from '../api'

export interface CharacterReferenceGroup {
  character_id: number
  character_name: string
  role_type: string
  front: string | null
  left_profile: string | null
  right_profile: string | null
  expressions: Record<string, string>
  outfits: Record<string, string>
  identity_prompt: string
  missing: string[]
  ready: boolean
  ordered_urls: string[]
}

export interface CharacterReferenceGroupUpdate {
  front?: string | null
  left_profile?: string | null
  right_profile?: string | null
  expressions?: Record<string, string>
  outfits?: Record<string, string>
  identity_prompt?: string | null
}

export interface ComicCharacterReference {
  id: number
  name: string
  role_type: string | null
  image_url: string | null
  image_preview_url: string
  reference_group: CharacterReferenceGroup
}

export async function getProjectCharacters(projectId: number) {
  return api.get(`/characters/project/${projectId}`) as unknown as Promise<ComicCharacterReference[]>
}

export async function updateCharacterReferenceGroup(
  characterId: number,
  body: CharacterReferenceGroupUpdate,
) {
  return api.put(
    `/comic/characters/${characterId}/reference-group`,
    body,
  ) as unknown as Promise<CharacterReferenceGroup>
}

export async function getComicQuality(episodeId: number) {
  return api.get(`/comic/episodes/${episodeId}/quality`)
}

export async function getComicImageStatus(episodeId: number) {
  return api.get(`/comic/episodes/${episodeId}/images/status`)
}

export async function getPortraitStatus(projectId: number) {
  return api.get(`/comic/projects/${projectId}/portraits/status`)
}

export async function generatePortraits(projectId: number, body?: { character_ids?: number[] }) {
  return api.post(`/comic/projects/${projectId}/portraits/generate`, body || {})
}

export async function prepComicEpisode(episodeId: number, body?: { style?: string }) {
  return api.post(`/comic/episodes/${episodeId}/prep`, body || {})
}

export async function generateComicImages(
  episodeId: number,
  body?: { force?: boolean; shot_numbers?: number[] },
) {
  return api.post(`/comic/episodes/${episodeId}/images`, body || {})
}

export async function composeComicEpisode(
  episodeId: number,
  body?: {
    burn_subtitles?: boolean
    include_bgm?: boolean
    use_transitions?: boolean
    multi_voice?: boolean
    use_parallax?: boolean
  },
) {
  return api.post(`/comic/episodes/${episodeId}/compose`, body || {})
}

export async function syncBibleFromCharacters(projectId: number) {
  return api.post(`/comic/projects/${projectId}/bible/sync-from-characters`)
}

export async function repairComicPrep(
  episodeId: number,
  body?: { rebuild_image_prompts?: boolean; max_scene_transitions?: number },
) {
  return api.post(`/comic/episodes/${episodeId}/prep/repair`, body || {})
}

export async function getComicPublishPack(episodeId: number, useAi = false) {
  return api.get(`/comic/episodes/${episodeId}/publish-pack`, { params: { use_ai: useAi } })
}

export async function runComicAutopilot(
  episodeId: number,
  body?: {
    depth?: 'prep' | 'images' | 'compose' | 'full'
    skip_existing_images?: boolean
    profile?: 'preview' | 'publish'
    burn_subtitles?: boolean
    include_bgm?: boolean
    use_transitions?: boolean
    multi_voice?: boolean
    use_parallax?: boolean
    async_run?: boolean
  },
) {
  return api.post(`/comic/episodes/${episodeId}/autopilot`, body || { depth: 'full' })
}

export async function getComicProduction(projectId: number) {
  return api.get(`/comic/projects/${projectId}/production`)
}

export async function saveComicProduction(projectId: number, comic_production: Record<string, unknown>) {
  return api.put(`/comic/projects/${projectId}/production`, { comic_production })
}

export function comicProjectExportUrl(projectId: number, from = 1, to = 99) {
  return `/api/comic/projects/${projectId}/export.zip?from_episode=${from}&to_episode=${to}`
}

export async function checkEpisodeRelease(episodeId: number) {
  return api.get(`/release/episode/${episodeId}`)
}

export async function getComicDashboard(projectId?: number) {
  return api.get('/comic/dashboard', { params: projectId ? { project_id: projectId } : {} })
}

export function comicEpisodeExportUrl(episodeId: number) {
  return `/api/comic/episodes/${episodeId}/export.zip`
}

export function comicEpisodeVideoUrl(episodeId: number) {
  return `/storage/exports/comic_episode_${episodeId}/episode.mp4`
}

export async function getComicStoryboards(episodeId: number) {
  return api.get(`/comic/episodes/${episodeId}/storyboards`)
}

export async function getComicTask(taskId: string) {
  return api.get(`/comic/tasks/${taskId}`)
}

// ── IP 安全扫描 ──

export interface IPRiskFlag {
  original: string
  risk: 'LOW' | 'MEDIUM' | 'HIGH'
  category: string
  replacement: string
  source_ip: string | null
  context: string
}

export interface IPScanResult {
  original_text: string
  safe_text: string
  flags: IPRiskFlag[]
  high_count: number
  medium_count: number
}

export async function scanScriptIP(text: string, replaceHigh = true, replaceMedium = false): Promise<IPScanResult> {
  return api.post('/comic/ip-safe/scan', {
    text,
    replace_high: replaceHigh,
    replace_medium: replaceMedium,
  })
}
