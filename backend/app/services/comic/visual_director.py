"""Resolve a storyboard's continuity notes and shot-size coverage."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VisualDirector:
    name: str
    label: str
    continuity: str
    lighting: str
    palette: tuple[str, ...]
    mismatch: str

    @property
    def scene_tag(self) -> str:
        return f"{self.label}-{self.name}"

    @property
    def negatives(self) -> tuple[str, ...]:
        return ("同场相邻画面左右颠倒", "未安排的演员重影", self.mismatch)

    @property
    def five_layer(self) -> str:
        """Older clients read this field for their composition note."""
        return self.continuity

    @property
    def hand_safety(self) -> tuple[str, ...]:
        return ("接物前后保持交出者与接收者的位置。",)


_PROFILES = (
    VisualDirector("xianxia", "仙侠", "腾空前后保留同一处地标，交代角色离开和落脚的位置。", "沿用本场天空亮度", ("岩紫", "云母银"), "落点和起点的方位对调"),
    VisualDirector("cultivation", "修真", "对照同一件器物修炼前后的变化，让观众看见进度。", "按器物亮起的时刻改变照度", ("烟墨", "铜绿"), "效果在施术之前已经出现"),
    VisualDirector("ancient", "古风", "从人物穿过的门洞建立内外关系，回望时沿用这处入口。", "门外与室内保持可辨的亮度差", ("陶红", "旧纸色"), "门洞在反打时换边"),
    VisualDirector("republic", "民国", "将来人第一次停步的位置与迎接者分开，保留二人之间的通道。", "以迎客处实际灯位确定影向", ("油墨蓝", "磨石色"), "来人尚未进入便出现在桌边"),
    VisualDirector("urban", "都市", "用桌沿或走廊拐角确定说话者的朝向，反打时接住对方的视线。", "同场窗面亮度一致", ("铝灰", "玻璃绿"), "对话双方看向同一侧的画外"),
    VisualDirector("school", "校园", "把座位、过道和发言人的关系留在第一镜，换座时展示经过。", "沿用教室窗户所在的一侧", ("粉笔白", "松石绿"), "同学未经移动就换了座位"),
    VisualDirector("apocalypse", "末日", "给藏身处和撤离方向各留一个可辨标志，移动镜接上前镜出口。", "保留场内可用灯源的明灭状态", ("铁锈橙", "水泥色"), "撤离标记无故变换位置"),
    VisualDirector("cyber", "赛博", "设备回应操作时先交代输入者，再展示同一设备的状态变化。", "屏幕亮度随设备状态改变", ("电蓝", "碳黑"), "相邻镜头设备状态自行复位"),
    VisualDirector("western", "西方奇幻", "用固定建筑或地形说明队伍前进方向，回切时保持行进次序。", "以行程的时辰统一人物投影", ("麦秆黄", "玄武岩灰"), "队伍在切镜时无故掉头"),
    VisualDirector("sweet", "校园甜宠", "在双方逐渐靠近时保留起初的间距，先呈现邀请再给回应。", "双方反应镜使用同一环境曝光", ("蜜桃橙", "海盐蓝"), "回应镜先发生在邀请之前"),
)

DIRECTORS = {director.name: director for director in _PROFILES}

_RECIPE_ALIASES = {
    "xuanhuan": "xianxia",
    "dushi": "urban",
    "tianping": "sweet",
    "xuanyi": "urban",
    "gufeng_tianyuan": "ancient",
    "songdai_duanju": "ancient",
    "wuxia_combat": "ancient",
}

# Each direction stands on its own when the editor changes the shot size.
COVERAGE_BY_SIZE = {
    "远景": "本镜先读地点和出入口，人物移动可用场地中的固定物校对方向。",
    "全景": "留出走位的起点和终点，人物离开时给下一镜保留出口。",
    "中景": "让正在进行的动作与接应它的人或物同时可读。",
    "近景": "给视线所向的一边留空间，以反应的开始或结束作为剪接点。",
    "特写": "只呈现分镜点名的细节，并接续上一镜中该细节的位置和状态。",
}


def coverage_for_shot(shot_type: str | None) -> str:
    return COVERAGE_BY_SIZE.get((shot_type or "").strip(), "")


def get_director(name: str) -> VisualDirector:
    canonical = _RECIPE_ALIASES.get(name, name)
    if canonical not in DIRECTORS:
        raise ValueError(f"未知的视觉导演规则档: {name!r}，可用: {', '.join(sorted(DIRECTORS))}")
    return DIRECTORS[canonical]


def list_directors() -> list[dict]:
    return [
        {"name": item.name, "label": item.label, "scene_tag": item.scene_tag,
         "palette": list(item.palette), "lighting": item.lighting}
        for item in DIRECTORS.values()
    ]


def visual_director_prompt_suffix(name: str) -> str:
    guide = get_director(name)
    return f"视觉导演[{guide.scene_tag}]。{guide.continuity}{guide.lighting}。场内已有的陈设和服装沿用分镜设定。"


def visual_director_negative_prompt(name: str) -> str:
    return ", ".join(get_director(name).negatives)


def visual_director_negative_pool(name: str) -> str:
    return "negative: " + visual_director_negative_prompt(name)


def merge_director_into_options(name: str, base_options: dict | None = None) -> dict:
    guide = get_director(name)
    return {
        "visual_director_name": guide.name,
        "scene_tag": guide.scene_tag,
        "five_layer": guide.five_layer,
        "lighting": guide.lighting,
        "palette": list(guide.palette),
        "extra_negatives": list(guide.negatives),
        "hand_safety": list(guide.hand_safety),
        **(base_options or {}),
    }
