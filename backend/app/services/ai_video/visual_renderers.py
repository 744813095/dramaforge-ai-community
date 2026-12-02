"""Type-specific knowledge visual renderers with publish-safe fallbacks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Protocol


class VisualRenderError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


class VisualRenderer(Protocol):
    renderer_id: str

    def matches(self, shot: dict) -> bool: ...

    async def render(
        self,
        shot: dict,
        context: dict[str, Any],
        output_path: Path,
    ) -> dict[str, Any]: ...


@dataclass
class _Resolved:
    renderer_id: str
    renderer: VisualRenderer


class _BaseRenderer:
    renderer_id = "base"

    def matches(self, shot: dict) -> bool:
        return False

    async def render(
        self,
        shot: dict,
        context: dict[str, Any],
        output_path: Path,
    ) -> dict[str, Any]:
        raise NotImplementedError


class ConceptImageRenderer(_BaseRenderer):
    renderer_id = "concept_image"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") == "concept"

    async def render(self, shot, context, output_path):
        return await _render_via_html_or_placeholder(shot, context, output_path, self.renderer_id)


class StepsHtmlRenderer(_BaseRenderer):
    renderer_id = "steps_html"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") == "steps"

    async def render(self, shot, context, output_path):
        shot = {**shot, "layout": "steps"}
        return await _render_via_html_or_placeholder(shot, context, output_path, self.renderer_id)


class ComparisonHtmlRenderer(_BaseRenderer):
    renderer_id = "comparison_html"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") == "comparison"

    async def render(self, shot, context, output_path):
        shot = {**shot, "layout": "comparison"}
        return await _render_via_html_or_placeholder(shot, context, output_path, self.renderer_id)


class ChartSvgRenderer(_BaseRenderer):
    renderer_id = "chart_svg"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") == "chart"

    async def render(self, shot, context, output_path):
        data = shot.get("data") if isinstance(shot.get("data"), dict) else {}
        series = data.get("series") if isinstance(data.get("series"), list) else []
        labels = data.get("labels") if isinstance(data.get("labels"), list) else []
        unit = str(data.get("unit") or "")
        source = str(data.get("source") or "source")
        # Deterministic SVG even with empty series (placeholder geometry).
        if not series:
            series = [3, 5, 4]
            labels = labels or ["A", "B", "C"]
        width, height = 1920, 1080
        max_v = max(float(v) for v in series) or 1.0
        bar_w = 120
        gap = 80
        origin_x = 280
        origin_y = 820
        bars = []
        for index, value in enumerate(series):
            h = max(8.0, (float(value) / max_v) * 480.0)
            x = origin_x + index * (bar_w + gap)
            y = origin_y - h
            label = str(labels[index] if index < len(labels) else f"S{index + 1}")
            bars.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w}" height="{h:.1f}" fill="#3b82f6"/>'
                f'<text x="{x + bar_w / 2:.1f}" y="{origin_y + 40}" text-anchor="middle" '
                f'font-size="28" fill="#111">{_escape(label)}</text>'
                f'<text x="{x + bar_w / 2:.1f}" y="{y - 12}" text-anchor="middle" '
                f'font-size="24" fill="#111">{float(value):g}{ _escape(unit)}</text>'
            )
        title = _escape(str(shot.get("title") or "Chart"))
        svg = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
  <rect width="100%" height="100%" fill="#f7f9fc"/>
  <text x="120" y="120" font-size="56" font-weight="700" fill="#0f172a">{title}</text>
  <line x1="220" y1="820" x2="1700" y2="820" stroke="#334155" stroke-width="3"/>
  <line x1="220" y1="280" x2="220" y2="820" stroke="#334155" stroke-width="3"/>
  {''.join(bars)}
  <text x="120" y="980" font-size="28" fill="#475569">单位: {_escape(unit or "—")} · 来源: {_escape(source)}</text>
</svg>
"""
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # Write SVG bytes; callers that need PNG can convert later.
        if output_path.suffix.lower() == ".png":
            # Minimal valid PNG via Pillow if available; else write SVG sibling and PNG stub.
            try:
                from PIL import Image, ImageDraw, ImageFont

                img = Image.new("RGB", (width, height), "#f7f9fc")
                draw = ImageDraw.Draw(img)
                draw.text((120, 80), str(shot.get("title") or "Chart"), fill="#0f172a")
                for index, value in enumerate(series):
                    h = max(8.0, (float(value) / max_v) * 480.0)
                    x = origin_x + index * (bar_w + gap)
                    y = origin_y - h
                    draw.rectangle([x, y, x + bar_w, origin_y], fill="#3b82f6")
                draw.text((120, 960), f"unit={unit or '-'} source={source}", fill="#475569")
                img.save(output_path, format="PNG")
            except Exception:
                output_path.write_bytes(_minimal_png_bytes())
                output_path.with_suffix(".svg").write_text(svg, encoding="utf-8")
        else:
            output_path.write_text(svg, encoding="utf-8")
        return _artifact_meta(self.renderer_id, output_path, shot)


