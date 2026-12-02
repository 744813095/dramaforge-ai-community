"""红果短剧可上传发布包。

技术口径按创作者侧稳定要求：竖屏 1080×1920、H.264、AAC 立体声、
单集不少于 60 秒、硬字幕、竖版封面、剧名和简介可直接粘贴。
这里生成的是上传包，不登录红果后台代发。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ..media.ffmpeg import run_ffmpeg

HONGGUO_MIN_EPISODE_SECONDS = 60.0
HONGGUO_MIN_BITRATE_KBPS = 4500
HONGGUO_SIZE = (1080, 1920)
HONGGUO_MIN_DIALOGUE_CHARS = 220
HONGGUO_CHARS_PER_SEC = 4.5
DRAMA_TITLE_MAX = 16
EPISODE_TITLE_MAX = 20
DESCRIPTION_MAX = 200


def spoken_chars(dialogues: list[str]) -> int:
    return sum(len("".join((line or "").split())) for line in dialogues)


def assess_hongguo_speech(dialogues: list[str]) -> list[dict[str, str]]:
    """红果正片靠说满一分钟，不靠静音把片子垫长。"""
    chars = spoken_chars(dialogues)
    spoken = [line for line in dialogues if (line or "").strip()]
    blockers: list[dict[str, str]] = []
    if chars < HONGGUO_MIN_DIALOGUE_CHARS:
        seconds = round(chars / HONGGUO_CHARS_PER_SEC, 1)
        blockers.append({
            "code": "speech",
            "detail": f"对白只有 {chars} 字（约 {seconds} 秒），红果正片至少 {HONGGUO_MIN_DIALOGUE_CHARS} 字",
        })
    if dialogues and not (dialogues[0] or "").strip():
        blockers.append({"code": "hook", "detail": "第一镜没有台词，前几秒抓不住人"})
    if len(dialogues) > 1 and not (dialogues[-1] or "").strip():
        blockers.append({"code": "cliffhanger", "detail": "最后一镜没有台词，结尾没有钩子"})
    if spoken and len(spoken) < 8:
        blockers.append({
            "code": "dialogue_coverage",
            "detail": f"只有 {len(spoken)} 镜有台词，正片至少 8 镜在说话",
        })
    return blockers


def clip_text(text: str, limit: int) -> str:
    compact = " ".join((text or "").split())
    return compact[:limit]


def clip_title(text: str, limit: int) -> str:
    """优先保留一段完整标题，避免红果剧名被从中间截断。"""
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    parts = [part for part in __import__("re").split(r"[·|\-—｜/\s]+", compact) if part]
    fitting = [part for part in parts if 2 <= len(part) <= limit]
    if fitting:
        return max(fitting, key=len)
    return compact[:limit]


def build_hongguo_manifest(
    *,
    drama_title: str,
    episode_number: int,
    episode_title: str,
    description: str,
    tags: list[str],
    video: dict[str, Any],
    dialogues: Optional[list[str]] = None,
) -> dict[str, Any]:
    """把一集收成红果后台能直接填的字段，并给出能不能传的检查。"""
    drama = clip_title(drama_title, DRAMA_TITLE_MAX) or "未命名短剧"
    episode_name = clip_title(episode_title, EPISODE_TITLE_MAX) or f"第{episode_number}集"
    summary = clip_text(description, DESCRIPTION_MAX)
    blockers: list[dict[str, str]] = []
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    if (width, height) != HONGGUO_SIZE:
        blockers.append({
            "code": "canvas",
            "detail": f"画面 {width}x{height}，红果要 {HONGGUO_SIZE[0]}x{HONGGUO_SIZE[1]}",
        })
    duration = float(video.get("duration") or 0)
    if duration < HONGGUO_MIN_EPISODE_SECONDS:
        blockers.append({
            "code": "duration",
            "detail": f"时长 {duration:.1f}s，红果单集至少 {int(HONGGUO_MIN_EPISODE_SECONDS)} 秒",
        })
    bitrate = int(video.get("bitrate_kbps") or 0)
    if bitrate and bitrate < HONGGUO_MIN_BITRATE_KBPS:
        blockers.append({
            "code": "bitrate",
            "detail": f"码率 {bitrate} kbps，低于 {HONGGUO_MIN_BITRATE_KBPS}",
        })
    if int(video.get("channels") or 0) < 2:
        blockers.append({"code": "audio", "detail": "红果要立体声"})
    if dialogues is not None:
        blockers.extend(assess_hongguo_speech(dialogues))
    return {
        "platform": "hongguo",
        "drama_title": drama,
        "episode_number": episode_number,
        "episode_title": episode_name,
        "description": summary,
        "tags": [clip_text(tag, 8) for tag in tags if clip_text(tag, 8)][:5],
        "video": video,
        "files": {
            "video": "episode.mp4",
            "subtitle": "episode.srt",
            "cover": "cover.jpg",
        },
        "ready": not blockers,
        "blockers": blockers,
    }


async def probe_video_facts(path: Path) -> dict[str, Any]:
    import asyncio
    import json as _json

    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration,bit_rate:stream=codec_type,codec_name,width,height,channels,sample_rate",
        "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    data = _json.loads(out.decode() or "{}")
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    bitrate = int(fmt.get("bit_rate") or 0) // 1000
    return {
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "video_codec": video.get("codec_name") or "",
        "audio_codec": audio.get("codec_name") or "",
        "channels": int(audio.get("channels") or 0),
        "sample_rate": int(audio.get("sample_rate") or 0),
        "duration": round(float(fmt.get("duration") or 0), 2),
        "bitrate_kbps": bitrate,
    }


async def ensure_min_video_bitrate(path: Path, min_kbps: int = HONGGUO_MIN_BITRATE_KBPS) -> None:
    """码率不够时只重编画面，声道和响度保持不动。"""
    facts = await probe_video_facts(path)
    if facts["bitrate_kbps"] >= min_kbps:
        return
    boosted = path.with_name(path.stem + ".bitrate.mp4")
    await run_ffmpeg([
        "-i", str(path),
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{min_kbps}k",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        str(boosted),
    ])
    boosted.replace(path)


async def extract_cover(video: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    await run_ffmpeg([
        "-ss", "0.8", "-i", str(video),
        "-frames:v", "1",
        "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
        str(dest),
    ])
    return dest


async def finalize_hongguo_release(
    db: AsyncSession,
    episode_id: int,
    video_path: Path,
    *,
    loudness_lufs: Optional[float] = None,
) -> dict[str, Any]:
    """在已通过交货门的成片旁写上封面、红果字段和上传 ZIP。"""
    from ...models.project import Episode
    from .export_pack import build_episode_release_zip
    from .publish_pack import build_comic_publish_pack

    await db.commit()
    export_dir = video_path.parent
    cover = export_dir / "cover.jpg"
    if not cover.exists():
        await extract_cover(video_path, cover)
    facts = await probe_video_facts(video_path)
    if loudness_lufs is not None:
        facts["loudness_lufs"] = round(float(loudness_lufs), 1)
    pack = await build_comic_publish_pack(db, episode_id, use_ai=False)
    episode = await db.get(Episode, episode_id)
    episode_number = episode.episode_number if episode is not None else 1
    episode_title = (episode.title if episode is not None else "") or f"第{episode_number}集"
    from ...models.storyboard import Storyboard
    from sqlalchemy import select

    rows = list((await db.execute(
        select(Storyboard.dialogue).where(Storyboard.episode_id == episode_id).order_by(Storyboard.shot_number)
    )).all())
    dialogues = [row[0] or "" for row in rows]
    manifest = build_hongguo_manifest(
        drama_title=str(pack.get("recommended_title") or ""),
        episode_number=episode_number,
        episode_title=episode_title,
        description=str(pack.get("description") or ""),
        tags=list(pack.get("hashtags") or []),
        video=facts,
        dialogues=dialogues,
    )
    (export_dir / "hongguo.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    zip_path = await build_episode_release_zip(db, episode_id)
    manifest["zip"] = zip_path.name
    return manifest
