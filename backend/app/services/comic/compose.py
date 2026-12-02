"""漫剧合成（P0–P2）。"""

import asyncio
import hashlib
import logging
import math
import shutil
import sqlite3
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from ..media.audio import make_silence
from ..media.bgm import mix_bgm_for_genre
from ..media.constants import AUDIO_ENCODE_ARGS, DEFAULT_SUBTITLE_MARGIN_V, HEAD_PAD, MIN_VISUAL_DUR, TAIL_PAD, VIDEO_ENCODE_ARGS
from ..media.ffmpeg import ffmpeg_has_filter, probe_duration, run_ffmpeg
from ..media.loudness import measure_loudness
from ..media.publish_composer import PublishComposeError, PublishSpec, finalize_publish_media
from ..media.subtitles import (
    caption_for_subtitle,
    srt_timestamp,
    subtitles_vf_filter,
    write_episode_srt,
)
from ..media.transitions import concat_with_transitions
from .delivery_gate import ComicDeliveryError, archive_approved_candidate, place_candidate, qc_detail
from ..production.contracts import CaptionEvidence
from .parallax import render_shot_visual
from .authorization import StoryboardAuthorizationChanged
from .sfx import mix_sfx_on_voice
from .tts import character_voice_maps, render_voiced_line_with_status, retime_voiced_line, synthesize_shot_dialogue

logger = logging.getLogger(__name__)


async def concat_clips(clip_paths: list, out_path: Path) -> Path:
    """硬切拼接（测试与兼容）。"""
    return await concat_with_transitions(clip_paths, out_path, transition_durations=[0.0] * max(0, len(clip_paths) - 1))


async def _pad_audio_for_shot(
    audio_path: Path,
    out_path: Path,
    *,
    duration: float,
    head_pad: float,
) -> Path:
    """补齐镜头头部/尾部静音，避免 mux 时用音频长度裁短视觉镜头。"""
    delay_ms = max(0, int(round(head_pad * 1000)))
    await run_ffmpeg([
        "-i", str(audio_path),
        "-filter:a", f"adelay={delay_ms}:all=1,apad,aformat=sample_rates=44100:channel_layouts=stereo",
        "-t", f"{duration:.3f}",
        "-ar", "44100", "-ac", "2", "-c:a", "aac",
        str(out_path),
    ])
    return out_path


