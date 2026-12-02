import type {
  ScriptProductionRun,
  ScriptProductionState,
  ScriptStageName,
  ScriptStageState,
} from '../types/scriptProduction'
import { SCRIPT_STAGE_ORDER } from '../types/scriptProduction'

type EpisodeLike = {
  episode_number: number
  script_content?: string | null
  outline?: string | null
} | null

type ShotLike = {
  video_url?: string | null
  first_frame_image?: string | null
  last_frame_image?: string | null
  status?: string
  _generating?: boolean
  _generatingFrames?: boolean
}

type TaskLike = {
  id?: string
  status?: string
  total?: number
  done?: number
  current?: string
  error?: string | null
  elapsed_seconds?: number
} | null

function stageBase(
  stage: ScriptStageName,
  status: string,
  completed: number,
  total: number,
  failed = 0,
): ScriptStageState {
  return {
    stage,
    status,
    completed_count: completed,
    total_count: total,
    missing_count: Math.max(0, total - completed),
    failed_count: failed,
  }
}

function progressOf(task: TaskLike): number {
  if (!task) return 0
  if (task.status === 'done') return 100
  if (task.status === 'failed') return 0
  const total = Number(task.total || 0)
  const done = Number(task.done || 0)
  if (total > 0) return Math.max(1, Math.min(99, Math.round((done / total) * 100)))
  return task.status === 'running' ? 35 : 0
}

function runFromTask(stage: ScriptStageName, task: TaskLike): ScriptProductionRun | null {
  if (!task?.id && task?.status !== 'running') return null
  if (!task) return null
  const status = task.status === 'done'
    ? 'succeeded'
    : task.status === 'failed'
      ? 'failed'
      : task.status === 'running'
        ? 'running'
        : task.status || 'queued'
  return {
    id: String(task.id || `${stage}-local`),
    stage,
    status,
    progress: progressOf(task),
    total_count: Number(task.total || 1),
    completed_count: Number(task.done || 0),
    failed_count: task.status === 'failed' ? 1 : 0,
    current_item: task.current || null,
    error_message: task.error || null,
    log_events: task.current
      ? [{ level: 'info', message: task.current }]
      : [],
  }
}

function shotHasFrames(shot: ShotLike): boolean {
  return Boolean(shot.first_frame_image)
}