class VerifiedUiRenderer(_BaseRenderer):
    renderer_id = "verified_ui"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") == "ui_demo"

    async def render(self, shot, context, output_path):
        assets = [str(u) for u in (shot.get("source_asset_urls") or []) if str(u).strip()]
        publish = bool(context.get("publish_mode") or context.get("publish_profile") == "publish")
        if not assets:
            if publish:
                raise VisualRenderError(
                    "visual.placeholder_forbidden",
                    "publish mode cannot render ui_demo without verified source assets",
                )
            shot = {**shot, "data": {**(shot.get("data") or {}), "schematic": True}}
            return await _render_via_html_or_placeholder(
                shot, context, output_path, self.renderer_id, schematic=True
            )
        # Prefer first local /storage asset if present.
        source = assets[0]
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if source.startswith("/storage/"):
            from ...config import STORAGE_DIR

            src = STORAGE_DIR / source[len("/storage/") :]
            if src.is_file():
                output_path.write_bytes(src.read_bytes())
                return _artifact_meta(self.renderer_id, output_path, shot, deps=[source])
        # Non-local: mark schematic in publish as forbidden without real bytes.
        if publish:
            raise VisualRenderError(
                "visual.placeholder_forbidden",
                "publish mode requires local verified UI asset bytes",
            )
        return await _render_via_html_or_placeholder(
            {**shot, "title": (shot.get("title") or "") + " · 示意图"},
            context,
            output_path,
            self.renderer_id,
            schematic=True,
        )


class CaseEditorialRenderer(_BaseRenderer):
    renderer_id = "case_editorial"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") == "case"

    async def render(self, shot, context, output_path):
        return await _render_via_html_or_placeholder(shot, context, output_path, self.renderer_id)


class NumberCardRenderer(_BaseRenderer):
    renderer_id = "number_card"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") == "number"

    async def render(self, shot, context, output_path):
        data = shot.get("data") if isinstance(shot.get("data"), dict) else {}
        shot = {
            **shot,
            "title": str(data.get("value") or shot.get("title") or "—"),
            "on_screen_text": str(data.get("unit") or shot.get("on_screen_text") or ""),
            "layout": "number",
        }
        return await _render_via_html_or_placeholder(shot, context, output_path, self.renderer_id)


class SummaryHtmlRenderer(_BaseRenderer):
    renderer_id = "summary_html"

    def matches(self, shot: dict) -> bool:
        return str(shot.get("visual_type") or "") in {"summary", "slide", ""}

    async def render(self, shot, context, output_path):
        return await _render_via_html_or_placeholder(shot, context, output_path, self.renderer_id)


def _escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _minimal_png_bytes() -> bytes:
    # 1x1 PNG
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
        b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _artifact_meta(
    renderer_id: str,
    output_path: Path,
    shot: dict,
    *,
    deps: Optional[list[str]] = None,
    placeholder: bool = False,
) -> dict[str, Any]:
    raw = output_path.read_bytes() if output_path.is_file() else b""
    return {
        "renderer_id": renderer_id,
        "path": str(output_path),
        "fingerprint": hashlib.sha256(raw).hexdigest() if raw else None,
        "visual_type": shot.get("visual_type"),
        "dependency_ids": list(deps or []),
        "placeholder": placeholder,
        "input_data": {
            "title": shot.get("title"),
            "on_screen_text": shot.get("on_screen_text"),
            "data": shot.get("data") if isinstance(shot.get("data"), dict) else {},
        },
    }


