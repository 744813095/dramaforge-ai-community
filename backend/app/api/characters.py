from __future__ import annotations

"""角色管理 API"""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from typing import Optional
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
import hashlib
import uuid
from datetime import datetime
from pathlib import Path
import mimetypes
import urllib.parse
import urllib.request

from ..database import get_db, get_session_factory
from ..models.character import Character, Scene
from ..models.project import Project
from ..models.task import Task
from ..models.character_consistency import AssetProvenance
from ..ai.manager import AIManager
from ..config import STORAGE_DIR
from ..services import character_guard as guard
from ..services import character_sheet as sheet_service
from ..services.face_consistency import query_embeddings, regenerate_embeddings
from ..services.task_runner import enqueue_task, get_public_task
from .schemas import (
    AppearanceRegenerateRequest,
    CharacterBatchMutationRequest,
    CharacterDeleteRequest,
    CharacterDetailOut,
    CharacterImageOut,
    CharacterImageRequest,
    CharacterLockRequest,
    CharacterOut,
    CharacterUnlockOut,
    CharacterUnlockRequest,
    CharacterUpdate,
    CharacterViewAcceptRequest,
    CharacterViewDecisionOut,
    CharacterViewRejectRequest,
    CharacterViewsGenerateRequest,
    CharacterViewsOut,
    EmbeddingRegenerateRequest,
    FaceEmbeddingStatusOut,
    TaskAcceptedOut,
)
from ..services.comic.reference_group import build_reference_group

router = APIRouter(prefix="/api/characters", tags=["characters"])


def _storage_url(path: Path) -> str:
    return "/storage/" + path.relative_to(STORAGE_DIR).as_posix()


def _is_local_storage_url(url: str | None) -> bool:
    return bool(url and url.startswith("/storage/"))


def _character_image_preview_url(char: Character) -> str:
    if not char.image_url:
        return ""
    if _is_local_storage_url(char.image_url):
        return char.image_url
    return f"/api/characters/{char.id}/image"


def _image_ext(url: str, content_type: str | None = None) -> str:
    if content_type:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if ext in {".jpg", ".jpeg", ".png", ".webp"}:
            return ".jpg" if ext == ".jpeg" else ext
    parsed = urllib.parse.urlparse(url)
    ext = Path(parsed.path).suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp"}:
        return ".jpg" if ext == ".jpeg" else ext
    return ".png"


