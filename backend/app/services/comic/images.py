"""漫剧出图：参考图链写入 prompt（兼容不支持图生图的 OpenAI 接口）。"""

from __future__ import annotations

import hashlib
import functools
import mimetypes
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from ...config import STORAGE_DIR


def storage_url(path: Path) -> str:
    return "/storage/" + path.relative_to(STORAGE_DIR).as_posix()


def is_remote_image(url: str) -> bool:
    return url.startswith("http://") or url.startswith("https://")


def localize_image_url(url: str, dest_subdir: str) -> str:
    """把远程图下载到 storage，返回 /storage/... 本地 URL。"""
    if not url or url.startswith("/storage/"):
        return url
    if not is_remote_image(url):
        return url

    dest_dir = STORAGE_DIR / dest_subdir
    dest_dir.mkdir(parents=True, exist_ok=True)
    parsed = urlparse(url)
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        suffix = ".png"
    filename = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + suffix
    target = dest_dir / filename
    if target.exists() and target.stat().st_size > 0:
        return storage_url(target)

    req = Request(url, headers={"User-Agent": "DramaForge/0.1"})
    with urlopen(req, timeout=90) as resp:
        data = resp.read()
    if not data:
        raise RuntimeError("远程图片为空")
    target.write_bytes(data)
    return storage_url(target)


