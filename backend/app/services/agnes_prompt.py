"""
Agnes Video 2.5 提示词模板封装。

参考飞书《Agnes Video 2.5 提示词模板指南》(2026-09-08)：
完整提示词 = 参考素材说明 + 核心创意 + 画面过程说明（正向 + 反向）。

本模块提供：
- 三段式 dataclass 与解析/校验
- 三种生成模式（多模态融合 / 图生视频 / 纯文字）
- 镜头时长校验（台词与 shot 时长对齐）
- 反向约束拼装（不想要 BGM/文字/换人等）

所有生成结果都过 fingerprint 去重，可被 video_prompt_policy 复用。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field


# ──────────────────────────────────────────────────────────────────────
# 素材用途标签（与飞书文档对齐）
# ──────────────────────────────────────────────────────────────────────

MATERIAL_ROLES = (
    "人物参考",      # 锁脸/角色一致性
    "物体参考",      # 锁产品/道具
    "场景参考",      # 锁背景
    "关键帧",        # 首帧/尾帧
    "音色参考",      # 声音克隆
    "故事版",        # 多镜头连续叙事
    "风格参考",      # 视觉调性
    "构图参考",      # 复刻构图
    "音频复用",      # BGM/环境音
    "音频部分复用",  # 精准音频控制
    "动作参考",      # 复刻动作
    "运镜参考",      # 复刻镜头运动
    "视频编辑",      # 局部修改
)


# 镜别/运镜白名单（用于约束提示词拼装的合法性）
SHOT_SCALES = ("大远景", "远景", "全景", "中全景", "中景", "中近景", "近景", "特写", "大特写")
CAMERA_MOVES = (
    "固定", "推进", "拉远", "横移", "环绕", "升降", "手持", "航拍", "一镜到底",
    "侧向跟拍", "跟拍", "推拉", "后拉", "前推",
)


# 默认反向约束：不加 BGM（绝大多数漫剧/带货场景）
DEFAULT_NO_BGM_DIRECTIVE = "不要额外添加背景音乐。"
NO_READABLE_TEXT_DIRECTIVE = "不要生成可读文字、Logo 或水印。"
SILENT_VIDEO_DIRECTIVE = (
    "CRITICAL AUDIO: silent source video only; no generated dialogue, vocals, or "
    "speech; no singing, voice-over, or lip-synced words."
)


# ──────────────────────────────────────────────────────────────────────
# 数据结构
# ──────────────────────────────────────────────────────────────────────

@dataclass
class Material:
    """单个上传素材的元数据。"""
    index: int                       # @图片1 的 "1"
    kind: str                        # "image" | "video" | "audio"
    role: str                        # 素材用途标签（必须是 MATERIAL_ROLES 之一）
    description: str = ""            # 锁定的特征/作用描述
    is_keyframe_head: bool = False   # 是否作为首帧
    is_keyframe_tail: bool = False   # 是否作为尾帧
    audio_lyrics: str = ""           # 仅当音频复刻时填歌词


@dataclass
class Shot:
    """单个镜头/分镜。"""
    start_sec: float                 # 起始时间
    end_sec: float                   # 结束时间
    scale: str = "中景"              # 镜别
    camera: str = "固定"             # 运镜
    action: str = ""                 # 动作描述
    dialogue: str = ""               # 台词原文（画内/画外都要标注）
    dialogue_is_offscreen: bool = False  # 是否画外音
    continues_from_prev: bool = False    # 是否跨 shot 续说
    sound: str = ""                  # 音效/环境音
    no_bgm: bool = True              # 该 shot 不加 BGM

    @property
    def duration(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)


@dataclass
class AgnesPromptRequest:
    """Agnes 提示词请求体（与 FastAPI schema 对齐）。"""
    # 模式 1：多模态融合；模式 2：图生视频；模式 3：纯文字
    mode: str = "multimodal"  # "multimodal" | "image_to_video" | "text_only"
    # 通用元数据
    duration_sec: float = 8.0
    aspect_ratio: str = "9:16"   # "9:16" | "16:9" | "1:1"
    style: str = ""              # 写实电影质感 / 赛博朋克 / 国漫彩漫风格 ...
    is_one_cut: bool = False     # 是否一镜到底

    # 核心创意 5 要素
    subject: str = ""            # 主体
    location: str = ""           # 地点
    event: str = ""              # 事件
    camera_special: str = ""     # 特殊运镜（航拍/一镜到底/慢动作）

    # 素材与镜头
    materials: list[Material] = field(default_factory=list)
    shots: list[Shot] = field(default_factory=list)

    # 全局反向约束
    no_bgm: bool = True
    no_readable_text: bool = False
    no_extra_people: bool = False
    extras: list[str] = field(default_factory=list)  # 其他自定义反向


# ──────────────────────────────────────────────────────────────────────
# 校验
# ──────────────────────────────────────────────────────────────────────

class AgnesPromptError(ValueError):
    """Agnes 提示词构造失败。"""


def _validate_role(role: str) -> str:
    role = (role or "").strip()
    if role not in MATERIAL_ROLES:
        raise AgnesPromptError(
            f"素材用途标签必须是 {MATERIAL_ROLES} 之一，得到：{role!r}"
        )
    return role


def _validate_shot(shot: Shot, prev: Shot | None) -> None:
    if shot.end_sec <= shot.start_sec:
        raise AgnesPromptError(
            f"镜头时段非法：{shot.start_sec}–{shot.end_sec}（结束必须大于起始）"
        )
    if shot.scale not in SHOT_SCALES:
        raise AgnesPromptError(f"未知镜别 {shot.scale!r}，必须是 {SHOT_SCALES}")
    if shot.camera not in CAMERA_MOVES:
        raise AgnesPromptError(f"未知运镜 {shot.camera!r}，必须是 {CAMERA_MOVES}")
    # 台词/时长对齐粗校（一个 3 秒 shot 不应塞一大段台词）
    if shot.dialogue and not shot.continues_from_prev:
        # 中文字符 ≤ 时长*6（每秒 6 字可读，作为软规则）
        approx_chars = len(re.sub(r"\s", "", shot.dialogue))
        soft_limit = max(6, int(shot.duration * 6))
        if approx_chars > soft_limit:
            raise AgnesPromptError(
                f"镜头 {shot.start_sec:g}–{shot.end_sec:g} 台词约 {approx_chars} 字，"
                f"超过 {shot.duration:g}s 时长建议上限 {soft_limit} 字，"
                "请拆分到多个 shot 或标 continues_from_prev=True"
            )
    if prev and shot.continues_from_prev and not prev.dialogue:
        raise AgnesPromptError(
            f"shot {shot.start_sec:g} 标记 continues_from_prev=True，"
            "但前一个 shot 没有台词可承接"
        )


def validate_request(req: AgnesPromptRequest) -> None:
    """请求体校验，统一在 build 前调用。"""
    if req.mode not in ("multimodal", "image_to_video", "text_only"):
        raise AgnesPromptError(f"未知 mode {req.mode!r}")
    if req.duration_sec <= 0 or req.duration_sec > 60:
        raise AgnesPromptError("duration_sec 必须在 (0, 60] 区间")
    if req.aspect_ratio not in ("9:16", "16:9", "1:1"):
        raise AgnesPromptError("aspect_ratio 必须是 9:16 / 16:9 / 1:1")

    # 一镜到底与多分镜互斥
    if req.is_one_cut and len(req.shots) > 1:
        raise AgnesPromptError("一镜到底模式不应拆成多个 shot，请合并或关闭 is_one_cut")

    # 素材编号唯一
    seen_idx: set[int] = set()
    for m in req.materials:
        if m.index in seen_idx:
            raise AgnesPromptError(f"素材编号重复：@{m.index}")
        seen_idx.add(m.index)
        _validate_role(m.role)

    # 关键帧素材只能 1–2 个
    keyframe_count = sum(1 for m in req.materials if m.is_keyframe_head or m.is_keyframe_tail)
    if keyframe_count > 2:
        raise AgnesPromptError(f"关键帧素材最多 2 个（首帧 + 尾帧），实际 {keyframe_count}")

    # shot 时段不能重叠
    prev_shot: Shot | None = None
    last_end = 0.0
    for shot in sorted(req.shots, key=lambda s: s.start_sec):
        if shot.start_sec < last_end - 1e-6:
            raise AgnesPromptError(
                f"镜头时段重叠：{shot.start_sec:g}–{shot.end_sec:g} 与上一段冲突"
            )
        _validate_shot(shot, prev_shot)
        last_end = shot.end_sec
        prev_shot = shot

    # 模式一致性
    if req.mode == "text_only" and req.materials:
        raise AgnesPromptError("text_only 模式不应包含素材")
    if req.mode == "image_to_video" and not req.materials:
        raise AgnesPromptError("image_to_video 模式必须至少 1 个素材（首帧/尾帧）")
    if req.mode == "multimodal" and not req.materials:
        raise AgnesPromptError("multimodal 模式必须至少 1 个素材")


# ──────────────────────────────────────────────────────────────────────
# 渲染
# ──────────────────────────────────────────────────────────────────────

def _format_material(m: Material) -> str:
    """单条素材说明行。"""
    head = f"@{('图片' if m.kind == 'image' else '视频' if m.kind == 'video' else '音频')}{m.index}"
    desc = m.description.strip()
    role_label = m.role
    extras: list[str] = []
    if m.is_keyframe_head:
        extras.append("首帧")
    if m.is_keyframe_tail:
        extras.append("尾帧")
    if m.audio_lyrics:
        extras.append(f"歌词：{m.audio_lyrics!r}")
    suffix = f"（{', '.join(extras)}）" if extras else ""
    body = f"{head} 作为{role_label}{suffix}"
    if desc:
        body += f"，{desc}"
    return body.rstrip("。.,") + "。"


def _format_shot(idx: int, total: int, shot: Shot) -> str:
    """单段画面过程。"""
    parts: list[str] = []
    head = f"{shot.start_sec:g}–{shot.end_sec:g} 秒"
    if idx > 0:
        head += f"：切到{shot.scale}"
    else:
        head += f"：{shot.scale}"
    parts.append(head)
    parts.append(f"运镜{shot.camera}")
    if shot.action:
        parts.append(shot.action.strip().rstrip("。."))
    if shot.dialogue:
        prefix = "（画外音）" if shot.dialogue_is_offscreen else ""
        if shot.continues_from_prev:
            parts.append(f"（接上个 shot 继续说）{prefix}「{shot.dialogue.strip()}」")
        else:
            parts.append(f"{prefix}{shot.dialogue.strip()}".strip())
    if shot.sound:
        parts.append(shot.sound.strip().rstrip("。."))
    if shot.no_bgm:
        parts.append("无背景音乐")
    line = "，".join(parts) + "。"
    if idx == 0 and total > 1:
        line = f"【镜头 {idx + 1}】{line}"
    elif total > 1:
        line = f"【镜头 {idx + 1}】{line}"
    return line


def _core_creative(req: AgnesPromptRequest) -> str:
    """核心创意：一句话锁全片。"""
    parts: list[str] = []
    if req.duration_sec:
        dur = req.duration_sec
        dur_str = f"{int(dur)}秒" if float(dur).is_integer() else f"{dur:g}秒"
        parts.append(dur_str)
    if req.aspect_ratio:
        ratio_label = {"9:16": "竖版", "16:9": "横版", "1:1": "方形"}.get(req.aspect_ratio, req.aspect_ratio)
        parts.append(ratio_label)
    subject = req.subject.strip()
    location = req.location.strip()
    event = req.event.strip()
    if subject:
        parts.append(subject)
    if location:
        parts.append(f"在{location}")
    if event:
        parts.append(event)
    style = req.style.strip()
    camera = req.camera_special.strip() or ("一镜到底" if req.is_one_cut else "")
    tail: list[str] = []
    if style:
        tail.append(style)
    if camera:
        tail.append(camera)
    sentence = "，".join(parts) + ("。" if parts else "")
    if tail:
        sentence += " " + "，".join(tail) + "。"
    return sentence.strip()


def _negatives(req: AgnesPromptRequest) -> list[str]:
    """反向约束集合。"""
    out: list[str] = []
    if req.no_bgm:
        out.append(DEFAULT_NO_BGM_DIRECTIVE)
    if req.no_readable_text:
        out.append(NO_READABLE_TEXT_DIRECTIVE)
    if req.no_extra_people:
        out.append("不要出现画面外的人物、背景演员或路人。")
    if req.is_one_cut:
        out.append("不要切镜，保持一镜到底。")
    for extra in req.extras:
        if extra and extra not in out:
            out.append(extra.strip())
    return out


def build_agnes_prompt(req: AgnesPromptRequest) -> str:
    """根据请求组装完整的 Agnes Video 2.5 提示词。"""
    validate_request(req)

    sections: list[str] = []

    # ① 参考素材说明（有素材才输出）
    if req.materials:
        mat_lines = ["【参考素材说明】"]
        for m in sorted(req.materials, key=lambda x: x.index):
            mat_lines.append(_format_material(m))
        sections.append("\n".join(mat_lines))

    # ② 核心创意
    creative = _core_creative(req)
    if creative:
        sections.append(f"【核心创意】\n{creative}")

    # ③ 画面过程说明
    if req.shots:
        shot_lines = ["【画面过程描述】"]
        total = len(req.shots)
        for i, shot in enumerate(sorted(req.shots, key=lambda s: s.start_sec)):
            shot_lines.append(_format_shot(i, total, shot))

        # 反向约束追加
        negatives = _negatives(req)
        for neg in negatives:
            shot_lines.append(neg)
        sections.append("\n".join(shot_lines))
    else:
        # 纯文字无 shot 时也要落地反向约束
        negatives = _negatives(req)
        if negatives:
            sections.append("【反向约束】\n" + "\n".join(negatives))

    return "\n\n".join(sections).strip()


# ──────────────────────────────────────────────────────────────────────
# 便捷构造器（让 DramaForge 业务侧不必手填 dataclass）
# ──────────────────────────────────────────────────────────────────────

def from_storyboard(
    *,
    subject: str,
    location: str,
    event: str,
    style: str = "写实电影质感",
    duration_sec: float = 6.0,
    aspect_ratio: str = "9:16",
    shots: Iterable[dict] | None = None,
    character_refs: Iterable[str] | None = None,
    scene_refs: Iterable[str] | None = None,
    audio_ref: dict | None = None,
    first_frame_ref: str | None = None,
    tail_frame_ref: str | None = None,
    is_one_cut: bool = False,
    no_bgm: bool = True,
    no_readable_text: bool = False,
) -> AgnesPromptRequest:
    """
    从 DramaForge 漫剧分镜直接组装 Agnes 请求。

    shots: [{"start": 0, "end": 3, "scale": "远景", "camera": "推进",
             "action": "...", "dialogue": "...", "sound": "..."}]
    character_refs: ["@图片1", "@图片2"]  人物参考素材编号
    scene_refs: ["@图片2"]               场景参考素材编号
    audio_ref: {"index": 1, "role": "音频复用", "lyrics": "..."}
    """
    materials: list[Material] = []
    counter = [0]

    def _next_idx() -> int:
        counter[0] += 1
        return counter[0]

    if first_frame_ref:
        idx = _next_idx()
        materials.append(Material(
            index=idx, kind="image", role="关键帧",
            description=first_frame_ref, is_keyframe_head=True,
        ))
    for cr in character_refs or ():
        idx = _next_idx()
        materials.append(Material(index=idx, kind="image", role="人物参考", description=cr))
    for sr in scene_refs or ():
        idx = _next_idx()
        materials.append(Material(index=idx, kind="image", role="场景参考", description=sr))
    if audio_ref:
        idx = _next_idx()
        materials.append(Material(
            index=idx, kind="audio",
            role=audio_ref.get("role", "音频复用"),
            description=audio_ref.get("description", ""),
            audio_lyrics=audio_ref.get("lyrics", ""),
        ))
    if tail_frame_ref:
        idx = _next_idx()
        materials.append(Material(
            index=idx, kind="image", role="关键帧",
            description=tail_frame_ref, is_keyframe_tail=True,
        ))

    parsed_shots: list[Shot] = []
    for s in shots or ():
        parsed_shots.append(Shot(
            start_sec=float(s.get("start", 0)),
            end_sec=float(s.get("end", duration_sec)),
            scale=s.get("scale", "中景"),
            camera=s.get("camera", "固定"),
            action=s.get("action", ""),
            dialogue=s.get("dialogue", ""),
            dialogue_is_offscreen=bool(s.get("offscreen", False)),
            continues_from_prev=bool(s.get("continues", False)),
            sound=s.get("sound", ""),
            no_bgm=bool(s.get("no_bgm", no_bgm)),
        ))

    # 模式推断
    has_image = any(m.kind == "image" for m in materials)
    has_audio = any(m.kind == "audio" for m in materials)
    if has_image and has_audio:
        mode = "multimodal"
    elif has_image:
        mode = "image_to_video"
    else:
        mode = "text_only"

    return AgnesPromptRequest(
        mode=mode,
        duration_sec=duration_sec,
        aspect_ratio=aspect_ratio,
        style=style,
        is_one_cut=is_one_cut,
        subject=subject,
        location=location,
        event=event,
        camera_special="" if is_one_cut else "",
        materials=materials,
        shots=parsed_shots,
        no_bgm=no_bgm,
        no_readable_text=no_readable_text,
    )


__all__ = [
    "AgnesPromptRequest",
    "AgnesPromptError",
    "Material",
    "Shot",
    "MATERIAL_ROLES",
    "SHOT_SCALES",
    "CAMERA_MOVES",
    "DEFAULT_NO_BGM_DIRECTIVE",
    "NO_READABLE_TEXT_DIRECTIVE",
    "SILENT_VIDEO_DIRECTIVE",
    "build_agnes_prompt",
    "from_storyboard",
    "validate_request",
]