async def mux_shot(
    clip_path: Path,
    audio_path: Optional[Path],
    subtitle_srt: Optional[Path],
    out_path: Path,
    *,
    subtitle_margin_v: int = DEFAULT_SUBTITLE_MARGIN_V,
    subtitle_fontsize: int = 22,
    subtitle_outline: int = 2,
    pad_audio_to_video: bool = False,
    edited_clip: bool = False,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    args = ["-i", str(clip_path)]
    if audio_path is not None:
        args += ["-i", str(audio_path)]

    vf_parts: list[str] = []
    if subtitle_srt is not None and await ffmpeg_has_filter("subtitles"):
        vf_parts.append(subtitles_vf_filter(
            subtitle_srt,
            margin_v=subtitle_margin_v,
            fontsize=subtitle_fontsize,
            outline=subtitle_outline,
        ))
    if vf_parts:
        args += ["-vf", ",".join(vf_parts)]

    if audio_path is not None:
        if pad_audio_to_video:
            args += ["-af", "apad"]
        # AAC 的 -shortest 可比短视频多出数帧。逐镜限制音频后再串接，避免切点和字幕累计漂移。
        limit = ["-t", f"{await probe_duration(clip_path):.6f}"] if edited_clip else ["-shortest"]
        args += [
            "-map", "0:v:0", "-map", "1:a:0", *limit,
            "-ar", "44100", "-ac", "2",
            *VIDEO_ENCODE_ARGS, *AUDIO_ENCODE_ARGS,
        ]
    else:
        args += ["-map", "0:v:0", *VIDEO_ENCODE_ARGS]
    args += [str(out_path)]
    await run_ffmpeg(args)
    return out_path


async def _overlay_dialogue(merged: Path, lines: list[tuple[Path, float]], output: Path, *, silent_video: bool = False) -> None:
    """在剪好的画面上放入完整对白，跨越剪切点时保持同一条连续音轨。"""
    inputs = ["-i", str(merged)]
    delayed = []
    labels = ["[0:a]"]
    if silent_video:
        seconds = await probe_duration(merged)
        delayed.append(f"anullsrc=r=44100:cl=stereo,atrim=duration={seconds:.6f}[bed]")
        labels = ["[bed]"]
    for index, (audio, start) in enumerate(lines, 1):
        inputs.extend(["-i", str(audio)])
        delayed.append(f"[{index}:a]adelay={round(start * 1000)}:all=1[line{index}]")
        labels.append(f"[line{index}]")
    mix = "".join(labels) + f"amix=inputs={len(labels)}:duration=first:normalize=0[mix]"
    await run_ffmpeg([
        *inputs, "-filter_complex", ";".join([*delayed, mix]), "-map", "0:v", "-map", "[mix]",
        "-c:v", "copy", *AUDIO_ENCODE_ARGS, str(output),
    ])


@dataclass
class ComicComposeResult:
    video_path: Path
    srt_path: Optional[Path]
    shot_durations: list[float]
    burned_subtitles: bool
    included_bgm: bool
    audio_metrics: Optional[dict] = None
    used_transitions: bool = False
    multi_voice: bool = False
    used_parallax: bool = False
    features: dict = field(default_factory=dict)
    version_path: Optional[Path] = None
    caption_evidence: dict = field(default_factory=dict)
    artifact_dependencies: list[dict] = field(default_factory=list)


def _transition_after_shot(shot: dict, next_shot: Optional[dict], use_transitions: bool) -> float:
    if not use_transitions or not next_shot:
        return 0.0
    motion = shot.get("motion") or {}
    beat = (shot.get("beat") or motion.get("beat") or "").strip().lower()
    if not motion.get("landscape_drama") and beat in ("reveal", "suspense", "hook"):
        return 0.35
    if shot.get("transition") == "fade":
        return 0.3
    return 0.0


def _serialize_episode_compose(render):
    # All entry points share intermediate filenames. SQLite releases this private
    # per-episode lock on process death without touching the project database.
    @wraps(render)
    async def locked(shots, out_path, *args, **kwargs):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(out_path.parent / ".compose-lock.sqlite", timeout=0)
        try:
            while True:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower():
                        raise
                    await asyncio.sleep(0.5)
            return await render(shots, out_path, *args, **kwargs)
        finally:
            connection.close()
    return locked


def _write_caption_cues_srt(cues: list[dict], path: Path) -> None:
    lines: list[str] = []
    for index, cue in enumerate(cues, 1):
        lines.extend(
            [
                str(index),
                "%s --> %s"
                % (srt_timestamp(float(cue["start"])), srt_timestamp(float(cue["end"]))),
                str(cue["text"]),
                "",
            ]
        )
    Path(path).write_text("\n".join(lines), encoding="utf-8")


@_serialize_episode_compose
async def compose_comic_episode(
    shots: list,
    out_path: Path,
    tts_provider,
    size: tuple = (1080, 1920),
    work_dir: Optional[Path] = None,
    *,
    burn_subtitles: bool = True,
    include_bgm: bool = True,
    head_pad: float = HEAD_PAD,
    tail_pad: float = TAIL_PAD,
    subtitle_margin_v: int = DEFAULT_SUBTITLE_MARGIN_V,
    use_transitions: bool = True,
    multi_voice: bool = True,
    use_parallax: bool = False,
    genre: str = "",
    characters: Optional[list[Any]] = None,
    lip_sync: bool = False,
    lip_sync_engine: str = "none",
    lip_sync_on_hybrid_only: bool = True,
    title_cards: bool = True,
    title_card_style: Optional[str] = None,
    master_audio: bool = True,
    audio_loudness: Optional[float] = None,
    verify_delivery: bool = True,
    reuse_voice: bool = False,
    on_progress=None,
    min_episode_seconds: float = 0,
    hongguo: bool = False,
    preserve_clip_duration: bool = False,
    keep_version: bool = False,
    publish_mode: bool = False,
    before_provider_submit: Optional[Callable[[], Awaitable[bool]]] = None,
) -> ComicComposeResult:
    if not shots:
        raise ValueError("shots 为空")
    if hongguo:
        subtitle_margin_v = max(subtitle_margin_v, 320)
        subtitle_fontsize = 56
        subtitle_outline = 4
    else:
        subtitle_fontsize = 22
        subtitle_outline = 2
    landscape_captions = preserve_clip_duration and size[0] > size[1]
    # SRT/libass uses a 288-unit script height. The overlay and UI use canvas pixels.
    ass_margin = round(subtitle_margin_v * 288 / size[1]) if landscape_captions else subtitle_margin_v
    if landscape_captions:
        subtitle_fontsize = 15
    work_dir = Path(work_dir or out_path.parent / "comic_work")
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    missing_voice = [
        int(shot.get("shot_number") or index + 1) for index, shot in enumerate(shots)
        if (shot.get("dialogue") or "").strip() and not (preserve_clip_duration and (shot.get("motion") or {}).get("native_dialogue"))
    ]
    if missing_voice and tts_provider is None:
        raise ComicDeliveryError(
            "provider_not_configured",
            "有对白但没有可用配音",
            failed_shot_numbers=missing_voice,
        )

    char_list = characters or []
    char_names = [getattr(c, "name", "") for c in char_list if getattr(c, "name", "")]
    primary = next(
        (c.name for c in char_list if getattr(c, "role_type", None) == "protagonist"),
        char_names[0] if char_names else None,
    )
    voice_id_map, voice_style_map = character_voice_maps(char_list)

    needs_audio_track = publish_mode or any(
        (shot.get("dialogue") or "").strip() for shot in shots
    )
    cross_shot = preserve_clip_duration and any(
        (shot.get("motion") or {}).get("dialogue_cut_at") is not None for shot in shots
    )
    # 新剪辑表只编码一次整集对白，避免逐镜 AAC 延迟累加影响后段口型。
    timeline_audio = preserve_clip_duration and needs_audio_track and (
        all((shot.get("motion") or {}).get("edit_seconds") is not None for shot in shots)
        or any((shot.get("motion") or {}).get("native_dialogue") for shot in shots)
    )
    crossing_audio: list[tuple[int, Path]] = []
    shot_clips: list[Path] = []
    timing_shots: list[dict] = []
    shot_durations: list[float] = []
    transition_durations: list[float] = []
    artifact_dependencies: list[dict] = []
    did_multi = False
    tts_failures: list[int] = []
    overridden_shots: list[int] = []
    voiced_shot_numbers: list[int] = []
    failed_shots: list[dict] = []
    voices_reused = 0
    native_shots = []
    carried_voice = 0.0

    def _checkpoint() -> dict:
        return {
            "voiced_shot_numbers": list(voiced_shot_numbers),
            "failed_shots": list(failed_shots),
            "overridden_shots": list(overridden_shots),
        }

    async def _emit(shot_update: Optional[dict] = None) -> None:
        if on_progress is not None:
            await on_progress(_checkpoint(), shot_update)

    for i, shot in enumerate(shots):
        image = Path(shot["image"])
        dialogue = (shot.get("dialogue") or "").strip()
        shot_number = int(shot.get("shot_number") or (i + 1))
        await _emit(None)
        motion = shot.get("motion") or {"type": "static"}
        edit_seconds = motion.get("edit_seconds") if preserve_clip_duration else None
        voice_start = float(motion.get("voice_start", head_pad)) if preserve_clip_duration else head_pad
        native_review = motion.get("native_dialogue") if preserve_clip_duration else None
        native_path = None
        if native_review:
            from .native_dialogue import extract_native_dialogue
            try:
                native_path = await extract_native_dialogue(Path(shot.get("pre_rendered_clip") or ""), out_path.parent / "voices",
                                                           native_review, dialogue)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                raise ComicDeliveryError("native_dialogue_invalid", f"镜 {shot_number} 原声不可用：{exc}",
                                         failed_shot_numbers=[shot_number]) from exc
            voice_start = native_review["start"]
            native_shots.append(shot_number)
        audio_path = None
        voice_dur = 0.0
        if not preserve_clip_duration and dialogue and shot.get("qc_status") == "qc_passed_override":
            duration = max(MIN_VISUAL_DUR, float(shot.get("duration") or 2.5))
            audio_path = work_dir / f"silence_{i}.m4a"
            await make_silence(duration, audio_path, sample_rate=44100, channels=2)
            if shot_number not in overridden_shots:
                overridden_shots.append(shot_number)
            await _emit({
                "touch_qc": True,
                "shot_number": shot_number,
                "qc_status": "qc_passed_override",
                "attempt_inc": 0,
                "qc_detail": shot.get("qc_detail") or qc_detail("tts_failed", "人工放行"),
            })
        elif dialogue and (tts_provider is not None or native_path is not None):
            raw_voice = work_dir / f"voice_{i}.m4a"
            voice_dur = 0.0
            tts_ok = True
            tts_error = "配音失败"
            shot_voice = motion.get("voice_id")
            single_voice_mode = bool(shot_voice) or not (multi_voice and len(char_names) > 0)
            # ── 配音复用（默认关）──────────────────────────────────────────
            # 默认关：API 侧每次渲染都重新合成，行为与以前完全一致。
            # 打开（`reuse_voice=True`，一次性渲染脚本用）后，同一文案的配音只合成一次：
            #   1) 复现性 —— 同一集重渲两次镜长完全一致，否则 MiniMax 每次切句位置都会漂
            #      （实测同一文案四轮总长 47.7/49.2/49.6/48.8s），预渲染片段永远对不齐；
            #   2) 省钱省时 —— 重渲不再重付 8 次 TTS。
            # 缓存键是**文案指纹**（sidecar `voice_{i}.tag`），文案一改自动失效，
            # 不会出现"字幕是新词、配音是旧句"。
            voice_tag = work_dir / f"voice_{i}.tag"
            cache_text = f"{shot_voice}|{dialogue}" if shot_voice else dialogue
            tag = hashlib.md5(cache_text.encode("utf-8")).hexdigest()[:12]
            reusable = False
            if not native_review and reuse_voice and single_voice_mode and raw_voice.exists() and raw_voice.stat().st_size > 0:
                try:
                    reusable = voice_tag.read_text(encoding="utf-8").strip() == tag
                except OSError:
                    reusable = False
                if reusable:
                    voice_dur = await probe_duration(raw_voice)
                    reusable = voice_dur > 0
            try:
                if native_path is not None:
                    raw_voice = native_path
                    voice_dur = native_review["end"] - voice_start
                elif shot_voice and preserve_clip_duration:
                    raw_voice, cached_line = await render_voiced_line_with_status(
                        out_path.parent / "voices", dialogue, shot_voice, tts_provider
                    )
                    voices_reused += int(cached_line)
                    voice_dur = await probe_duration(raw_voice)
                elif reusable:
                    voices_reused += 1
                elif not single_voice_mode:
                    try:
                        voice_dur = await synthesize_shot_dialogue(
                            dialogue,
                            raw_voice,
                            tts_provider,
                            char_names=char_names,
                            primary_name=primary,
                            char_voice_id=voice_id_map,
                            char_voice_style=voice_style_map,
                            tmp_dir=work_dir,
                            before_provider_submit=before_provider_submit,
                        )
                        did_multi = did_multi or len(char_names) > 1
                    except StoryboardAuthorizationChanged:
                        raise
                    except Exception:
                        from ..media.subtitles import strip_dialogue_noise
                        spoken = strip_dialogue_noise(dialogue)
                        if (
                            before_provider_submit is not None
                            and not await before_provider_submit()
                        ):
                            raise StoryboardAuthorizationChanged(
                                "storyboard_quality_changed"
                            )
                        await tts_provider.synthesize_speech(spoken or dialogue, str(raw_voice))
                        voice_dur = await probe_duration(raw_voice)
                else:
                    from ..media.subtitles import strip_dialogue_noise
                    spoken = strip_dialogue_noise(dialogue)
                    if (
                        before_provider_submit is not None
                        and not await before_provider_submit()
                    ):
                        raise StoryboardAuthorizationChanged(
                            "storyboard_quality_changed"
                        )
                    voice_options = {"voice": shot_voice} if shot_voice else {}
                    await tts_provider.synthesize_speech(spoken or dialogue, str(raw_voice), **voice_options)
                    voice_dur = await probe_duration(raw_voice)
                if not native_review and preserve_clip_duration and motion.get("voice_rate", 1.0) != 1:
                    raw_voice = await retime_voiced_line(raw_voice, out_path.parent / "voices", float(motion["voice_rate"]))
                    voice_dur = await probe_duration(raw_voice)
                if voice_dur <= 0:
                    raise RuntimeError("配音文件没有可播放的音频")
                if not reusable and not native_review:
                    voice_tag.write_text(tag, encoding="utf-8")
            except StoryboardAuthorizationChanged:
                raise
            except Exception as exc:
                tts_ok = False
                tts_error = str(exc) or "配音失败"
                tts_failures.append(shot_number)
                failed_shots.append({"shot_number": shot_number, "code": "tts_failed"})

            if tts_ok and voice_dur > 0:
                sfx = "" if native_review else (shot.get("sound_effect") or "").strip()
                if sfx:
                    voiced = work_dir / f"voice_sfx_{i}.m4a"
                    await mix_sfx_on_voice(raw_voice, sfx, voiced)
                    audio_source = voiced
                else:
                    audio_source = raw_voice
                duration = max(MIN_VISUAL_DUR, voice_dur + voice_start + (0 if native_review else tail_pad))
                if timeline_audio:
                    crossing_audio.append((i, audio_source))
                else:
                    audio_path = await _pad_audio_for_shot(
                        audio_source, work_dir / f"voice_padded_{i}.m4a",
                        duration=duration, head_pad=voice_start,
                    )
                voiced_shot_numbers.append(shot_number)
                await _emit({
                    "touch_qc": True,
                    "shot_number": shot_number,
                    "qc_status": "qc_passed",
                    "attempt_inc": 0,
                    "qc_detail": qc_detail("tts_passed", "配音完成"),
                })
            else:
                if shot_number not in tts_failures:
                    tts_failures.append(shot_number)
                    failed_shots.append({"shot_number": shot_number, "code": "tts_failed"})
                await _emit({
                    "touch_qc": True,
                    "shot_number": shot_number,
                    "qc_status": "qc_needs_human",
                    "attempt_inc": 1,
                    "qc_detail": qc_detail("tts_failed", tts_error),
                })
                continue
        else:
            duration = float(shot.get("duration") or 2.5)
            duration = max(MIN_VISUAL_DUR, duration)
            if needs_audio_track and not timeline_audio:
                audio_path = work_dir / f"silence_{i}.m4a"
                await make_silence(duration, audio_path, sample_rate=44100, channels=2)

        if min_episode_seconds > 0 and shots and edit_seconds is None and not timeline_audio:
            floor = min_episode_seconds / len(shots)
            if duration + 0.05 < floor:
                duration = floor
                extended = work_dir / f"audio_floor_{i}.m4a"
                if audio_path and Path(audio_path).exists():
                    await run_ffmpeg([
                        "-i", str(audio_path),
                        "-af", "apad",
                        "-t", f"{duration:.3f}",
                        "-ar", "44100", "-ac", "2", "-c:a", "aac",
                        str(extended),
                    ])
                    audio_path = extended
                else:
                    await make_silence(duration, extended, sample_rate=44100, channels=2)
                    audio_path = extended

        cut_at = motion.get("dialogue_cut_at") if cross_shot else None
        pre_clip = shot.get("pre_rendered_clip")
        if edit_seconds is not None and (not pre_clip or not Path(pre_clip).is_file()):
            raise ComicDeliveryError("missing_action_video", f"镜 {shot_number} 缺少剪辑所需的动作视频", failed_shot_numbers=[shot_number])
        if cut_at is not None:
            following = shots[i + 1].get("pre_rendered_clip") if i + 1 < len(shots) else None
            if not pre_clip or not following or not Path(pre_clip).is_file() or not Path(following).is_file():
                raise ComicDeliveryError("dialogue_cut_invalid", f"镜 {shot_number} 跨镜对白需要本镜和下一镜的动作视频", failed_shot_numbers=[shot_number])
            try:
                cut_at = float(cut_at)
            except (TypeError, ValueError):
                cut_at = math.nan
            if not dialogue or not voice_start < cut_at < voice_start + voice_dur or cut_at > await probe_duration(Path(pre_clip)):
                raise ComicDeliveryError("dialogue_cut_invalid", f"镜 {shot_number} 的切点必须位于说话期间且在动作视频内", failed_shot_numbers=[shot_number])
            duration = cut_at
            carried_voice = voice_start + voice_dur
            if not timeline_audio:
                crossing_audio.append((i, audio_source))
                audio_path = work_dir / f"silence_{i}.m4a"
                await make_silence(duration, audio_path, sample_rate=44100, channels=2)
        elif edit_seconds is not None:
            src_dur = await probe_duration(Path(pre_clip))
            if src_dur <= 0:
                raise ComicDeliveryError("missing_action_video", f"镜 {shot_number} 的动作视频无法读取", failed_shot_numbers=[shot_number])
            duration = float(edit_seconds)
            # 短反应可以剪短，完整对白优先。接前一句时，给下一位说话人留出明确的交接点。
            if dialogue:
                duration = max(duration, voice_start + voice_dur)
            elif carried_voice > 0:
                next_shot = shots[i + 1] if i + 1 < len(shots) else None
                if next_shot is None or (next_shot.get("dialogue") or "").strip():
                    next_motion = next_shot.get("motion") or {} if next_shot else {}
                    next_start = float((next_motion.get("native_dialogue") or {}).get("start", next_motion.get("voice_start", head_pad))) if next_shot else 0.0
                    duration = max(duration, carried_voice - next_start)
            if duration > src_dur + 0.045:
                raise ComicDeliveryError(
                    "action_video_too_short", f"镜 {shot_number} 需要 {duration:.2f} 秒，真实动作视频仅 {src_dur:.2f} 秒。请拆分长对白、设置跨镜切点或补拍本镜。",
                    failed_shot_numbers=[shot_number],
                )
            duration = min(duration, src_dur)
        elif preserve_clip_duration and shot.get("pre_rendered_clip"):
            duration = max(duration, await probe_duration(Path(shot["pre_rendered_clip"])))
        shot_durations.append(duration)
        timing = {"dialogue": dialogue, "duration": duration}
        if preserve_clip_duration and voice_dur > 0:
            timing.update(caption_start=voice_start, caption_end=voice_start + voice_dur)
        timing_shots.append(timing)
        if audio_path is not None:
            artifact_dependencies.append(
                {
                    "kind": "audio_track",
                    "shot_id": str(i + 1),
                    "path": str(audio_path),
                }
            )

        clip = work_dir / f"clip_{i}.mp4"
        pre_clip = shot.get("pre_rendered_clip")
        if pre_clip and Path(pre_clip).exists():
            from ..media.ffmpeg import run_ffmpeg as _rf
            src_dur = await probe_duration(Path(pre_clip))
            w, h = size
            filters = [
                f"scale={w}:{h}:force_original_aspect_ratio=decrease",
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
                "setsar=1",
            ]
            framing = motion.get("reframe") if preserve_clip_duration else None
            if framing:
                zoom = float(framing["zoom"])
                cx, cy = float(framing["center_x"]), float(framing["center_y"])
                if not (1 <= zoom <= 3 and 0 <= cx <= 1 and 0 <= cy <= 1):
                    raise ComicDeliveryError("reframe_invalid", f"镜 {shot_number} 的局部取景超出范围", failed_shot_numbers=[shot_number])
                if zoom > 1:
                    crop = (f"crop=w='max(2,trunc(min(iw,ih*{w}/{h})/{zoom}/2)*2)':"
                            f"h='max(2,trunc(min(ih,iw*{h}/{w})/{zoom}/2)*2)':"
                            f"x='clip(iw*{cx}-ow/2,0,iw-ow)':y='clip(ih*{cy}-oh/2,0,ih-oh)'")
                    filters = [crop, f"scale={w}:{h}", "setsar=1"]
            if edit_seconds is None and src_dur < duration:
                filters.append(f"tpad=stop_mode=clone:stop_duration={duration - src_dur:.3f}")
            await _rf([
                "-i", str(pre_clip), "-vf", ",".join(filters), "-t", f"{duration:.3f}",
                "-an", *VIDEO_ENCODE_ARGS, str(clip),
            ])
        else:
            # v3：把 cache_dir 传下去，便于前景/背景 PNG 复用
            cache_dir = Path(work_dir) / "_layers"
            await render_shot_visual(
                image,
                motion,
                duration,
                clip,
                size=size,
                use_parallax=use_parallax,
                layers=shot.get("layers"),
                cache_dir=cache_dir,
            )

        per_shot_srt = None
        caption = caption_for_subtitle(dialogue)
        if burn_subtitles and not publish_mode and not cross_shot and caption and await ffmpeg_has_filter("subtitles"):
            per_shot_srt = work_dir / f"sub_{i}.srt"
            per_shot_srt.write_text(
                "\n".join([
                    "1",
                    f"{srt_timestamp(voice_start)} --> {srt_timestamp(timing.get('caption_end', max(voice_start + 0.01, duration - tail_pad)))}",
                    caption,
                    "",
                ]),
                encoding="utf-8",
            )

        shot_mp4 = work_dir / f"shot_{i}.mp4"
        await mux_shot(
            clip, audio_path, subtitle_srt=per_shot_srt, out_path=shot_mp4,
            subtitle_margin_v=ass_margin,
            subtitle_fontsize=subtitle_fontsize,
            subtitle_outline=subtitle_outline,
            pad_audio_to_video=preserve_clip_duration,
            edited_clip=edit_seconds is not None,
        )
        shot_clips.append(shot_mp4)

        next_shot = shots[i + 1] if i + 1 < len(shots) else None
        transition_durations.append(0.0 if cut_at is not None else _transition_after_shot(shot, next_shot, use_transitions))
        if cross_shot or timeline_audio or edit_seconds is not None:
            shot_durations[-1] = await probe_duration(shot_mp4)
            timing["duration"] = shot_durations[-1]
            carried_voice = max(0.0, carried_voice - shot_durations[-1])

    if tts_failures:
        label = "、".join(str(number) for number in tts_failures)
        raise ComicDeliveryError(
            "tts_failed",
            f"第 {label} 镜配音失败",
            failed_shot_numbers=list(tts_failures),
            overridden_shots=list(overridden_shots),
        )

    merged = work_dir / "merged.mp4"
    used_trans = use_transitions and any(t > 0 for t in transition_durations)
    if used_trans:
        await concat_with_transitions(
            shot_clips, merged, transition_durations=transition_durations,
        )
    else:
        list_file = work_dir / "concat.txt"
        lines = [f"file '{Path(c).resolve()}'" for c in shot_clips]
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        await run_ffmpeg([
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            *VIDEO_ENCODE_ARGS, *AUDIO_ENCODE_ARGS, str(merged),
        ])

    final = merged
    if cross_shot or timeline_audio:
        has_overlap = used_trans and await ffmpeg_has_filter("xfade")
        cursor = 0.0
        starts = []
        for timing, transition in zip(timing_shots, transition_durations):
            starts.append(cursor)
            if has_overlap:
                timing["duration"] -= transition
            cursor += timing["duration"]
        scheduled = []
        for index, source in crossing_audio:
            timing = timing_shots[index]
            end = starts[index] + timing["caption_end"]
            next_voice = next((start + item["caption_start"]
                               for start, item in zip(starts[index + 1:], timing_shots[index + 1:])
                               if item.get("dialogue")), cursor)
            if end > next_voice + 0.02:
                number = int(shots[index].get("shot_number") or (index + 1))
                raise ComicDeliveryError("dialogue_overlap", f"镜 {number} 的跨镜对白超出可用时间，请调整切点或下一句开口时间", failed_shot_numbers=[number])
            scheduled.append((source, starts[index] + timing["caption_start"]))
        final = work_dir / "with_cross_shot_dialogue.mp4"
        await _overlay_dialogue(merged, scheduled, final, silent_video=timeline_audio)
    if include_bgm and await probe_duration(final) > 0:
        with_bgm = work_dir / "with_bgm.mp4"
        await mix_bgm_for_genre(final, with_bgm, genre=genre)
        final = with_bgm

    # ── 音频母版化：整条混音终归一 + 立体声 ──
    # 上面 BGM 只归一了人声轨、BGM 压到 -26，整条混音没人管 → 实测 -20 LUFS / 单声道。
    # 项目自带 TARGET_LUFS 校验却从不执行归一，所以这里补上（只重编音频、不动画面）。
    audio_mastered = False
    if master_audio and await probe_duration(final) > 0:
        from ..media.loudness import normalize_loudness

        mastered = work_dir / "audio_mastered.mp4"
        try:
            await normalize_loudness(
                final, mastered,
                target_lufs=audio_loudness,
                stereo=True,
            )
        except (RuntimeError, ValueError) as exc:
            logger.warning("音频母版化失败（成片仍输出，保持原混音）: %s", exc)
        else:
            if mastered.exists() and mastered.stat().st_size > 0:
                final = mastered
                audio_mastered = True

    # ── 左上标题卡（分镜信息层：场景名 + 动作说明）──
    # 为什么要有：只挂底部对白字幕时，观众 3 秒看不懂演到哪一步，成片会像"图片轮播"。
    # 走 Chrome 渲透明 PNG + overlay（本机 ffmpeg 缺 libass/drawtext，这是唯一可行解）。
    # 失败不抛异常 —— 标题卡不该让整集出不了片。
    burned_title_cards = 0
    title_card_engine = "none"
    if title_cards and await probe_duration(final) > 0:
        try:
            from ..lead_video.title_cards import (
                burn_title_cards,
                title_cards_from_shots,
            )

            cards = title_cards_from_shots(shots, durations=shot_durations)
            if cards:
                titled = work_dir / "with_title_cards.mp4"
                await burn_title_cards(
                    final,
                    titled,
                    cards,
                    style=title_card_style,
                    work_dir=work_dir / "title_pngs",
                    width=int(size[0]),
                    video_height=int(size[1]),
                )
                if titled.exists() and titled.stat().st_size > 0:
                    final = titled
                    burned_title_cards = len(cards)
                    title_card_engine = "overlay"
        # TitleCardError 继承 ValueError，统一在这里兜住
        except (ImportError, RuntimeError, ValueError) as exc:
            logger.warning("标题卡烧制失败（成片仍输出，无标题卡）: %s", exc)

    # ── 字幕 ──
    # 两条路径，取决于本机 ffmpeg 有没有 libass：
    #   A) 有 `subtitles` 滤镜 → 每镜已在 mux_shot 里烧过（上面的 per_shot_srt）
    #   B) 没有（macOS homebrew 默认构建就缺）→ 旧代码会**静默丢字幕**，
    #      而且 `burned_subtitles` 仍报 True（因为 SRT 文件确实写出来了），
    #      等于骗调用方"烧好了"。这里用 lead_video 的 Chrome 渲 PNG + overlay 兜底。
    libass_ok = await ffmpeg_has_filter("subtitles")
    burned_subtitles = False
    srt_path = out_path.with_suffix(".srt")
    caption_evidence = None
    if publish_mode and burn_subtitles and not preserve_clip_duration and not hongguo:
        cursor = 0.0
        cues = []
        for timing, transition in zip(timing_shots, transition_durations):
            duration = timing["duration"]
            text = caption_for_subtitle(timing.get("dialogue") or "")
            if text:
                cues.append({"start": round(cursor, 3), "end": round(cursor + duration, 3), "text": text})
            cursor += duration - transition
        _write_caption_cues_srt(cues, srt_path)
        if cues:
            compiled = work_dir / "publish_captioned.mp4"
            try:
                caption_evidence = await finalize_publish_media(
                    final, compiled, srt_path, cues,
                    PublishSpec(domain="comic", width=size[0], height=size[1], subtitle_margin_v=ass_margin),
                )
                final = compiled
                burned_subtitles = caption_evidence.burned
            except PublishComposeError as exc:
                if exc.code not in {"captions.missing", "captions.unreadable", "captions.coverage", "subtitles.unavailable"}:
                    raise
    if burn_subtitles and not burned_subtitles:
        if (cross_shot or publish_mode) and libass_ok and any(timing.get("dialogue") for timing in timing_shots):
            timeline_srt = work_dir / "dialogue_timeline.srt"
            write_episode_srt(timing_shots, timeline_srt)
            subtitled = work_dir / "with_dialogue_captions.mp4"
            await run_ffmpeg([
                "-i", str(final), "-vf", subtitles_vf_filter(timeline_srt, margin_v=ass_margin,
                    fontsize=subtitle_fontsize, outline=subtitle_outline),
                *VIDEO_ENCODE_ARGS, "-c:a", "copy", str(subtitled),
            ])
            final = subtitled
            burned_subtitles = True
        elif libass_ok:
            burned_subtitles = any(
                (work_dir / f"sub_{i}.srt").exists() for i in range(len(shots))
            )
        else:
            burned_subtitles = await _burn_captions_fallback(
                final, work_dir, timing_shots,
                width=int(size[0]), video_height=int(size[1]),
                padding_bottom=subtitle_margin_v if landscape_captions else None,
            )

    candidate = work_dir / "episode_candidate.mp4"
    shutil.copyfile(final, candidate)
    if hongguo:
        from .hongguo import ensure_min_video_bitrate

        await ensure_min_video_bitrate(candidate)
    delivery_qa: dict = {}
    if verify_delivery:
        try:
            from .delivery_qa import inspect_delivery

            report = await inspect_delivery(
                candidate,
                expect_size=(int(size[0]), int(size[1])),
                shot_durations=shot_durations,
                caption_dir=(work_dir / "caption_pngs") if work_dir else None,
                subtitle_margin_v=subtitle_margin_v,
            )
        except Exception as exc:
            rejected = place_candidate(candidate, out_path, publish=False)
            raise ComicDeliveryError(
                "delivery_blocked",
                "成片质检没有完成",
                candidate_relative_path=rejected.relative_to(out_path.parent).as_posix(),
                issues=[{
                    "code": "delivery_qa_failed",
                    "severity": "block",
                    "detail": f"{type(exc).__name__}: {exc}",
                }],
                overridden_shots=list(overridden_shots),
            ) from exc
        delivery_qa = report.to_summary()
        for issue in report.issues:
            (logger.warning if issue.severity == "block" else logger.info)(
                "交付自检 %s [%s] %s", report.grade, issue.code, issue.detail,
            )
        if not report.publishable:
            low_shots = [
                int(number)
                for number in (report.motion or {}).get("low_motion_shots") or []
            ]
            for number in low_shots:
                failed_shots.append({"shot_number": number, "code": "low_motion"})
                await _emit({
                    "touch_qc": True,
                    "shot_number": number,
                    "qc_status": "qc_needs_human",
                    "attempt_inc": 1,
                    "qc_detail": qc_detail("low_motion", "画面几乎不动"),
                })
            rejected = place_candidate(candidate, out_path, publish=False)
            raise ComicDeliveryError(
                "delivery_blocked",
                "成片质检未通过",
                candidate_relative_path=rejected.relative_to(out_path.parent).as_posix(),
                failed_shot_numbers=low_shots,
                issues=[issue.to_dict() for issue in report.blocking],
                overridden_shots=list(overridden_shots),
            )
    version_path = (await asyncio.to_thread(archive_approved_candidate, candidate, out_path)
                    if keep_version else None)
    place_candidate(candidate, out_path, publish=True)

    if caption_evidence is None:
        write_episode_srt(timing_shots, srt_path)
    spoken_duration = sum(
        max(0.0, float(timing.get("caption_end", duration)) - float(timing.get("caption_start", 0)))
        for timing, duration in zip(timing_shots, shot_durations)
        if caption_for_subtitle(timing.get("dialogue") or "")
    )
    caption_evidence = caption_evidence or CaptionEvidence(
        burned=burned_subtitles,
        spoken_duration=spoken_duration,
        covered_duration=spoken_duration if burned_subtitles else 0.0,
        safe_region_ok=burned_subtitles,
        cue_count=sum(bool(caption_for_subtitle(t.get("dialogue") or "")) for t in timing_shots),
    )

    if srt_path.is_file():
        artifact_dependencies.append(
            {"kind": "caption_manifest", "path": str(srt_path)}
        )
    evidence_manifest = getattr(caption_evidence, "manifest_path", None)
    if evidence_manifest and Path(evidence_manifest).is_file():
        artifact_dependencies.append(
            {"kind": "caption_evidence", "path": str(evidence_manifest)}
        )

    audio_metrics = await measure_loudness(out_path)

    return ComicComposeResult(
        video_path=out_path,
        version_path=version_path,
        srt_path=srt_path if srt_path.exists() else None,
        shot_durations=shot_durations,
        burned_subtitles=burned_subtitles,
        included_bgm=include_bgm,
        audio_metrics=audio_metrics,
        used_transitions=used_trans,
        multi_voice=did_multi and multi_voice,
        used_parallax=use_parallax,
        features={
            "transitions": used_trans,
            "genre_bgm": include_bgm,
            "sfx_shots": sum(1 for s in shots if (s.get("sound_effect") or "").strip()),
            "tts_failures": len(tts_failures),
            # 复用了多少条已合成的配音（reuse_voice=True 时；0 = 本次全部新合成）
            "voices_reused": voices_reused,
            "native_dialogue_shots": native_shots,
            # 让调用方/日志能区分"用 libass 烧的"和"用 PNG overlay 兜底烧的"
            "caption_engine": (
                "libass" if (burned_subtitles and libass_ok)
                else "overlay" if burned_subtitles
                else "none"
            ),
            # 左上标题卡（场景名/动作说明）—— 与底部字幕是两层，分别计数
            "title_cards": burned_title_cards,
            "title_card_engine": title_card_engine,
            "audio_mastered": audio_mastered,
            # 交付前文件级自检结论（grade / 死区 / 低运动镜 / 响度）—— 见 comic/delivery_qa.py
            "delivery_qa": delivery_qa,
        },
        caption_evidence=caption_evidence.model_dump(mode="json"),
        artifact_dependencies=artifact_dependencies,
    )


async def _burn_captions_fallback(
    video: Path,
    work_dir: Path,
    timing_shots: list[dict],
    *,
    width: int = 1080,
    video_height: int = 1920,
    padding_bottom: Optional[int] = None,
) -> bool:
    """本机缺 libass 时的字幕兜底：Chrome 渲透明 PNG + ffmpeg overlay。

    就地替换 `video`（烧完写回同一路径），返回是否真的烧上了。
    失败不抛异常 —— 字幕不该让整集出不了片，只记 warning。

    `width` / `video_height` 必须由调用方按**该片实际画布**传入：字幕带的 y 坐标
    是按画面高度算的，横屏片若沿用竖屏默认值 1080×1920，底片会被强行归一化成
    竖屏（画面上下加黑边），字幕也会错位。
    """
    from ..lead_video.subtitles_overlay import (
        Caption,
        CaptionError,
        burn_captions,
    )

    captions: list[Caption] = []
    cursor = 0.0
    for item in timing_shots:
        cap_text = caption_for_subtitle(item.get("dialogue") or "")
        try:
            dur = float(item.get("duration") or 0.0)
        except (TypeError, ValueError):
            dur = 0.0
        if cap_text and dur > 0.5:
            captions.append(Caption(cap_text, cursor + item.get("caption_start", 0.05), cursor + item.get("caption_end", dur - 0.05)))
        cursor += max(0.0, dur)
    if not captions:
        return False

    tmp = work_dir / "captions_burned.mp4"
    try:
        await burn_captions(
            video, tmp, captions,
            style="hongguo" if video_height >= 1600 else "film_standard",
            work_dir=work_dir / "caption_pngs",
            width=width,
            video_height=video_height,
            padding_bottom=padding_bottom if padding_bottom is not None else (320 if video_height >= 1600 else 180),
        )
    except (CaptionError, RuntimeError) as exc:
        logger.warning("字幕兜底烧制失败（成片仍输出，无字幕）: %s", exc)
        return False
    if not tmp.exists() or tmp.stat().st_size == 0:
        logger.warning("字幕兜底烧制未产出文件，保持无字幕成片")
        return False
    shutil.copyfile(tmp, video)
    return True
