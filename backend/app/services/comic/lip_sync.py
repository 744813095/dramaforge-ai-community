"""P8 对口型：可选后处理（依赖外部引擎时启用）。

当前能力：
- engine=none/off：伪对口型（视频轨 copy + 音频轨对齐），保证成片有声
- engine=wav2lip：预留子进程接口（需本机权重）
- engine=latent_sync / muse_talk：预留，未安装时明确报错而非静默降级

短剧对话镜头要冲头部水准，特写应对齐真实口型引擎；在引擎未配置前，
流水线仍可导出有声成片，但 qc 元数据会标记 lip_sync=passthrough。
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Optional

from ..media.ffmpeg import run_ffmpeg

SUPPORTED_ENGINES = ("none", "off", "", "wav2lip", "latent_sync", "muse_talk")


def resolve_lip_sync_engine(explicit: Optional[str] = None) -> str:
    """Prefer explicit arg, then COMIC_LIP_SYNC_ENGINE env, else none."""
    raw = (explicit if explicit is not None else os.environ.get("COMIC_LIP_SYNC_ENGINE", "none"))
    return (raw or "none").strip().lower()


async def apply_lip_sync_if_enabled(
    video_path: Path,
    audio_path: Path,
    out_path: Path,
    *,
    enabled: bool = False,
    engine: str | None = None,
) -> Path:
    """Apply lip-sync when enabled; otherwise mux audio with video (passthrough)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    engine_name = resolve_lip_sync_engine(engine)

    meta_path = out_path.with_suffix(out_path.suffix + ".lipsync.json")

    if not enabled or engine_name in ("none", "", "off"):
        if audio_path.exists():
            await run_ffmpeg([
                "-y",
                "-i", str(video_path),
                "-i", str(audio_path),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac",
                "-shortest",
                str(out_path),
            ])
        else:
            await run_ffmpeg(["-y", "-i", str(video_path), "-c", "copy", str(out_path)])
        meta_path.write_text(
            json.dumps(
                {
                    "engine": "none",
                    "mode": "passthrough",
                    "enabled": False,
                    "note": "No lip-sync engine configured; audio muxed only.",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return out_path

    if engine_name == "wav2lip":
        script = os.environ.get("WAV2LIP_INFER_SCRIPT", "").strip()
        checkpoint = os.environ.get("WAV2LIP_CHECKPOINT", "").strip()
        if not script or not Path(script).is_file() or not checkpoint:
            raise NotImplementedError(
                "Wav2Lip 未配置：请设置 WAV2LIP_INFER_SCRIPT 与 WAV2LIP_CHECKPOINT，"
                "或将 comic_production.lip_sync_engine / COMIC_LIP_SYNC_ENGINE 设为 none"
            )
        # Subprocess hook — keep out_path as final deliverable.
        import asyncio

        cmd = [
            os.environ.get("WAV2LIP_PYTHON", "python3"),
            script,
            "--checkpoint_path", checkpoint,
            "--face", str(video_path),
            "--audio", str(audio_path),
            "--outfile", str(out_path),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0 or not out_path.exists():
            raise RuntimeError(
                f"Wav2Lip failed rc={proc.returncode}: "
                f"{(stderr or stdout or b'').decode('utf-8', errors='ignore')[:400]}"
            )
        meta_path.write_text(
            json.dumps({"engine": "wav2lip", "mode": "synced", "enabled": True}, indent=2),
            encoding="utf-8",
        )
        return out_path

    if engine_name in ("latent_sync", "muse_talk"):
        raise NotImplementedError(
            f"口型引擎 {engine_name} 尚未接入；当前支持 none / wav2lip"
        )

    # Unknown engine → safe passthrough rather than crashing compose.
    if not out_path.exists():
        shutil.copy2(video_path, out_path)
    meta_path.write_text(
        json.dumps(
            {
                "engine": engine_name,
                "mode": "passthrough",
                "enabled": False,
                "note": f"unsupported engine {engine_name}",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return out_path
