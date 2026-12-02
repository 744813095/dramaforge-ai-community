"""漫剧单集序列状态机：文件系统持久化，支持跨会话续写。

状态完全存放在 STORAGE_DIR/sequence_state/ep_{id}.json，与数据库解耦。
写入采用 .tmp + os.replace 原子替换，读取遇损坏自动备份为 .corrupt.{timestamp}。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from ...config import STORAGE_DIR

STATE_DIR = STORAGE_DIR / "sequence_state"


@dataclass
class ClipRecord:
    """单个分镜的状态记录"""

    shot_no: int
    status: str
    focus_actor: Optional[str]
    observed_end_state: str
    image_prompt_hash: Optional[str]
    image_url: Optional[str]
    video_url: Optional[str]
    failure_count: int = 0
    last_failure_type: Optional[str] = None
    updated_at: float = field(default_factory=time.time)


@dataclass
class EpisodeState:
    """整集序列状态，可被 load/save 持久化"""

    episode_id: int
    episode_no: int
    project_id: int
    style: str
    story_objective: str
    final_story_outcome: str
    characters: list[str]
    accepted_clips: list[ClipRecord] = field(default_factory=list)
    pending_clips: list[ClipRecord] = field(default_factory=list)
    rejected_clips: list[ClipRecord] = field(default_factory=list)
    state_revision: int = 1
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        """转为可 JSON 序列化的字典"""
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "EpisodeState":
        """从字典还原 EpisodeState（含嵌套 ClipRecord）"""
        data: dict[str, Any] = dict(d)
        for key in ("accepted_clips", "pending_clips", "rejected_clips"):
            data[key] = [ClipRecord(**c) for c in data.get(key, [])]
        return cls(**data)


def _state_path(episode_id: int) -> Path:
    """返回单集状态文件路径：data/storage/sequence_state/ep_{id}.json"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / f"ep_{episode_id}.json"


def save_state(state: EpisodeState) -> EpisodeState:
    """原子写入 state 文件，state_revision 自增1，返回新 state"""
    state.state_revision += 1
    state.updated_at = time.time()
    path = _state_path(state.episode_id)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return state