def _localize_character_image(char: Character, image_url: str) -> str:
    """Download a generated portrait immediately so preview URLs do not expire."""
    if not image_url or _is_local_storage_url(image_url):
        return image_url

    target_dir = STORAGE_DIR / "characters" / str(char.project_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(image_url, headers={"User-Agent": "DramaForge/0.1"})
    with urllib.request.urlopen(request, timeout=90) as response:
        content_type = response.headers.get("content-type")
        ext = _image_ext(image_url, content_type)
        target = target_dir / f"character_{char.id}_{uuid.uuid4().hex[:10]}{ext}"
        with target.open("wb") as f:
            f.write(response.read())
    return _storage_url(target)


def _char_text(char) -> str:
    return " ".join(filter(None, [
        char.name or "",
        char.age or "",
        char.role_type or "",
        char.role_description or "",
        char.appearance or "",
        char.personality or "",
    ]))


def _infer_age_group(char) -> tuple[str, str]:
    """返回年龄文案和年龄组，避免把儿童/老人画成青年美女。"""
    text = _char_text(char)
    if char.age:
        age_group = "unknown"
        import re
        match = re.search(r"(\d{1,2})", char.age)
        if match:
            age_num = int(match.group(1))
            if age_num <= 12:
                age_group = "child"
            elif age_num >= 60:
                age_group = "elder"
            elif age_num >= 40:
                age_group = "middle"
            else:
                age_group = "adult"
        return char.age, age_group

    import re
    match = re.search(r"(\d{1,2})\s*岁", text)
    if match:
        age = int(match.group(1))
        if age <= 12:
            return f"{age}岁儿童", "child"
        if age >= 60:
            return f"{age}岁老人", "elder"
        if age >= 40:
            return f"{age}岁中年人", "middle"
        return f"{age}岁成年人", "adult"

    if any(kw in text for kw in ["老太爷", "老太太", "老爷子", "老夫人", "白发苍苍", "苍老", "枯瘦", "晚年"]):
        return "70岁左右老人", "elder"
    if any(kw in text for kw in ["婆婆", "奶奶", "姥姥", "外婆"]):
        return "55-65岁中老年女性", "elder"
    if any(kw in text for kw in ["爷爷", "外公", "姥爷"]):
        return "60-75岁老人", "elder"
    if any(kw in text for kw in ["幼儿园中班学生", "幼儿园小朋友", "小朋友", "小女孩", "小男孩", "五岁", "小揪揪", "萌宝"]):
        return "5岁左右儿童", "child"
    if "园长" in text:
        return "40-50岁中年人", "middle"
    if any(kw in text for kw in ["副司令", "管家"]):
        return "50-65岁中老年人", "middle"
    if any(kw in text for kw in ["中年", "父亲", "母亲", "家主", "董事长", "太太", "老板娘"]):
        return "40-55岁中年人", "middle"
    if any(kw in text for kw in ["年轻", "少女", "青年", "班主任"]):
        return "20-30岁年轻人", "adult"
    if any(kw in text for kw in ["三十出头", "三十多", "30"]):
        return "30多岁成年人", "adult"
    return "符合角色身份的真实年龄", "unknown"


def _infer_gender(char) -> tuple[str, bool]:
    name = char.name or ""
    role_desc = char.role_description or ""
    own_text = " ".join(filter(None, [
        char.name or "",
        char.age or "",
        char.role_type or "",
        char.appearance or "",
        char.personality or "",
    ]))

    female_name_keywords = [
        "老太太", "老夫人", "婆婆", "奶奶", "姥姥", "外婆", "妈妈", "母亲",
        "芬", "娟", "芳", "丽", "琴", "莲", "梅", "兰", "婷", "莹", "婉", "雪", "琳",
        "嫂", "婶", "奶", "婆", "姨", "姑", "娘", "太太", "小妹",
    ]
    male_name_keywords = [
        "萧战", "赵天宇", "龙影", "萧天佑", "陈德厚", "周铁山", "老周",
        "浩然", "天宇", "天佑", "德厚", "铁山", "少爷", "老爷子", "老太爷",
    ]
    if any(kw in name for kw in female_name_keywords):
        return "女性", True
    if any(kw in name for kw in male_name_keywords):
        return "男性", False

    role_male_keywords = [
        "男主", "前男友", "男友", "父亲", "爸爸", "爷爷", "外公", "姥爷",
        "退役军人", "军人", "龙帅", "副官", "富商", "董事长", "大少", "少爷",
        "堂主", "管家", "司令", "老爷子", "家主", "男孩",
    ]
    role_female_keywords = [
        "女主", "前女友", "女友", "妈妈", "母亲", "婆婆", "奶奶", "姥姥", "外婆",
        "太太", "老夫人", "老妇人", "大小姐", "二小姐", "名媛", "女孩", "女性",
    ]
    if any(kw in role_desc for kw in role_male_keywords):
        return "男性", False
    if any(kw in role_desc for kw in role_female_keywords):
        return "女性", True

    male_keywords = ["他", "男人", "男性", "父亲", "爸爸", "爷爷", "老太爷", "少爷", "董事长", "堂主",
                     "老周", "管家", "司令", "老爷子", "家主", "短寸", "寸头"]
    if any(kw in own_text for kw in male_keywords):
        return "男性", False
    female_keywords = [
        "她", "女孩", "女人", "女性", "小姐", "太太", "妇人", "婆婆", "奶奶", "姥姥",
        "妈妈", "母亲", "连衣裙", "裙子", "高跟", "马尾", "长发", "卷发",
        "小揪揪", "清秀", "老师",
    ]
    if any(kw in own_text for kw in female_keywords):
        return "女性", True
    return "男性", False


def _clothing_hint(char, is_female: bool, age_group: str) -> str:
    text = _char_text(char)
    if "珠光宝气" in text or "俗气" in text:
        return "穿珠光宝气但品味夸张的中老年套装，烫卷发，戴夸张首饰"
    if "中式长衫" in text:
        return "穿中式长衫，老人姿态，真实生活感"
    if "唐装" in text:
        return "穿黑色唐装，成熟稳重"
    if "风衣" in text:
        return "穿黑色风衣，成熟硬朗"
    if "退役军人" in text or "军人" in text:
        return "穿深色短夹克、黑色长裤和干净皮鞋，退役军人日常硬朗穿搭"
    if "西装" in text:
        return "穿符合身份的深色西装"
    if "网红" in text or "浓妆" in text:
        return "穿网红风服装，浓妆，造型夸张"
    child_identity = any(kw in text for kw in ["幼儿园中班学生", "幼儿园小朋友", "小朋友", "小女孩", "小男孩"])
    if age_group == "child" or child_identity:
        if "名牌" in text or "暴发户" in text:
            return "穿名牌卡通儿童衣服和儿童运动鞋，富家小孩打扮"
        return "穿干净朴素的儿童衣服和儿童鞋，幼儿园孩子气质"
    if age_group == "elder":
        return "穿符合中老年身份的日常服装，真实自然，不时尚年轻化"
    if is_female and any(kw in text for kw in ["妈妈", "母亲", "家长代表", "单亲妈妈", "大小姐"]):
        return "穿米白色针织上衣、浅灰色及膝半身裙和低跟皮鞋，都市妈妈的干净日常穿搭"
    if age_group == "middle":
        return "穿符合中年身份和职业的日常服装，真实自然"
    if is_female:
        return "穿浅色衬衫、深色长裤和低跟皮鞋，现代都市女性日常穿搭"
    return "穿符合角色身份的现代日常服装"


def _needs_visual_fallback(text: str) -> bool:
    useful_detail_count = sum(1 for kw in [
        "脸", "眼", "眉", "鼻", "嘴", "发", "头", "皱纹", "身材", "体型",
        "身形", "肩", "背", "穿", "衣", "鞋", "表情", "站姿", "短寸", "寸头",
    ] if kw in text)
    return useful_detail_count < 4 or any(kw in text for kw in [
        "发型和体型符合真实都市人物",
        "五官清晰自然",
        "有辨识度",
        "符合角色身份的现代日常服装",
    ])


def _clean_generated_appearance(text: str, char) -> str:
    """把模型生成结果压成可用于画像的定妆照外貌描述。"""
    import re

    text = re.sub(r'<think.*?>.*?</think.*?>', '', text, flags=re.DOTALL)
    text = re.sub(r'<think.*?>|</think.*?>', '', text)
    text = re.sub(r"^[#>*\\-\\d.、\\s]+", "", text.strip())
    text = re.sub(r"(外貌描述|定妆照|角色视觉设定|输出)[:：]", "", text)
    text = re.sub(r"\s+", " ", text).strip()

    replacements = {
        "很有气场，": "",
        "很有气场": "",
        "散发着命运感，": "",
        "散发着命运感": "",
        "身世复杂，": "",
        "身世复杂": "",
        "命运感": "",
        "压迫感": "严肃感",
        "杀气": "冷峻感",
        "血腥气息": "危险感",
        "毒蛇般": "锐利",
        "刀刻": "棱角分明",
        "如刀": "清晰",
        "洞穿灵魂": "目光专注",
        "美女模特": "真实生活中的女性",
        "小公主气场": "干净可爱的孩子气",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)

    banned_fragments = [
        "身世", "动机", "剧情", "命运", "灵魂", "权力", "家族灭门", "幕后操控",
        "最信任", "关键时刻", "最后关头", "提供关键信息",
    ]
    sentences = re.split(r"(?<=[。！？])", text)
    visual_sentences = []
    visual_keywords = [
        "岁", "脸", "眼", "眉", "鼻", "嘴", "发", "头", "身", "肩", "背", "手",
        "皱纹", "白发", "衣", "裤", "裙", "鞋", "西装", "制服", "旗袍", "长衫",
        "妆", "肤", "体型", "身材", "姿态", "表情", "神情", "站姿", "首饰",
    ]
    for sentence in sentences:
        clean = sentence.strip(" ，,;；")
        if not clean:
            continue
        if any(fragment in clean for fragment in banned_fragments) and not any(kw in clean for kw in visual_keywords):
            continue
        visual_sentences.append(clean)

    if visual_sentences:
        text = "。".join(s.rstrip("。") for s in visual_sentences[:5]) + "。"

    age_hint, _ = _infer_age_group(char)
    gender, is_female = _infer_gender(char)
    _, age_group = _infer_age_group(char)
    clothing = _clothing_hint(char, is_female, age_group)
    if gender == "男性":
        text = text.replace("中国女性", "中国男性").replace("女性", "男性")
        text = text.replace("美女", "男性角色").replace("美人", "男性角色")
    else:
        text = text.replace("中国男性", "中国女性").replace("男性", "女性")

    if _needs_visual_fallback(text):
        if age_group == "child":
            text = (
                "圆脸，脸颊带着儿童的柔软肉感，眼睛清亮，表情天真但有明显情绪；"
                "个子矮小，四肢比例是幼儿园孩子的真实比例，站姿略带孩子气，"
                f"{clothing}。"
            )
        elif age_group == "elder":
            text = (
                "脸上有清晰的法令纹和眼角纹，皮肤松弛但五官仍有辨识度；"
                "头发带灰白色，身形略显佝偻，站姿稳重，表情严肃克制，"
                f"{clothing}。"
            )
        elif any(kw in _char_text(char) for kw in ["退役军人", "军人"]) and gender == "男性":
            text = (
                "身形挺拔结实，肩背宽直但不夸张，站姿有退役军人的笔直感；"
                "脸型方正，下颌线清晰，眉骨略高，眼神沉稳克制，"
                "留利落黑色短寸，鬓角干净，胡茬很淡，"
                f"{clothing}。"
            )
        elif age_group == "middle":
            text = (
                "脸部有中年人的成熟轮廓和轻微疲态，眼神清醒，发型整齐不夸张；"
                "身材符合职业身份，站姿自然，表情带生活阅历，"
                f"{clothing}。"
            )
        elif is_female:
            text = (
                "椭圆脸型，五官清秀但不过度精修，眼神温和清醒，眼下有轻微疲态；"
                "黑色自然长发在脑后扎成低马尾，额前有少量碎发；"
                "身形纤细但站姿端正，肩背自然挺直，手臂自然垂在身体两侧，"
                f"{clothing}。"
            )
        else:
            text = (
                "五官清晰自然，发型和体型符合真实都市人物，表情有辨识度；"
                "站姿自然，整体造型不过度美颜，"
                f"{clothing}。"
            )

    prefix = f"{age_hint}的中国{gender}"
    if prefix not in text[:80]:
        text = f"{prefix}，{text}"
    if not any(kw in text for kw in ["穿", "衣", "西装", "制服", "旗袍", "长衫", "鞋"]):
        text = text.rstrip("。") + f"，{clothing}。"

    # 控制长度，避免画像 prompt 被一大段小说感文本稀释。
    if len(text) > 360:
        text = text[:360].rstrip("，。；; ") + "。"
    return text


def _build_image_prompt(char) -> str:
    """从角色外貌构造精简的图片 prompt — 只保留纯视觉要素，避免内容审核"""
    appearance = char.appearance or ""

    # 非外貌描述兜底
    skip_keywords = ["从未露面", "只有声音", "背影", "身份成谜"]
    if not appearance or any(kw in appearance for kw in skip_keywords):
        role_map = {"protagonist": "帅气男主角", "antagonist": "有气场的反派",
                    "supporting": "有辨识度的配角", "minor": "普通路人"}
        appearance = role_map.get(char.role_type, "都市短剧角色")

    # 过滤非视觉句子，只保留外貌描写
    if "。" in appearance:
        sentences = [s.strip() for s in appearance.split("。") if s.strip()]
        visual = []
        for s in sentences:
            # 跳过含性格/剧情/评价的句子
            if any(kw in s for kw in ["曾经", "喜欢", "从不", "被", "长期", "嘲笑",
                                       "难掩", "散发着", "装病", "看似", "战友",
                                       "关键时刻", "幕后", "身世", "动机"]):
                continue
            visual.append(s)
        if visual:
            appearance = "，".join(visual[:2])
        else:
            appearance = sentences[0]

    # 替换可能触发内容审核的敏感词
    _safe_replacements = {
        "剑眉": "浓眉", "刀刻": "棱角分明", "如刀": "清晰", "深邃如墨": "深邃有神",
        "狭长": "细长", "凛然": "沉稳", "杀气": "气势", "锋利": "锐利",
        "冰冷": "冷静", "凌厉": "干练", "阴鸷": "深沉", "阴险": "内敛",
        "狠厉": "严肃", "霸道": "强势", "压迫感": "气场强大",
        "战斗": "运动", "战争": "经历", "武器": "道具", "伤疤": "特征",
        "嫌弃": "挑剔", "肥胖": "富态",
        "恶毒": "严厉", "凶狠": "严肃", "猥琐": "内敛", "丑陋": "普通",
        "失望": "深沉", "绝望": "忧虑", "恐惧": "紧张", "痛苦": "忧虑",
        "悲伤": "忧愁", "愤怒": "严肃", "绝望": "坚定",
    }
    for old, new in _safe_replacements.items():
        appearance = appearance.replace(old, new)

    gender, is_female = _infer_gender(char)
    age, age_group = _infer_age_group(char)
    clothing = _sanitize_image_text(_clothing_hint(char, is_female, age_group))
    if gender == "男性":
        appearance = appearance.replace("中国女性", "").replace("女性", "男性")
        appearance = appearance.replace("美女", "男性角色").replace("美人", "男性角色")
    else:
        appearance = appearance.replace("中国男性", "").replace("男性", "女性")

    appearance = _sanitize_image_text(appearance)
    clothing_segment = "" if clothing and clothing in appearance else f"，{clothing}"

    return (
        f"竖版9:16真人全身角色参考图，服装电商式全身模特图，full body shot, head-to-toe。"
        f"单人，正面自然站立，平视远景，标准人像焦段，人物全身居中。"
        f"取景范围从头顶到鞋底，头发、手臂、上衣、下装、腿部、双脚和鞋子都清楚完整入镜，"
        f"头顶、身体两侧和脚下都有留白，正常真人头身比例。"
        f"中国{gender}，{age}，东方面孔，{appearance}{clothing_segment}。"
        f"浅灰纯色背景，自然光，真实摄影质感，服装和鞋子清晰，适合作为视频生成角色参考图。"
    )


def _is_content_filter_error(exc: Exception) -> bool:
    text = str(exc)
    return "contentFilter" in text or "1301" in text or "内容审核" in text or "content filter" in text.lower()


def _sanitize_image_text(text: str) -> str:
    """图片模型审核更敏感，这里只保留安全的可视外貌词。"""
    replacements = {
        "退役军人": "都市男性",
        "军人": "都市男性",
        "北境": "都市",
        "龙帅": "管理者",
        "副官": "助理",
        "战神": "男主",
        "战": "",
        "兵": "",
        "复仇": "",
        "灭门": "",
        "打脸": "",
        "压迫感": "成熟感",
        "气场": "稳重感",
        "严格遵守": "保持",
        "短剧男主气质": "都市男主气质",
        "短剧女主气质": "都市女主气质",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return "，".join(part.strip(" ，。；;") for part in text.split("，") if part.strip(" ，。；;"))


def _build_ultra_safe_image_prompt(char) -> str:
    gender, is_female = _infer_gender(char)
    age, age_group = _infer_age_group(char)
    appearance = _sanitize_image_text(char.appearance or "")
    clothing = _sanitize_image_text(_clothing_hint(char, is_female, age_group))

    if not appearance or _needs_visual_fallback(appearance):
        face = "脸型方正，五官端正，眉眼清晰，黑色短发，表情沉稳自然" if not is_female else "脸型柔和，五官清晰，黑色自然发，表情温和自然"
        body = "身形挺拔，体型正常" if age_group != "child" else "儿童身形，脸颊圆润，表情天真自然"
        appearance = f"{face}，{body}"

    if gender == "男性":
        appearance = appearance.replace("女性", "男性").replace("美女", "男性")
    else:
        appearance = appearance.replace("男性", "女性")

    clothing_segment = "" if clothing and clothing in appearance else f"，{clothing}"

    return (
        f"竖版9:16真人全身角色参考图，服装电商式全身模特图，full body shot, head-to-toe。"
        f"单人，正面自然站立，平视远景，人物全身居中。"
        f"取景范围从头顶到鞋底，头发、手臂、上衣、下装、腿部、双脚和鞋子都清楚完整入镜，"
        f"头顶、身体两侧和脚下都有留白，正常真人头身比例。"
        f"亚洲{gender}，{age}，{appearance}{clothing_segment}。"
        f"浅灰纯色背景，自然光，真实摄影质感，服装和鞋子清晰，画面清晰。"
    )


async def _build_character_out(db: AsyncSession, char: Character, *, detail: bool = False) -> dict:
    summary = await sheet_service.build_summary(db, char)
    data = {
        "id": char.id,
        "name": char.name,
        "role_type": char.role_type,
        "age": char.age,
        "role_description": char.role_description,
        "appearance": char.appearance,
        "personality": char.personality,
        "motivation": char.motivation,
        "conflict": char.conflict,
        "satisfaction_role": char.satisfaction_role,
        "catchphrase": char.catchphrase,
        "image_url": char.image_url,
        "image_preview_url": _character_image_preview_url(char),
        "image_prompt": char.image_prompt,
        "voice_style": char.voice_style,
        "costume": char.costume,
        "hairstyle": char.hairstyle,
        "accessories": char.accessories,
        "sheet_phase": char.sheet_phase or "none",
        "sheet_revision": char.sheet_revision or 0,
        "sheet_row_version": char.sheet_row_version or 0,
        "face_anchor_status": char.face_anchor_status or "none",
        "sheet_locked_at": char.sheet_locked_at,
        "views_summary": summary,
        "reference_group": build_reference_group(char).model_dump(mode="json"),
    }
    if detail:
        payload = await sheet_service.build_views_payload(db, char, include_history=True)
        data["views"] = payload["views"]
    return data


def _sha256_of_local(url: str | None) -> str | None:
    """Compute a stable sha256 for a localized portrait; None if unreadable."""
    if not url or not _is_local_storage_url(url):
        return None
    rel = url[len("/storage/") :]
    path = STORAGE_DIR / rel
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception:
        return None


def _etag(char: Character) -> str:
    return f'"character-{char.id}-sr{char.sheet_revision}-rv{char.sheet_row_version}"'


@router.get("/project/{project_id}", response_model=list[CharacterOut])
async def list_characters(project_id: int, db: AsyncSession = Depends(get_db)):
    stmt = select(Character).where(Character.project_id == project_id).order_by(Character.sort_order)
    result = await db.execute(stmt)
    chars = result.scalars().all()
    return [CharacterOut(**await _build_character_out(db, c)) for c in chars]


@router.get("/{character_id}", response_model=CharacterDetailOut)
async def get_character_detail(character_id: int, db: AsyncSession = Depends(get_db)):
    char = await guard.load_character(db, character_id)
    return CharacterDetailOut(**await _build_character_out(db, char, detail=True))


@router.get("/{character_id}/image")
async def preview_character_image(character_id: int, db: AsyncSession = Depends(get_db)):
    char = await db.get(Character, character_id)
    if not char or not char.image_url:
        raise HTTPException(404, "角色画像不存在")
    if _is_local_storage_url(char.image_url):
        return RedirectResponse(char.image_url)
    # Remote localization writes back the URL: gate it behind the write guard so
    # a confirmed sheet cannot be silently mutated.
    guard_char = await guard.guard_sheet_writable(db, character_id)
    try:
        local_url = _localize_character_image(char, char.image_url)
    except Exception as e:
        raise HTTPException(404, f"画像链接已过期，请重新生成画像: {str(e)[:80]}")
    await guard.cas_update_character_sheet(
        db, character_id, guard_char.sheet_row_version, image_url=local_url
    )
    return RedirectResponse(local_url)


@router.put("/{character_id}", response_model=CharacterOut)
async def update_character(
    character_id: int,
    data: CharacterUpdate,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    char = await guard.guard_sheet_writable(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
    )
    allow = {
        "name", "role_type", "role_description", "appearance", "personality",
        "motivation", "conflict", "catchphrase", "image_prompt", "voice_style",
        "costume", "hairstyle", "accessories",
    }
    fields = {
        k: v
        for k, v in data.model_dump(exclude_unset=True).items()
        if k in allow
    }
    if "name" in fields and fields["name"]:
        dup = (
            await db.execute(
                select(Character).where(
                    Character.project_id == char.project_id,
                    Character.name == fields["name"],
                    Character.id != character_id,
                )
            )
        ).scalars().first()
        if dup is not None:
            raise guard.CharacterNameConflict(f"name {fields['name']} already used")
    await guard.cas_update_character_sheet(
        db, character_id, data.expected_row_version, **fields
    )
    await db.refresh(char)
    response.headers["ETag"] = _etag(char)
    return CharacterOut(**await _build_character_out(db, char))


@router.delete("/{character_id}")
async def delete_character(
    character_id: int, data: CharacterDeleteRequest, db: AsyncSession = Depends(get_db)
):
    char = await guard.guard_sheet_writable(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
    )
    await db.execute(
        update(AssetProvenance)
        .where(
            AssetProvenance.character_id == character_id,
            AssetProvenance.is_current == True,  # noqa: E712
        )
        .values(is_stale=True, stale_reason="character_deleted")
    )
    await db.delete(char)
    return {"message": "删除成功", "character_id": character_id}


@router.post("/{character_id}/regenerate-appearance")
async def regenerate_appearance(
    character_id: int,
    data: AppearanceRegenerateRequest,
    db: AsyncSession = Depends(get_db),
):
    """用 AI 重新生成角色外貌描述（provider 前后各校验一次 guard）。"""
    # Guard before touching the provider so a locked sheet never spends credits.
    await guard.guard_sheet_writable(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
    )
    char = await db.get(Character, character_id)
    try:
        new_appearance = await _regenerate_character_appearance(char, db)
    except guard.GuardError:
        raise
    except Exception as e:
        raise guard.AppearanceParseFailed(f"appearance generation failed: {str(e)[:120]}")
    # Guard again after the provider call, then a single CAS write.
    await guard.guard_sheet_writable(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
    )
    new_row = await guard.cas_update_character_sheet(
        db,
        character_id,
        data.expected_row_version,
        appearance=new_appearance,
        image_prompt=None,
    )
    return {
        "appearance": new_appearance,
        "sheet_revision": data.expected_sheet_revision,
        "sheet_row_version": new_row,
    }


async def _regenerate_character_appearance(char: Character, db: AsyncSession) -> str:
    from ..ai.manager import AIManager
    manager = AIManager(db)
    provider = await manager.get_text_provider()

    age_hint, age_group = _infer_age_group(char)
    role_appearance_hint = {
        "protagonist": "主角，外貌要有记忆点，但必须符合角色年龄和身份",
        "antagonist": "反派，外貌要有压迫感和辨识度，不能年轻化、美颜化或偶像化",
        "supporting": "配角，外貌要有辨识度和特点，符合角色在剧中的功能定位",
        "minor": "次要角色，外貌普通但有特点，符合角色身份",
    }.get(char.role_type, "")

    prompt = f"""请为以下短剧角色重新写一段“可直接用于AI画像”的定妆照外貌描述。

角色名：{char.name}
类型：{char.role_type}（{role_appearance_hint}）
身份：{char.role_description or ''}
年龄/年龄段：{age_hint}
角色本人性别：{_infer_gender(char)[0]}
性格关键词：{char.personality or ''}
动机：{char.motivation or ''}
当前外貌：{char.appearance or '无'}

硬性要求：
1. 只写外貌和服装，不写剧情、身世、动机、内心、关系解释。
2. 性别和年龄不可改变：必须按“角色本人性别”和“年龄/年龄段”写，不要被身份字段里的其他人物名字带偏。
3. 年龄优先级最高：儿童必须像儿童，老人必须像老人，中年必须像中年；婆婆、老太爷、爷爷、奶奶、幼儿园小朋友必须严格体现年龄段。
4. 必须包含这些可画元素：性别和年龄感、脸型五官、发型发色、身高体型、全身站姿、上衣、下装、鞋子、1个身份相关细节。
5. 服装必须符合身份和年龄：幼儿园孩子穿儿童衣服；幼儿园家长不能穿儿童衣服；老人穿中老年日常服/中式服；管家穿管家制服；园长穿职业套装；豪门名媛可精致但不能人人网红脸。
6. 禁止空泛词堆砌：不要只写“有气场、很美、很帅、压迫感、贵气、冷峻、精致、难掩、散发着”。
7. 禁止网文玄幻化：不要写“刀刻、杀气、血腥、毒蛇、洞穿灵魂、命运感”等不利于画像的词。
8. 输出 120-220 字中文自然段，不要标题，不要列表，不要解释。"""

    result = await provider.generate_text(
        system_prompt=(
            "你是短剧影视定妆照造型师。你的输出会直接交给AI画像模型，"
            "所以必须具体、真实、可拍、可画，避免小说化和抽象评价。"
        ),
        user_prompt=prompt,
        temperature=0.65,
        max_tokens=512,
    )

    parts = [p.strip() for p in result.split('\n\n') if p.strip()]
    return _clean_generated_appearance(parts[-1] if parts else result, char)


@router.post(
    "/project/{project_id}/regenerate-all-appearances",
    response_model=TaskAcceptedOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def regenerate_all_appearances(
    project_id: int,
    data: CharacterBatchMutationRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """批量重生外貌（兼容入口）：全 target 预检 guard 后统一 enqueue。"""
    return await _enqueue_batch(
        db, project_id, data, response,
        task_type="appearance_batch",
        task_name=f"项目 {project_id} 批量外貌重生",
    )


@router.post(
    "/project/{project_id}/regenerate-all-appearances/start",
    response_model=TaskAcceptedOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_regenerate_all_appearances(
    project_id: int,
    data: CharacterBatchMutationRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """后台批量重生外貌：与上一端点共用同一 enqueue service（持久化任务）。"""
    return await _enqueue_batch(
        db, project_id, data, response,
        task_type="appearance_batch",
        task_name=f"项目 {project_id} 批量外貌重生",
    )


async def _preflight_targets(
    db: AsyncSession, project_id: int, data: CharacterBatchMutationRequest
) -> list[Character]:
    """Validate target set completeness + per-character guard atomically."""
    project_chars = (
        await db.execute(
            select(Character).where(Character.project_id == project_id)
        )
    ).scalars().all()
    project_ids = {c.id for c in project_chars}
    target_ids = [t.character_id for t in data.targets]
    if len(target_ids) != len(set(target_ids)):
        raise guard.TargetSetMismatch("duplicate character_id in targets")
    if set(target_ids) != project_ids:
        raise guard.TargetSetMismatch(
            "targets must exactly cover the project's current characters",
            details={
                "project_id": project_id,
                "expected": sorted(project_ids),
                "received": sorted(target_ids),
            },
        )
    guarded = []
    for t in data.targets:
        guarded.append(
            await guard.guard_sheet_writable(
                db,
                t.character_id,
                expected_sheet_revision=t.expected_sheet_revision,
                expected_row_version=t.expected_row_version,
            )
        )
    return guarded


async def _enqueue_batch(
    db: AsyncSession,
    project_id: int,
    data: CharacterBatchMutationRequest,
    response: Response,
    *,
    task_type: str,
    task_name: str,
) -> TaskAcceptedOut:
    await _preflight_targets(db, project_id, data)
    op_keys = [f"project:{project_id}:{task_type}"]
    snapshot = [
        {
            "character_id": t.character_id,
            "expected_sheet_revision": t.expected_sheet_revision,
            "expected_row_version": t.expected_row_version,
        }
        for t in data.targets
    ]
    task = await enqueue_task(
        db,
        task_type=task_type,
        task_name=task_name,
        operation_keys=op_keys,
        resource_type="project",
        resource_id=project_id,
        project_id=project_id,
        payload={"project_id": project_id, "targets": snapshot},
        total_steps=len(snapshot),
    )
    response.headers["Location"] = f"/api/tasks/{task.id}"
    return TaskAcceptedOut(task_id=task.id, status="pending", task_type=task_type)


@router.get("/appearance-task/{task_id}")
async def get_appearance_task(
    task_id: int, response: Response, db: AsyncSession = Depends(get_db)
):
    """兼容旧路径：委托统一 task query，隐藏 lease token。"""
    response.headers["Deprecation"] = "true"
    return await get_public_task(db, task_id)


async def _persist_portrait(
    db: AsyncSession,
    char: Character,
    prompt: str,
    provider,
) -> tuple[str, str, str, int]:
    """Generate + localize a portrait, record provenance, then CAS the pointer.

    Returns ``(local_url, artifact_id, asset_sha256, new_row_version)``. The
    provenance row is inserted (require_media) *before* the ``image_url`` pointer
    is written, so a missing hash/task fails closed and rolls back.
    """
    try:
        urls = await provider.generate_image(prompt=prompt, size="768x1344", n=1)
    except Exception as e:
        if not _is_content_filter_error(e):
            raise
        prompt = _build_ultra_safe_image_prompt(char)
        urls = await provider.generate_image(prompt=prompt, size="768x1344", n=1)
    if not urls:
        raise HTTPException(500, "AI 未返回图片")
    try:
        local_url = _localize_character_image(char, urls[0])
    except Exception:
        local_url = urls[0]

    artifact_id = uuid.uuid4().hex
    asset_sha256 = _sha256_of_local(local_url)
    # Persistent audit task row (§8.1): sync endpoint still records a task.
    task = Task(
        task_type="character_portrait",
        task_name=f"角色 {char.id} 画像",
        project_id=char.project_id,
        status="completed",
        progress=100,
        total_steps=1,
        started_at=datetime.utcnow(),
        completed_at=datetime.utcnow(),
        result={"artifact_id": artifact_id},
        created_at=datetime.utcnow(),
    )
    db.add(task)
    await db.flush()
    await guard.record_provenance(
        db,
        artifact_id=artifact_id,
        kind="character_portrait",
        generator=f"portrait:{getattr(provider, 'model', 'provider')}",
        character_id=char.id,
        url=local_url,
        task_id=task.id,
        asset_sha256=asset_sha256,
        is_current=True,
        require_media=True,
    )
    new_row = await guard.cas_update_character_sheet(
        db,
        char.id,
        char.sheet_row_version,
        image_url=local_url,
        image_prompt=prompt,
    )
    return local_url, artifact_id, asset_sha256, new_row


@router.post("/{character_id}/generate-image", response_model=CharacterImageOut)
async def generate_character_image(
    character_id: int,
    req: CharacterImageRequest,
    db: AsyncSession = Depends(get_db),
):
    """为单个角色生成 AI 画像（provider 前后双 guard + provenance）。"""
    char = await guard.guard_sheet_writable(
        db,
        character_id,
        expected_sheet_revision=req.expected_sheet_revision,
        expected_row_version=req.expected_row_version,
    )
    prompt = req.prompt if req and req.prompt else _build_image_prompt(char)
    try:
        manager = AIManager(db)
        provider = await manager.get_image_provider()
    except ValueError as e:
        raise HTTPException(400, str(e))

    local_url, artifact_id, asset_sha256, new_row = await _persist_portrait(
        db, char, prompt, provider
    )
    await db.refresh(char)
    return CharacterImageOut(
        character_id=character_id,
        image_url=local_url,
        image_preview_url=_character_image_preview_url(char),
        image_prompt=char.image_prompt,
        artifact_id=artifact_id,
        asset_sha256=asset_sha256,
        sheet_revision=char.sheet_revision,
        sheet_row_version=new_row,
    )


@router.post(
    "/project/{project_id}/generate-all-images",
    response_model=TaskAcceptedOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate_all_character_images(
    project_id: int,
    data: CharacterBatchMutationRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """批量画像：全 target 预检 guard 后 enqueue；worker 每张先 provenance 再 CAS。"""
    return await _enqueue_batch(
        db, project_id, data, response,
        task_type="portrait_batch",
        task_name=f"项目 {project_id} 批量画像",
    )


# ── Character sheet views (P0-B new endpoints) ──


@router.post(
    "/{character_id}/views/generate",
    response_model=TaskAcceptedOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate_views(
    character_id: int,
    data: CharacterViewsGenerateRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _char, task, revision, row = await sheet_service.generate_views(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
        retry_failed=data.retry_failed,
    )
    from ..services.sheet_views_worker import kick_sheet_views_worker

    kick_sheet_views_worker()
    response.headers["Location"] = f"/api/tasks/{task.id}"
    return TaskAcceptedOut(
        task_id=task.id,
        status="pending",
        task_type=task.task_type,
        character_id=character_id,
        sheet_revision=revision,
        sheet_row_version=row,
    )


@router.get("/{character_id}/views", response_model=CharacterViewsOut)
async def get_views(
    character_id: int,
    include_history: bool = Query(True),
    db: AsyncSession = Depends(get_db),
):
    char = await guard.load_character(db, character_id)
    payload = await sheet_service.build_views_payload(db, char, include_history=include_history)
    return CharacterViewsOut(**payload)


@router.post(
    "/{character_id}/views/{view_id}/accept",
    response_model=CharacterViewDecisionOut,
)
async def accept_view(
    character_id: int,
    view_id: str,
    data: CharacterViewAcceptRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    char, view, new_row, invalidated = await sheet_service.accept_view(
        db,
        character_id,
        view_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
        expected_view_row_version=data.expected_view_row_version,
    )
    await db.refresh(char)
    response.headers["ETag"] = _etag(char)
    return CharacterViewDecisionOut(
        character_id=character_id,
        sheet_revision=char.sheet_revision,
        sheet_row_version=new_row,
        view=view,
        invalidated_view_ids=invalidated,
    )


@router.post(
    "/{character_id}/views/{view_id}/reject",
    response_model=TaskAcceptedOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def reject_view(
    character_id: int,
    view_id: str,
    data: CharacterViewRejectRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    char, task, new_row = await sheet_service.reject_view(
        db,
        character_id,
        view_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
        expected_view_row_version=data.expected_view_row_version,
        reason=data.reason,
    )
    from ..services.sheet_views_worker import kick_sheet_views_worker

    kick_sheet_views_worker()
    response.headers["Location"] = f"/api/tasks/{task.id}"
    return TaskAcceptedOut(
        task_id=task.id,
        status="pending",
        task_type=task.task_type,
        character_id=character_id,
        sheet_revision=char.sheet_revision,
        sheet_row_version=new_row,
    )


@router.post(
    "/{character_id}/lock",
    response_model=TaskAcceptedOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def lock_sheet(
    character_id: int,
    data: CharacterLockRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    char, task, new_row = await sheet_service.lock_sheet(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
    )
    from ..services.face_consistency.embedding_worker import kick_face_embedding_worker

    kick_face_embedding_worker()
    response.headers["Location"] = f"/api/tasks/{task.id}"
    return TaskAcceptedOut(
        task_id=task.id,
        status="pending",
        task_type=task.task_type,
        character_id=character_id,
        sheet_revision=char.sheet_revision,
        sheet_row_version=new_row,
    )


@router.post("/{character_id}/unlock", response_model=CharacterUnlockOut)
async def unlock_sheet(
    character_id: int,
    data: CharacterUnlockRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    char, stale_count, affected_sb, cleared = await sheet_service.unlock_sheet(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
    )
    await db.refresh(char)
    response.headers["ETag"] = _etag(char)
    return CharacterUnlockOut(
        character_id=character_id,
        sheet_revision=char.sheet_revision,
        sheet_row_version=char.sheet_row_version,
        sheet_phase=char.sheet_phase,
        stale_artifact_count=stale_count,
        affected_storyboard_count=affected_sb,
        cleared_current_count=cleared,
    )


@router.get("/{character_id}/embeddings", response_model=FaceEmbeddingStatusOut)
async def get_embeddings(character_id: int, db: AsyncSession = Depends(get_db)):
    char = await guard.load_character(db, character_id)
    payload = await query_embeddings(db, char)
    return FaceEmbeddingStatusOut(**payload)


@router.post(
    "/{character_id}/embeddings/regenerate",
    response_model=TaskAcceptedOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def regenerate_embeddings_endpoint(
    character_id: int,
    data: EmbeddingRegenerateRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    char, task, new_row = await regenerate_embeddings(
        db,
        character_id,
        expected_sheet_revision=data.expected_sheet_revision,
        expected_row_version=data.expected_row_version,
    )
    from ..services.face_consistency.embedding_worker import kick_face_embedding_worker

    kick_face_embedding_worker()
    response.headers["Location"] = f"/api/tasks/{task.id}"
    return TaskAcceptedOut(
        task_id=task.id,
        status="pending",
        task_type=task.task_type,
        character_id=character_id,
        sheet_revision=char.sheet_revision,
        sheet_row_version=new_row,
    )


# ── Scene APIs ──

@router.get("/scenes/project/{project_id}")
async def list_scenes(project_id: int, db: AsyncSession = Depends(get_db)):
    stmt = select(Scene).where(Scene.project_id == project_id)
    result = await db.execute(stmt)
    scenes = result.scalars().all()
    return [
        {
            "id": s.id,
            "name": s.name,
            "location": s.location,
            "time_of_day": s.time_of_day,
            "description": s.description,
            "atmosphere": s.atmosphere,
            "image_url": s.image_url,
        }
        for s in scenes
    ]
