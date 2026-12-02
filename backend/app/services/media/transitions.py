"""镜间转场：xfade 或硬切 concat。"""

from pathlib import Path
from typing import List, Optional

from .ffmpeg import ffmpeg_has_filter, has_audio_stream, probe_duration, run_ffmpeg
from .constants import AUDIO_ENCODE_ARGS, VIDEO_ENCODE_ARGS


ALLOWED_XFADE = {
    "fade",
    "wipeleft",
    "wiperight",
    "wipeup",
    "wipedown",
    "slideleft",
    "slideright",
    "slideup",
    "slidedown",
    "smoothleft",
    "smoothright",
    "smoothup",
    "smoothdown",
    "circlecrop",
    "rectcrop",
    "distance",
    "fadeblack",
    "fadewhite",
    "radial",
    "dissolve",
}


def normalize_xfade_name(name: Optional[str], *, default: str = "fade") -> str:
    value = str(name or default).strip().lower()
    return value if value in ALLOWED_XFADE else default


async def concat_with_transitions(
    clip_paths: list,
    out_path: Path,
    *,
    transition_durations: Optional[List[float]] = None,
    transition_names: Optional[List[str]] = None,
    default_xfade: float = 0.3,
    default_transition: str = "fade",
    audio_mode: str = "auto",
) -> Path:
    """相邻镜之间可选 xfade；transition_durations[i] > 0 表示 clip[i] 与 clip[i+1] 之间转场。

    transition_names[i] 指定该转场的 xfade 类型（fade / slideleft 等）。
    audio_mode:
      - auto: 有音轨则 acrossfade，无音轨则仅视频 xfade
      - crossfade: 强制音轨 acrossfade（无音轨时可能失败）
      - none: 仅视频 xfade
    """
    if not clip_paths:
        raise ValueError("clip 列表为空")
    if len(clip_paths) == 1:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        await run_ffmpeg(["-i", str(clip_paths[0]), "-c", "copy", str(out_path)])
        return out_path

    use_xfade = await ffmpeg_has_filter("xfade")
    tds = transition_durations or [0.0] * (len(clip_paths) - 1)
    names = transition_names or [default_transition] * (len(clip_paths) - 1)

    include_audio = audio_mode == "crossfade"
    if audio_mode == "auto":
        include_audio = await has_audio_stream(clip_paths[0])
    elif audio_mode == "none":
        include_audio = False

    if not use_xfade or not any(t > 0 for t in tds):
        list_file = out_path.parent / "concat.txt"
        lines = [f"file '{Path(c).resolve()}'" for c in clip_paths]
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        args = [
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            *VIDEO_ENCODE_ARGS,
        ]
        if include_audio:
            args.extend(AUDIO_ENCODE_ARGS)
        else:
            args.append("-an")
        args.append(str(out_path))
        await run_ffmpeg(args)
        return out_path

    # 逐步 xfade 链接
    current = clip_paths[0]
    work = out_path.parent
    for i in range(1, len(clip_paths)):
        nxt = clip_paths[i]
        td = tds[i - 1] if i - 1 < len(tds) else 0.0
        if td <= 0:
            # 硬接：先 concat 两段
            tmp = work / f"chain_{i}.mp4"
            list_file = work / f"chain_{i}.txt"
            list_file.write_text(
                f"file '{Path(current).resolve()}'\nfile '{Path(nxt).resolve()}'\n",
                encoding="utf-8",
            )
            args = [
                "-f", "concat", "-safe", "0", "-i", str(list_file),
                *VIDEO_ENCODE_ARGS,
            ]
            if include_audio:
                args.extend(AUDIO_ENCODE_ARGS)
            else:
                args.append("-an")
            args.append(str(tmp))
            await run_ffmpeg(args)
            current = tmp
            continue

        dur_a = await probe_duration(current)
        offset = max(0.01, dur_a - td)
        xfade_name = normalize_xfade_name(
            names[i - 1] if i - 1 < len(names) else default_transition,
            default=default_transition,
        )
        tmp = work / f"xfade_{i}.mp4"
        if include_audio:
            filter_complex = (
                f"[0:v][1:v]xfade=transition={xfade_name}:duration={td:.3f}:offset={offset:.3f}[v];"
                f"[0:a][1:a]acrossfade=d={td:.3f}[a]"
            )
            await run_ffmpeg([
                "-i", str(current), "-i", str(nxt),
                "-filter_complex", filter_complex,
                "-map", "[v]", "-map", "[a]",
                *VIDEO_ENCODE_ARGS, *AUDIO_ENCODE_ARGS,
                str(tmp),
            ])
        else:
            filter_complex = (
                f"[0:v][1:v]xfade=transition={xfade_name}:duration={td:.3f}:offset={offset:.3f}[v]"
            )
            await run_ffmpeg([
                "-i", str(current), "-i", str(nxt),
                "-filter_complex", filter_complex,
                "-map", "[v]",
                *VIDEO_ENCODE_ARGS,
                "-an",
                str(tmp),
            ])
        current = tmp

    out_path.parent.mkdir(parents=True, exist_ok=True)
    await run_ffmpeg(["-i", str(current), "-c", "copy", str(out_path)])
    return out_path