def localize_generated_image(url: str, episode_id: int, shot_number: int) -> str:
    """生成图落盘（同步下载），避免外链过期。失败时返回原 URL，让调用方继续。"""
    if not url or url.startswith("/storage/"):
        return url
    dest_dir = STORAGE_DIR / "comic" / str(episode_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    if not is_remote_image(url):
        return url
    parsed = urlparse(url)
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        suffix = ".png"
    target = dest_dir / f"shot_{shot_number:03}_{uuid.uuid4().hex[:8]}{suffix}"
    try:
        req = Request(url, headers={"User-Agent": "DramaForge/0.1"})
        with urlopen(req, timeout=60) as resp:
            data = resp.read()
        if not data:
            raise RuntimeError(f"下载空内容: {url[:80]}")
        target.write_bytes(data)
        # 校验：必须是真的图片文件（>= 1KB）
        if target.stat().st_size < 1024:
            target.unlink(missing_ok=True)
            raise RuntimeError(f"下载图片过小: {target.stat().st_size}B")
        return storage_url(target)
    except Exception:
        # fallback：返回原 URL（pipeline 仍能跑，外链会过期但先用着）
        return url


async def resolve_local_image_path(img: str) -> Path:
    """解析分镜图为本地 Path（/storage/ 或远程下载）。"""
    if img.startswith("/storage/"):
        return STORAGE_DIR / img[len("/storage/") :]
    if is_remote_image(img):
        url = localize_image_url(img, "comic_sources")
        return STORAGE_DIR / url.removeprefix("/storage/")
    return Path(img)


def append_reference_hints(prompt: str, reference_urls: list[str]) -> str:
    """无原生 reference API 时，把参考图语义写进 prompt。"""
    if not reference_urls:
        return prompt
    hints = []
    for idx, url in enumerate(reference_urls[:3]):
        label = "上一镜画面" if idx == 0 and len(reference_urls) > 1 else "角色设定参考"
        if idx == 0 and len(reference_urls) == 1:
            label = "上一镜或角色参考"
        hints.append(f"{label}：保持与参考图同一角色脸型发型服装与场景光线")
    block = " ".join(hints)
    return f"{prompt.strip()} {block} Same character identity as reference frames.".strip()[:2800]


def is_prop_insert(sb) -> bool:
    return (sb.motion or {}).get("frame_subject") in {"手部", "道具"}


def visible_frame_cast(raw, compiled) -> list[dict]:
    """角色库可以为空。保留真正入画的脸，演员名单仍可含只出声或露手的人物。"""
    if raw.get("frame_subject") in {"手部", "道具"}:
        return []
    cast = raw.get("frame_cast")
    if not isinstance(cast, list):
        names = list(compiled.get("characters") or [])
        if raw.get("frame_subject") == "人脸":
            names = [compiled.get("focus_actor") or (names[0] if names else "")]
        cast = [{"name": name} for name in names]
    result = []
    seen = set()
    for person in cast:
        if not isinstance(person, dict) or not isinstance(person.get("name"), str):
            continue
        name = person["name"].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        pos = person.get("position")
        appearance = person.get("appearance")
        result.append({"name": name, "position": pos if pos in ("左", "中", "右") else "",
                       "appearance": appearance.strip()[:200] if isinstance(appearance, str) else ""})
    return result


@functools.lru_cache(maxsize=128)
def _frame_faces(path: Path, modified: int):
    from PIL import Image
    from ..face_consistency.bridge import get_working_embedder

    detector = get_working_embedder()
    if detector is None:
        return []
    with Image.open(path) as image:
        width, height = image.size
    faces = []
    for face in detector.analyze(str(path)).get("faces", []):
        x1, y1, x2, y2 = face["bbox"]
        w, h = x2 - x1, y2 - y1
        if min(w, h) < 40:
            continue
        # 保留发际、轮廓和领口；独立头像不携带旧镜对手或整个台面。
        box = (max(0, int(x1 - 0.20*w)), max(0, int(y1 - 0.42*h)),
               min(width, int(x2 + 0.20*w)), min(height, int(y2 + 0.55*h)))
        center = (x1 + x2) / (2 * width)
        faces.append(("左" if center < 0.43 else "右" if center > 0.57 else "中", box, face["embedding"]))
    return faces


def _local_faces(url):
    if not url or not url.startswith("/storage/"):
        return []
    path = STORAGE_DIR / url.removeprefix("/storage/")
    try:
        return _frame_faces(path, path.stat().st_mtime_ns)
    except (AttributeError, RuntimeError, ValueError, OSError):
        return []


class LandscapeFrameReferences:
    """随分镜顺序累积定妆，每张新首帧至多分析一次，已锁定的角色不再检测。"""

    def __init__(self):
        self.anchors = {}
        self.appearances = {}

    def observe(self, shot):
        from .face_compare import cosine_similarity

        cast = (shot.motion or {}).get("frame_cast") or []
        for person in cast:
            if person.get("appearance"):
                self.appearances.setdefault(person["name"], person["appearance"])
        url = shot.first_frame_image
        if not url or not any(p["name"] not in self.anchors for p in cast):
            return
        faces = _local_faces(url)
        for person in cast:
            name, pos = person["name"], person.get("position", "")
            if name in self.anchors:
                continue
            if len(cast) == 1 and len(faces) == 1 and (not pos or pos == faces[0][0]):
                matches = faces
            elif pos and sum(p.get("position") == pos for p in cast) == 1:
                matches = [face for face in faces if face[0] == pos]
            else:
                matches = []
            if len(matches) != 1:
                continue
            _, box, embedding = matches[0]
            if any(cosine_similarity(embedding, known[2]) >= 0.55 for known in self.anchors.values()):
                continue
            self.anchors[name] = (url, box, embedding)


def landscape_frame_inputs(sb, characters, state: LandscapeFrameReferences, use_references=True,
                           *, recipe_name=None, director_name=None, style=None):
    """给 Agnes 的首帧取景和身份参考。参考顺序与提示中标注的人名完全对应。"""
    from ..media.image_reference import storage_image_reference

    prompt = landscape_frame_prompt(sb, recipe_name=recipe_name, director_name=director_name, style=style)
    motion = sb.motion or {}
    profiles = {c.name: c for c in characters}
    cast = motion.get("frame_cast")
    if cast is None:
        cast = [{"name": c.name, "position": "", "appearance": c.appearance or ""}
                for c in (getattr(sb, "characters", None) or [])]
    if is_prop_insert(sb) or not cast:
        return prompt, []
    refs = []
    for person in cast:
        name = person["name"]
        profile = profiles.get(name)
        note = person.get("appearance") or getattr(profile, "appearance", "") or ""
        pos = person.get("position") or ""
        if not note:
            note = state.appearances.get(name, "")
        prompt += " 画内角色：" + "，".join(value for value in (name, pos, note) if value) + "。"
        ref = None
        if use_references and profile and profile.image_url:
            url = localize_image_url(profile.image_url, "comic_refs")
            faces = _local_faces(url)
            ref = storage_image_reference(url, crop="upper", box=faces[0][1] if faces else None)
        elif use_references and name in state.anchors:
            url, box, _ = state.anchors[name]
            ref = storage_image_reference(url, crop="upper", box=box)
        if ref:
            refs.append(ref)
            prompt += f" 第{len(refs)}张参考是{name}的独立定妆，只沿用五官发型和服装。"
    if len(cast) == 1:
        prompt += " 画内只有这位角色的脸清楚可见，视线对面的听者留在镜外；过肩机位仅按首帧描述露出肩背。"
    return prompt, refs


def landscape_frame_prompt(sb, *, recipe_name=None, director_name=None, style=None) -> str:
    from .quality import _strip_compiled_composition_suffix
    from .props import prop_direction
    from .prompt import COMIC_STYLES
    from .recipes import recipe_prompt_suffix
    from .visual_director import visual_director_prompt_suffix

    action = re.sub(r"“[^”]*”", "", _strip_compiled_composition_suffix(sb.description or ""))
    pose = (sb.motion or {}).get("first_frame_pose") or action
    crop = "微距手部或道具镜头：画面边缘裁在手腕，不出现人脸和躯干。" if is_prop_insert(sb) else ""
    style = style or (sb.motion or {}).get("frame_style")
    look = COMIC_STYLES.get(style) or ("原创三维国漫电影分镜，人物是造型统一的动画角色。手绘质感材质、清楚的眉眼轮廓，"
                                       "角色和道具带细腻明暗，环境有生活痕迹")
    if recipe_name:
        look = recipe_prompt_suffix(recipe_name, style=style)
    director = visual_director_prompt_suffix(director_name) if director_name else ""
    return (f"横屏16:9，{look}。{sb.shot_type}。{crop}定格此刻：{pose}。"
            f"{prop_direction(sb.motion or {})}无文字、无对白气泡、无字幕。"
            "近景仅取表演者头肩，特写仅取指定细节。按本镜景别重新取景；"
            f"场地以本镜调度为准。定妆头像只提供角色身份和衣着。{director}")