def load_state(episode_id: int) -> Optional[EpisodeState]:
    """读取 state，不存在返回 None。文件损坏抛 RuntimeError 并保留 .corrupt 备份"""
    path = _state_path(episode_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return EpisodeState.from_dict(data)
    except (json.JSONDecodeError, TypeError, KeyError) as exc:
        backup = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
        os.replace(path, backup)
        raise RuntimeError(
            f"序列状态文件损坏（episode_id={episode_id}），已备份到 {backup.name}"
        ) from exc


def init_episode_state(
    episode_id: int,
    episode_no: int,
    project_id: int,
    style: str,
    story_objective: str,
    final_story_outcome: str,
    characters: list[str],
    total_shots: int,
) -> EpisodeState:
    """为新集创建初始状态：pending_clips 自动填入 total_shots 个 ClipRecord(status='pending')"""
    state = EpisodeState(
        episode_id=episode_id,
        episode_no=episode_no,
        project_id=project_id,
        style=style,
        story_objective=story_objective,
        final_story_outcome=final_story_outcome,
        characters=list(characters),
        pending_clips=[
            ClipRecord(
                shot_no=i,
                status="pending",
                focus_actor=None,
                observed_end_state="",
                image_prompt_hash=None,
                image_url=None,
                video_url=None,
            )
            for i in range(1, total_shots + 1)
        ],
        state_revision=0,
    )
    return save_state(state)


def _require_state(episode_id: int) -> EpisodeState:
    """读取 state，不存在则抛 RuntimeError"""
    state = load_state(episode_id)
    if state is None:
        raise RuntimeError(f"序列状态不存在（episode_id={episode_id}），请先 init_episode_state")
    return state


def _pop_clip(clips: list[ClipRecord], shot_no: int) -> Optional[ClipRecord]:
    """从列表中取出指定镜号的 clip，找不到返回 None"""
    for i, clip in enumerate(clips):
        if clip.shot_no == shot_no:
            return clips.pop(i)
    return None


def mark_clip_accepted(
    episode_id: int,
    shot_no: int,
    image_url: str,
    video_url: Optional[str],
    observed_end_state: str,
) -> EpisodeState:
    """把分镜从 pending 移到 accepted，更新 observed_end_state"""
    state = _require_state(episode_id)
    clip = _pop_clip(state.pending_clips, shot_no) or _pop_clip(state.rejected_clips, shot_no)
    if clip is None:
        raise RuntimeError(f"分镜不存在或已 accepted（episode_id={episode_id}, shot_no={shot_no}）")
    clip.status = "accepted"
    clip.image_url = image_url
    clip.video_url = video_url
    clip.observed_end_state = observed_end_state
    clip.updated_at = time.time()
    state.accepted_clips.append(clip)
    state.accepted_clips.sort(key=lambda c: c.shot_no)
    return save_state(state)


def mark_clip_rejected(
    episode_id: int,
    shot_no: int,
    failure_type: str,
) -> EpisodeState:
    """记录失败次数+1，更新 last_failure_type，把分镜标记为 rejected"""
    state = _require_state(episode_id)
    clip = _pop_clip(state.pending_clips, shot_no) or _pop_clip(state.rejected_clips, shot_no)
    if clip is None:
        raise RuntimeError(f"分镜不存在或已 accepted（episode_id={episode_id}, shot_no={shot_no}）")
    clip.status = "rejected"
    clip.failure_count += 1
    clip.last_failure_type = failure_type
    clip.updated_at = time.time()
    state.rejected_clips.append(clip)
    state.rejected_clips.sort(key=lambda c: c.shot_no)
    return save_state(state)


def capsule_summary(episode_id: int) -> str:
    """生成 <40 行的可读中文摘要，喂给 LLM 续写时使用。

    包含：ep 号、目标、风格、角色列表、已接受的镜号列表（含 observed_end_state）、
    当前待处理的镜号、rejected 计数、state_revision。前缀标注 '<episode_capsule>'。
    """
    state = _require_state(episode_id)
    lines: list[str] = ["<episode_capsule>"]
    lines.append(f"第 {state.episode_no} 集（episode_id={state.episode_id}，修订 {state.state_revision}）")
    lines.append(f"风格：{state.style}")
    lines.append(f"本集目标：{state.story_objective}")
    lines.append(f"结尾状态：{state.final_story_outcome}")
    lines.append(f"角色：{'、'.join(state.characters) if state.characters else '（无）'}")

    accepted = state.accepted_clips
    lines.append(f"已接受 {len(accepted)} 镜：")
    max_detail = 25
    for clip in accepted[:max_detail]:
        lines.append(f"  镜{clip.shot_no}：{clip.observed_end_state}")
    if len(accepted) > max_detail:
        lines.append(f"  ……另有 {len(accepted) - max_detail} 镜省略")

    pending_nos = [str(c.shot_no) for c in state.pending_clips]
    lines.append(f"待处理镜号：{'、'.join(pending_nos) if pending_nos else '（无）'}")
    lines.append(f"已拒绝 {len(state.rejected_clips)} 镜，累计失败 "
                 f"{sum(c.failure_count for c in state.rejected_clips)} 次")
    lines.append("</episode_capsule>")
    return "\n".join(lines)


def last_accepted_observed_state(episode_id: int) -> Optional[str]:
    """获取最近一个 accepted clip 的 observed_end_state，用于下一镜的 continuity_lock"""
    state = _require_state(episode_id)
    if not state.accepted_clips:
        return None
    latest = max(state.accepted_clips, key=lambda c: (c.updated_at, c.shot_no))
    return latest.observed_end_state