export function buildScriptProductionState(input: {
  episode: EpisodeLike
  storyboards: ShotLike[]
  composedVideoUrl?: string | null
  scriptTask?: TaskLike
  storyboardRunning?: boolean
  imagesBatchTask?: TaskLike
  videoBatchTask?: TaskLike
  composeTask?: TaskLike
}): ScriptProductionState | null {
  const ep = input.episode
  if (!ep) return null

  const hasScript = Boolean((ep.script_content || '').trim())
  const shots = input.storyboards || []
  const shotTotal = shots.length
  const framesReady = shots.filter(shotHasFrames).length
  const framesPending = shots.some((s) => s._generatingFrames)
  const videoReady = shots.filter((s) => !!s.video_url).length
  const videoFailed = shots.filter((s) => s.status === 'video_failed').length
  const videoPending = shots.some((s) => s.status === 'video_pending' || s._generating)
  const hasCompose = Boolean(input.composedVideoUrl)

  const scriptRun = runFromTask('script', input.scriptTask ?? null)
  const storyboardRun = input.storyboardRunning
    ? {
        id: 'storyboard-local',
        stage: 'storyboard' as const,
        status: 'running',
        // 整集一次 LLM 调用，没有逐镜进度；避免伪装成「0/1 镜」
        progress: 40,
        total_count: 1,
        completed_count: 0,
        failed_count: 0,
        current_item: '正在调用 AI 生成整集分镜（通常 8–12 镜，约 1–3 分钟）…',
        log_events: [
          {
            level: 'info',
            message: '正在调用 AI 生成整集分镜（通常 8–12 镜，约 1–3 分钟）…',
          },
        ],
      }
    : null
  const imagesRun = runFromTask('images', input.imagesBatchTask ?? null)
    || (framesPending
      ? {
          id: 'images-pending',
          stage: 'images' as const,
          status: 'running',
          progress: Math.max(5, Math.round((framesReady / Math.max(1, shotTotal)) * 100)),
          total_count: Math.max(1, shotTotal),
          completed_count: framesReady,
          failed_count: 0,
          current_item: '分镜图生成中…',
          log_events: [{ level: 'info', message: '分镜图生成中…' }],
        }
      : null)
  const clipsRun = runFromTask('clips', input.videoBatchTask ?? null)
    || (videoPending
      ? {
          id: 'clips-pending',
          stage: 'clips' as const,
          status: 'running',
          progress: Math.max(5, Math.round((videoReady / Math.max(1, shotTotal)) * 100)),
          total_count: Math.max(1, shotTotal),
          completed_count: videoReady,
          failed_count: videoFailed,
          current_item: '镜头视频生成中…',
          log_events: [{ level: 'info', message: '镜头视频生成中…' }],
        }
      : null)
  const composeRun = runFromTask('compose', input.composeTask ?? null)

  const stages: Record<ScriptStageName, ScriptStageState> = {
    script: {
      ...stageBase('script', scriptRun?.status === 'running' ? 'running' : (hasScript ? 'succeeded' : 'ready'), hasScript ? 1 : 0, 1),
      latest_run: scriptRun,
    },
    storyboard: {
      ...stageBase(
        'storyboard',
        storyboardRun ? 'running' : (!hasScript ? 'waiting' : (shotTotal > 0 ? 'succeeded' : 'ready')),
        shotTotal > 0 ? 1 : 0,
        1,
      ),
      latest_run: storyboardRun,
    },
    images: {
      ...stageBase(
        'images',
        imagesRun?.status === 'running'
          ? 'running'
          : (shotTotal === 0
            ? 'waiting'
            : (framesReady >= shotTotal && shotTotal > 0
              ? 'succeeded'
              : (framesReady > 0 ? 'partial' : 'ready'))),
        framesReady,
        Math.max(shotTotal, 1),
      ),
      latest_run: imagesRun,
    },
    clips: {
      ...stageBase(
        'clips',
        clipsRun?.status === 'running'
          ? 'running'
          : (shotTotal === 0 || framesReady < shotTotal
            ? 'waiting'
            : (videoReady >= shotTotal && shotTotal > 0
              ? 'succeeded'
              : (videoFailed > 0 ? 'partial' : (videoReady > 0 ? 'partial' : 'ready')))),
        videoReady,
        Math.max(shotTotal, 1),
        videoFailed,
      ),
      latest_run: clipsRun,
    },
    compose: {
      ...stageBase(
        'compose',
        composeRun?.status === 'running'
          ? 'running'
          : (shotTotal === 0 || videoReady < shotTotal
            ? 'waiting'
            : (hasCompose ? 'succeeded' : 'ready')),
        hasCompose ? 1 : 0,
        1,
      ),
      latest_run: composeRun,
    },
  }

  const active = [scriptRun, storyboardRun, imagesRun, clipsRun, composeRun].find(
    (r) => r && (r.status === 'running' || r.status === 'queued'),
  ) || null

  return {
    episode_number: ep.episode_number,
    stages,
    active_run: active,
    final_video_url: input.composedVideoUrl || null,
  }
}

export function scriptStageActionState(
  stage: ScriptStageState,
  stages: Record<ScriptStageName, ScriptStageState>,
) {
  if (stage.stage === 'storyboard' && stages.script.status !== 'succeeded' && stages.script.status !== 'running') {
    return { disabled: true, disabledReason: '请先生成剧本' }
  }
  if (stage.stage === 'images') {
    if (stages.storyboard.completed_count <= 0 && stages.storyboard.status !== 'succeeded') {
      return { disabled: true, disabledReason: '请先生成分镜' }
    }
  }
  if (stage.stage === 'clips') {
    const images = stages.images
    const missing = Number(images?.missing_count || 0)
    if (!images || images.total_count <= 0 || images.status === 'waiting' || missing > 0) {
      return {
        disabled: true,
        disabledReason: missing > 0 ? `缺少 ${missing} 张分镜图` : '请先生成分镜图',
      }
    }
  }
  if (stage.stage === 'compose') {
    const clips = stages.clips
    const missing = Number(clips.missing_count || 0)
    if (clips.total_count <= 0 || missing > 0 || clips.status === 'waiting') {
      return { disabled: true, disabledReason: missing > 0 ? `缺少 ${missing} 个镜头视频` : '请先生成镜头视频' }
    }
  }
  if (stage.status === 'running' || stage.status === 'queued') {
    return { disabled: true, disabledReason: '步骤正在运行' }
  }
  const anyRunning = SCRIPT_STAGE_ORDER.some((name) => {
    const s = stages[name]?.status
    return s === 'running' || s === 'queued'
  })
  if (anyRunning) {
    return { disabled: true, disabledReason: '有步骤正在运行' }
  }
  return { disabled: false, disabledReason: '' }
}

export function displayedRunForScriptStage(
  state: ScriptProductionState | null,
  stage: ScriptStageName,
): ScriptProductionRun | null {
  if (!state || !stage) return null
  if (state.active_run?.stage === stage) return state.active_run
  return state.stages?.[stage]?.latest_run || null
}