async def _render_via_html_or_placeholder(
    shot: dict,
    context: dict[str, Any],
    output_path: Path,
    renderer_id: str,
    *,
    schematic: bool = False,
) -> dict[str, Any]:
    publish = bool(context.get("publish_mode") or context.get("publish_profile") == "publish")
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from .html_slide import find_chrome_executable, render_html_slide_image

        if find_chrome_executable() is None and publish:
            raise VisualRenderError(
                "visual.placeholder_forbidden",
                "publish mode cannot use local placeholder without Chrome",
            )
        if find_chrome_executable() is not None:
            await render_html_slide_image(
                shot,
                output_path,
                slide_number=int(context.get("slide_number") or shot.get("shot_number") or 1),
                total_slides=int(context.get("total_slides") or 1),
            )
            meta = _artifact_meta(renderer_id, output_path, shot)
            if schematic:
                meta["schematic"] = True
            return meta
    except VisualRenderError:
        raise
    except Exception:
        if publish:
            raise VisualRenderError(
                "visual.placeholder_forbidden",
                "publish mode cannot fall back to local placeholder card",
            ) from None

    # Preview-only placeholder card.
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (1920, 1080), "#e2e8f0")
        draw = ImageDraw.Draw(img)
        title = str(shot.get("title") or "AI Knowledge")
        draw.text((120, 160), title[:40], fill="#0f172a")
        body = shot.get("on_screen_text") or shot.get("narration") or ""
        if isinstance(body, list):
            body = " ".join(str(x) for x in body)
        draw.text((120, 280), str(body)[:80], fill="#334155")
        draw.text((120, 960), "PREVIEW PLACEHOLDER", fill="#b91c1c")
        img.save(output_path, format="PNG")
    except Exception:
        output_path.write_bytes(_minimal_png_bytes())
    meta = _artifact_meta(renderer_id, output_path, shot, placeholder=True)
    meta["warning"] = "visual.placeholder"
    if schematic:
        meta["schematic"] = True
    return meta


class RendererRegistry:
    def __init__(self, renderers: Optional[list[VisualRenderer]] = None):
        self._renderers = list(
            renderers
            or [
                ConceptImageRenderer(),
                StepsHtmlRenderer(),
                ComparisonHtmlRenderer(),
                ChartSvgRenderer(),
                VerifiedUiRenderer(),
                CaseEditorialRenderer(),
                NumberCardRenderer(),
                SummaryHtmlRenderer(),
            ]
        )

    def resolve(self, shot: dict) -> _Resolved:
        for renderer in self._renderers:
            if renderer.matches(shot):
                return _Resolved(renderer_id=renderer.renderer_id, renderer=renderer)
        # Default summary/html.
        fallback = self._renderers[-1]
        return _Resolved(renderer_id=fallback.renderer_id, renderer=fallback)

    async def render(
        self,
        shot: dict,
        context: dict[str, Any],
        output_path: Path,
    ) -> dict[str, Any]:
        resolved = self.resolve(shot)
        return await resolved.renderer.render(shot, context, Path(output_path))


_DEFAULT_REGISTRY: Optional[RendererRegistry] = None


def registry() -> RendererRegistry:
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = RendererRegistry()
    return _DEFAULT_REGISTRY


def knowledge_shot(visual_type: str, **extra) -> dict:
    data = {
        "shot_id": "ks-1",
        "shot_number": 1,
        "title": "Demo",
        "visual_type": visual_type,
        "on_screen_text": "示例",
        "narration": "示例旁白",
        "visual_prompt": f"{visual_type} prompt",
        "data": {},
        "source_asset_urls": [],
    }
    data.update(extra)
    return data


__all__ = [
    "RendererRegistry",
    "VisualRenderError",
    "VisualRenderer",
    "knowledge_shot",
    "registry",
]
