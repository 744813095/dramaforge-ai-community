"""Series presets for staging a sequence and retaining editorial continuity."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ComicRecipe:
    """单个剧集类型模板"""

    name: str
    label: str
    description: str
    style: str
    lighting: str
    camera_default: str
    min_shots: int = 12
    max_shots: int = 18
    negatives: tuple[str, ...] = ()
    positives: tuple[str, ...] = ()
    palette: tuple[str, ...] = ()


_PRESETS = (
    ComicRecipe(
        name="xuanhuan", label="玄幻仙侠", style="manhua",
        description="通过施术前后的环境变化交代角色的能力。",
        lighting="high_contrast_cinematic", camera_default="wide_to_close_up",
        min_shots=14, max_shots=20, palette=("岩青", "琥珀"),
        positives=("先建立术法作用的对象", "结果镜能追溯到前一镜的施术者"),
        negatives=("作用目标中途替换", "同场相邻画面左右颠倒"),
    ),
    ComicRecipe(
        name="dushi", label="都市职场", style="realistic",
        description="以发言顺序和物件交接组织谈判、问答与决定。",
        lighting="natural_daylight", camera_default="static_dialogue",
        min_shots=12, max_shots=18, palette=("报纸灰", "木皮橙"),
        positives=("在反应镜交代听者听到哪一句", "保持席位和桌上物件的相对位置"),
        negatives=("发言人的座位在反打中调换", "文件交接方向前后相反"),
    ),
    ComicRecipe(
        name="tianping", label="甜宠恋爱", style="manhua",
        description="用短暂停顿和双方距离的改变呈现关系进展。",
        lighting="soft_warm", camera_default="slow_push_in",
        min_shots=12, max_shots=16, palette=("柿橙", "乳青"),
        positives=("让动作的接收者有独立的反应镜", "同一场内留住先后两次站位的差别"),
        negatives=("邀约前已经出现回应", "双人镜与反应镜中的人物朝向相反"),
    ),
    ComicRecipe(
        name="xuanyi", label="悬疑推理", style="noir_manhua",
        description="按角色实际发现线索的顺序揭示信息。",
        lighting="noir_manhua", camera_default="handheld_dynamic",
        min_shots=14, max_shots=20, palette=("铅灰", "褐金"),
        positives=("先交代观察者的位置", "以可回认的表面特征连接线索的两次出现"),
        negatives=("线索在揭晓前抢入画面", "同一证物在相邻镜改变磨损位置"),
    ),
    ComicRecipe(
        name="gufeng_tianyuan", label="古风田园", style="live",
        description="跟随一项家务的开始、交接和收尾安排生活戏。",
        lighting="courtyard_bounce", camera_default="task_inserts",
        min_shots=6, max_shots=12, palette=("粗陶色", "豆荚绿"),
        positives=("工序推进时记录手边材料的余量", "切回工作处时接上前面的完成程度"),
        negatives=("已完成的活计回到起始状态", "工具自行转移到另一人手中", "同一劳作者被画成两个人"),
    ),
    ComicRecipe(
        name="songdai_duanju", label="宋代剧集", style="live",
        description="围绕一次拜访、问讯或递信组织历史人物的场面调度。",
        lighting="hall_threshold", camera_default="arrival_reverse",
        min_shots=6, max_shots=18, palette=("砚石色", "柘黄"),
        positives=("按进门和候见的次序定位人物", "近景沿用正场交代的主客位置"),
        negatives=("主人和来客在反打时换座", "同场出入使用了不同入口"),
    ),
    ComicRecipe(
        name="wuxia_combat", label="武侠打斗", style="live",
        description="按交手双方的相对位置剪接银幕动作。",
        lighting="location_match", camera_default="action_match_cut",
        min_shots=3, max_shots=8, palette=("炭褐", "赭石"),
        positives=("交锋前交代双方距离", "下一镜衔接动作结束时的朝向和站位"),
        negatives=("无位置交代便跨到对手背后", "反应镜比引发它的动作更早"),
    ),
)

RECIPES = {recipe.name: recipe for recipe in _PRESETS}

_STYLE_CN = {
    "manga": "黑白漫画线面", "manhua": "国漫彩漫风格",
    "realistic": "写实绘制", "live": "摄影实景", "noir_manhua": "高反差悬疑漫画",
}

_LIGHTING_CN = {
    "high_contrast_cinematic": "保留亮暗两面的清楚分界",
    "soft_warm": "以暖调散射光接两人的反应镜",
    "noir_manhua": "用亮部指向本镜已揭示的证物",
    "natural_daylight": "同场的日光方向固定",
    "courtyard_bounce": "院中反射光随作业位置变化",
    "hall_threshold": "保留堂内外的曝光差",
    "location_match": "按交手地点的光源衔接正反两面",
}

_CAMERA_CN = {
    "wide_to_close_up": "从空间关系切入局部变化",
    "static_dialogue": "随发言交替切换对话机位",
    "handheld_dynamic": "跟随调查者的观察顺序取景",
    "slow_push_in": "在人物做出选择时拉近观察距离",
    "task_inserts": "在需要读懂工序时插入细节",
    "arrival_reverse": "从入场位置转到迎接者的视角",
    "action_match_cut": "在动作方向能够接上的位置切镜",
}


def get_recipe(name: str) -> ComicRecipe:
    """按名字获取 recipe，未找到抛 ValueError 并列出所有可用名。"""
    recipe = RECIPES.get(name)
    if recipe is None:
        available = ", ".join(sorted(RECIPES))
        raise ValueError(f"未知的剧集类型模板: {name!r}，可用: {available}")
    return recipe


def list_recipes() -> list[dict]:
    """返回前端下拉框用的列表，每项含 name / label / description / style。"""
    return [
        {
            "name": r.name,
            "label": r.label,
            "description": r.description,
            "style": r.style,
        }
        for r in RECIPES.values()
    ]


def merge_recipe_into_options(
    recipe_name: str,
    base_options: Optional[dict] = None,
) -> dict:
    """把 recipe 的默认参数合并到现有 options dict，base 优先。

    用户手动改过的值（base_options）覆盖 recipe 默认值。
    返回的 dict 由 pipeline 决定如何消费。
    """
    recipe = get_recipe(recipe_name)
    merged: dict = {
        "style": recipe.style,
        "lighting": recipe.lighting,
        "camera_default": recipe.camera_default,
        "min_shots": recipe.min_shots,
        "max_shots": recipe.max_shots,
        "recipe_name": recipe.name,
        "extra_negatives": list(recipe.negatives),
        "extra_positives": list(recipe.positives),
        "palette": list(recipe.palette),
    }
    if base_options:
        merged.update(base_options)
    return merged


def recipe_prompt_suffix(recipe_name: str, *, style: Optional[str] = None) -> str:
    """生成可拼接到 image_prompt 末尾的中文风格锚点字符串。

    包含：画风、光影、镜头语言、调色关键词和正面词。

    负面词由 :func:`recipe_negative_prompt` 单独提供，避免把负面约束
    混入正向 image prompt。
    """
    recipe = get_recipe(recipe_name)
    parts: list[str] = [
        _STYLE_CN.get(style or recipe.style, style or recipe.style),
        _LIGHTING_CN.get(recipe.lighting, recipe.lighting),
        _CAMERA_CN.get(recipe.camera_default, recipe.camera_default),
    ]
    if recipe.palette:
        parts.append("、".join(recipe.palette) + " 色调")
    if recipe.positives:
        parts.append(", ".join(recipe.positives))
    return "，".join(parts)


def recipe_negative_prompt(name: str) -> str:
    """返回 recipe 的干净负面短语，供共享 prompt policy 合并。"""
    return ", ".join(get_recipe(name).negatives)
