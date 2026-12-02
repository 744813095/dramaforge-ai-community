"""HTML/PPT slide rendering for AI knowledge videos.

The HTML is shaped like a minimal HyperFrames standalone composition so the
visual source can later evolve into a full HyperFrames render pipeline.
Supports progressive reveal_step for PPT-style bullet builds.
"""

from __future__ import annotations

import asyncio
import html
import shutil
from pathlib import Path
from typing import Optional


SLIDE_SIZE = (1920, 1080)
CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome",
    "chromium",
    "chromium-browser",
)


def find_chrome_executable() -> str | None:
    for candidate in CHROME_CANDIDATES:
        path = Path(candidate)
        if path.exists():
            return str(path)
        found = shutil.which(candidate)
        if found:
            return found
    return None


def build_ending_slide(total_slides: int) -> dict:
    return {
        "shot_number": total_slides + 1,
        "title": "每天一个 AI 实用技巧",
        "narration": "",
        "on_screen_text": "关注 / 收藏 / 明天继续拆一个能落地的 AI 方法",
        "bullets": ["关注", "收藏", "明天继续"],
        "build_steps": [{"reveal": 3, "narration_slice": ""}],
        "build_step_count": 1,
        "visual_prompt": "16:9 horizontal clean AI knowledge video ending slide",
        "duration": 4,
        "motion": {"type": "still"},
        "transition": "fade",
        "is_ending": True,
    }


def build_slide_html(
    shot: dict,
    *,
    slide_number: int,
    total_slides: int,
    size: tuple[int, int] = SLIDE_SIZE,
    reveal_step: Optional[int] = None,
) -> str:
    width, height = size
    title = _escape(shot.get("title") or "AI 知识视频")
    kicker = "AI KNOWLEDGE"
    if shot.get("is_ending"):
        kicker = "THANKS FOR WATCHING"
    bullets = _shot_bullets(shot)
    max_reveal = len(bullets)
    if reveal_step is None:
        # Fully revealed final state when caller omits step.
        step = max_reveal
    else:
        step = max(0, min(int(reveal_step), max_reveal))
    on_screen = _escape(
        shot.get("on_screen_text")
        or (bullets[0] if bullets else "")
        or shot.get("narration")
        or ""
    )
    narration = _escape(shot.get("narration") or "")
    slide_label = f"{slide_number:02} / {total_slides:02}"
    blocks = _build_blocks(shot, reveal_step=step)
    ending_class = " ending" if shot.get("is_ending") else ""
    lead_visible = " is-visible"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width={width}, height={height}, initial-scale=1">
  <title>{title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      width: {width}px;
      height: {height}px;
      overflow: hidden;
      background: #f7f9fc;
      font-family: "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", -apple-system, BlinkMacSystemFont, sans-serif;
      color: #111827;
    }}
    [data-composition-id="ai-knowledge-slide"] {{
      position: relative;
      width: {width}px;
      height: {height}px;
      background:
        radial-gradient(circle at 86% 12%, rgba(6, 182, 212, 0.18), transparent 28%),
        radial-gradient(circle at 8% 86%, rgba(37, 99, 235, 0.13), transparent 30%),
        #f7f9fc;
      overflow: hidden;
    }}
    .scene-content {{
      width: 100%;
      height: 100%;
      padding: 82px 112px 78px;
      display: grid;
      grid-template-rows: auto 1fr auto;
      gap: 44px;
    }}
    .topbar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      color: #2563eb;
      font-size: 28px;
      font-weight: 800;
      letter-spacing: 0;
    }}
    .brand {{
      display: inline-flex;
      align-items: center;
      gap: 16px;
    }}
    .brand-dot {{
      width: 18px;
      height: 18px;
      border-radius: 999px;
      background: #06b6d4;
      box-shadow: 0 0 0 10px rgba(6, 182, 212, 0.12);
    }}
    .slide-no {{
      color: #475467;
      font-size: 24px;
      font-variant-numeric: tabular-nums;
    }}
    .main {{
      display: grid;
      grid-template-columns: minmax(0, 1.16fr) minmax(460px, 0.84fr);
      gap: 56px;
      align-items: center;
    }}
    .copy {{
      min-width: 0;
    }}
    h1 {{
      margin: 0;
      max-width: 1030px;
      font-size: 86px;
      line-height: 1.08;
      letter-spacing: 0;
      color: #111827;
      opacity: 0;
      transform: translateY(28px);
    }}
    h1.is-visible {{
      opacity: 1;
      transform: translateY(0);
    }}
    .lead {{
      margin-top: 34px;
      max-width: 980px;
      color: #475467;
      font-size: 38px;
      line-height: 1.42;
      font-weight: 650;
      opacity: 0;
      transform: translateY(18px);
    }}
    .lead.is-visible {{
      opacity: 1;
      transform: translateY(0);
    }}
    .visual {{
      min-height: 560px;
      padding: 34px;
      border: 2px solid #dbe7f5;
      border-radius: 32px;
      background: rgba(255, 255, 255, 0.82);
      box-shadow: 0 30px 80px rgba(22, 47, 92, 0.12);
      display: grid;
      gap: 22px;
      align-content: center;
    }}
    .block {{
      min-height: 116px;
      padding: 24px 26px;
      border-radius: 24px;
      background: #ffffff;
      border: 1px solid #dbe7f5;
      display: flex;
      align-items: center;
      gap: 18px;
      color: #111827;
      font-size: 31px;
      font-weight: 750;
      line-height: 1.25;
      opacity: 0;
      transform: translateX(40px);
    }}
    .block.is-visible {{
      opacity: 1;
      transform: translateX(0);
    }}
    .block.is-active {{
      border-color: #2563eb;
      box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.18);
      background: #f3f8ff;
    }}
    .block:nth-child(2).is-visible {{ transform: translateX(28px); }}
    .block:nth-child(3).is-visible {{ transform: translateX(56px); }}
    .block.is-hidden {{
      opacity: 0.18;
      transform: translateX(40px);
    }}
    .index {{
      flex: 0 0 auto;
      width: 54px;
      height: 54px;
      border-radius: 18px;
      display: grid;
      place-items: center;
      color: #ffffff;
      background: #2563eb;
      font-size: 24px;
      font-variant-numeric: tabular-nums;
    }}
    .bottom {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 30px;
      color: #475467;
      font-size: 28px;
    }}
    .rule {{
      height: 8px;
      flex: 1;
      border-radius: 999px;
      background: linear-gradient(90deg, #2563eb, #06b6d4, #facc15);
    }}
    .ending h1 {{ font-size: 96px; }}
    .ending .main {{
      grid-template-columns: 1fr;
      text-align: center;
    }}
    .ending .lead {{
      margin-left: auto;
      margin-right: auto;
      font-size: 46px;
      color: #2563eb;
    }}
    .ending .visual {{ display: none; }}
  </style>
</head>
<body>
  <div data-composition-id="ai-knowledge-slide" data-width="{width}" data-height="{height}" data-reveal-step="{step}" class="slide{ending_class}">
    <div class="scene-content">
      <header class="topbar">
        <div class="brand"><span class="brand-dot"></span><span>{kicker}</span></div>
        <div class="slide-no">{slide_label}</div>
      </header>
      <main class="main">
        <section class="copy">
          <h1 class="is-visible">{title}</h1>
          <div class="lead{lead_visible}">{on_screen}</div>
        </section>
        <aside class="visual" aria-label="AI knowledge slide blocks">
          {blocks}
        </aside>
      </main>
      <footer class="bottom">
        <span>{_compact(narration, 42) or "DramaForge · AI 知识视频"}</span>
        <span class="rule"></span>
      </footer>
    </div>
  </div>
</body>
</html>
"""


def write_slide_html(
    shot: dict,
    out_path: Path,
    *,
    slide_number: int,
    total_slides: int,
    size: tuple[int, int] = SLIDE_SIZE,
    reveal_step: Optional[int] = None,
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        build_slide_html(
            shot,
            slide_number=slide_number,
            total_slides=total_slides,
            size=size,
            reveal_step=reveal_step,
        ),
        encoding="utf-8",
    )
    return out_path


async def render_html_slide_image(
    shot: dict,
    out_path: Path,
    *,
    slide_number: int,
    total_slides: int,
    size: tuple[int, int] = SLIDE_SIZE,
    reveal_step: Optional[int] = None,
    timeout: float = 60.0,
) -> Path:
    chrome = find_chrome_executable()
    if not chrome:
        raise RuntimeError("未找到 Chrome/Chromium，无法截图 HTML slide")

    out_path = Path(out_path)
    html_path = out_path.with_suffix(".html")
    write_slide_html(
        shot,
        html_path,
        slide_number=slide_number,
        total_slides=total_slides,
        size=size,
        reveal_step=reveal_step,
    )
    width, height = size
    cmd = [
        chrome,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        f"--window-size={width},{height}",
        f"--screenshot={out_path}",
        html_path.resolve().as_uri(),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise RuntimeError(f"HTML slide 截图超时（>{timeout:.0f}s）")
    if proc.returncode != 0 or not out_path.exists():
        detail = (stderr or stdout or b"").decode("utf-8", errors="ignore")[-500:]
        raise RuntimeError(f"HTML slide 截图失败: {detail}")
    return out_path


def _shot_bullets(shot: dict) -> list[str]:
    raw = shot.get("bullets")
    if isinstance(raw, list) and raw:
        return [str(item).strip() for item in raw if str(item).strip()][:3]
    source = shot.get("on_screen_text") or shot.get("narration") or shot.get("title") or ""
    parts = [part.strip(" ，,。；;") for part in _split_phrases(str(source)) if part.strip(" ，,。；;")]
    if not parts:
        parts = ["提出问题", "解释方法", "给出行动"]
    while len(parts) < 3:
        defaults = ["核心价值", "使用场景", "下一步行动"]
        parts.append(defaults[len(parts)])
    return parts[:3]


def _build_blocks(shot: dict, *, reveal_step: int) -> str:
    parts = _shot_bullets(shot)
    blocks: list[str] = []
    for i, text in enumerate(parts, start=1):
        if reveal_step <= 0:
            state = "is-hidden"
        elif i < reveal_step:
            state = "is-visible"
        elif i == reveal_step:
            state = "is-visible is-active"
        else:
            state = "is-hidden"
        blocks.append(
            f'<div class="block {state}" data-bullet="{i}">'
            f'<span class="index">{i:02}</span><span>{_compact(text, 18)}</span></div>'
        )
    return "\n".join(blocks)


def _split_phrases(text: str) -> list[str]:
    separators = ["，", "。", "；", ";", "、", "：", ":"]
    normalized = text
    for sep in separators:
        normalized = normalized.replace(sep, "|")
    return normalized.split("|")


def _escape(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def _compact(value: str, max_chars: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= max_chars:
        return _escape(text)
    return _escape(text[: max_chars - 1].rstrip() + "…")
