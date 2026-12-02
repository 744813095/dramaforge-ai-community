"""IP 安全改写层：扫描剧本 → 标记风险关键词 → 自动替换为通用版本。

DramaForge 允许用户上传剧本生成漫剧，可能无意中引入知名 IP
（小说/动漫/影视角色名、技能名、世界观）。抖音/小红书等平台对
AIGC 内容有 IP 审查，错生成可能下架。本模块提供：

- 输入审查（``scan_input``）
- 风险标记（``RiskFlag`` / ``ScanResult``）
- 自动改写（``auto_rewrite`` / ``scan_and_rewrite``），用户可通过参数关闭

纯规则匹配，不调用 LLM，不引入第三方依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional


class RiskLevel(str, Enum):
    """风险等级"""

    LOW = "LOW"            # 一般通用词，不需要替换
    MEDIUM = "MEDIUM"      # 可能是 IP 衍生词，建议 warn
    HIGH = "HIGH"          # 明确知名 IP 角色/世界名，必须替换


@dataclass(frozen=True)
class IPEntry:
    """一个 IP 关键词条目"""

    original: str              # 原词
    risk: RiskLevel
    category: str              # "character" | "skill" | "world" | "title" | "object"
    safe_replacement: str      # 通用替换词
    source_ip: Optional[str] = None  # 来源 IP 名，例如 "斗破苍穹"


# 初始内置词典
DEFAULT_IP_DICT: list[IPEntry] = [
    # 玄幻 - 斗破苍穹
    IPEntry("萧炎", RiskLevel.HIGH, "character", "阿岚", "斗破苍穹"),
    IPEntry("萧薰儿", RiskLevel.HIGH, "character", "阿雪", "斗破苍穹"),
    IPEntry("药老", RiskLevel.HIGH, "character", "药伯", "斗破苍穹"),
    IPEntry("斗气", RiskLevel.MEDIUM, "skill", "真气", "斗破苍穹"),
    IPEntry("斗帝", RiskLevel.HIGH, "title", "圣境强者", "斗破苍穹"),
    IPEntry("异火", RiskLevel.MEDIUM, "object", "灵焰", "斗破苍穹"),
    IPEntry("云韵", RiskLevel.HIGH, "character", "云姑娘", "斗破苍穹"),
    IPEntry("美杜莎", RiskLevel.MEDIUM, "character", "蛇女王", "斗破苍穹"),
    # 玄幻 - 斗罗大陆
    IPEntry("唐三", RiskLevel.HIGH, "character", "小唐", "斗罗大陆"),
    IPEntry("小舞", RiskLevel.HIGH, "character", "小舞", "斗罗大陆"),  # 名字太通用，替换词与原词相同即不改动
    IPEntry("蓝银草", RiskLevel.HIGH, "skill", "灵草", "斗罗大陆"),
    IPEntry("魂环", RiskLevel.MEDIUM, "object", "灵环", "斗罗大陆"),
    IPEntry("昊天锤", RiskLevel.HIGH, "object", "苍天巨锤", "斗罗大陆"),
    IPEntry("史莱克学院", RiskLevel.HIGH, "world", "群英学院", "斗罗大陆"),
    # 仙侠 - 凡人修仙传
    IPEntry("韩立", RiskLevel.HIGH, "character", "韩小哥", "凡人修仙传"),
    IPEntry("韩跑跑", RiskLevel.HIGH, "character", "韩小哥", "凡人修仙传"),
    IPEntry("南宫婉", RiskLevel.HIGH, "character", "南宫婉儿", "凡人修仙传"),
    IPEntry("掌天瓶", RiskLevel.HIGH, "object", "青玉小瓶", "凡人修仙传"),
    # 玄幻 - 遮天
    IPEntry("叶凡", RiskLevel.HIGH, "character", "阿凡", "遮天"),
    IPEntry("荒古圣体", RiskLevel.HIGH, "skill", "古神血脉", "遮天"),
    # 古风/武侠 - 金庸
    IPEntry("令狐冲", RiskLevel.HIGH, "character", "令公子", "笑傲江湖"),
    IPEntry("张无忌", RiskLevel.HIGH, "character", "张公子", "倚天屠龙记"),
    IPEntry("郭靖", RiskLevel.HIGH, "character", "郭大侠", "射雕英雄传"),
    IPEntry("黄蓉", RiskLevel.HIGH, "character", "黄姑娘", "射雕英雄传"),
    IPEntry("降龙十八掌", RiskLevel.HIGH, "skill", "降龙掌法", "金庸"),
    IPEntry("九阳神功", RiskLevel.HIGH, "skill", "纯阳心法", "倚天屠龙记"),
    IPEntry("独孤九剑", RiskLevel.HIGH, "skill", "无名剑诀", "笑傲江湖"),
    # 日漫（少量高危）
    IPEntry("鸣人", RiskLevel.HIGH, "character", "小火", "火影忍者"),
    IPEntry("路飞", RiskLevel.HIGH, "character", "小航", "海贼王"),
    IPEntry("皮卡丘", RiskLevel.HIGH, "character", "电球兽", "精灵宝可梦"),
    IPEntry("孙悟空", RiskLevel.MEDIUM, "character", "猴王", "龙珠/西游记"),
    IPEntry("宇智波", RiskLevel.HIGH, "world", "焰羽一族", "火影忍者"),
    IPEntry("查克拉", RiskLevel.HIGH, "skill", "灵力", "火影忍者"),
    IPEntry("恶魔果实", RiskLevel.HIGH, "object", "异能果实", "海贼王"),
    # 仙侠/修真通用
    IPEntry("元婴", RiskLevel.MEDIUM, "title", "大成修士", None),
    IPEntry("渡劫", RiskLevel.MEDIUM, "skill", "破境", None),
    IPEntry("金丹", RiskLevel.LOW, "title", "金丹", None),
    IPEntry("筑基", RiskLevel.LOW, "title", "筑基", None),
    # 网文高频 IP 名
    IPEntry("林动", RiskLevel.HIGH, "character", "小林", "武动乾坤"),
    IPEntry("牧尘", RiskLevel.HIGH, "character", "阿牧", "大主宰"),
    IPEntry("周元", RiskLevel.HIGH, "character", "周小哥", "元尊"),
    IPEntry("萧鼎", RiskLevel.HIGH, "character", "鼎公子", None),
    IPEntry("罗峰", RiskLevel.HIGH, "character", "阿峰", "吞噬星空"),
    IPEntry("王林", RiskLevel.HIGH, "character", "王师兄", "仙逆"),
    # 英文高频（大小写不敏感示例）
    IPEntry("Naruto", RiskLevel.HIGH, "character", "Blaze", "火影忍者"),
    IPEntry("Pikachu", RiskLevel.HIGH, "character", "Sparky", "精灵宝可梦"),
    IPEntry("Luffy", RiskLevel.HIGH, "character", "Sailor", "海贼王"),
]


@dataclass
class RiskFlag:
    """单条风险标记"""

    original: str
    risk: RiskLevel
    category: str
    replacement: str
    source_ip: Optional[str]
    context: str          # 原词所在的上下文（前后各10字）
    start: int = -1       # 匹配位置（供 auto_rewrite 倒序替换用）


@dataclass
class ScanResult:
    """一次扫描的完整结果"""

    original_text: str
    safe_text: str                  # 改写后的安全文本
    flags: list[RiskFlag] = field(default_factory=list)
    high_count: int = 0
    medium_count: int = 0


# 当前生效词典（可运行时增删）
_IP_DICT: list[IPEntry] = list(DEFAULT_IP_DICT)


def _is_ascii_word_char(ch: str) -> bool:
    """判断字符是否为英文单词字符（用于英文词边界判断）"""
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _find_occurrences(text: str, word: str) -> list[int]:
    """在 text 中查找 word 的所有出现位置。

    - 中文直接 substring 匹配
    - 英文大小写不敏感，且要求词边界（避免 "Naruto" 匹配 "Narutoo"）
    """
    is_english = word.isascii()
    haystack = text.lower() if is_english else text
    needle = word.lower() if is_english else word

    positions: list[int] = []
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx < 0:
            break
        if is_english:
            before_ok = idx == 0 or not _is_ascii_word_char(text[idx - 1])
            after_end = idx + len(needle)
            after_ok = after_end >= len(text) or not _is_ascii_word_char(text[after_end])
            if before_ok and after_ok:
                positions.append(idx)
        else:
            positions.append(idx)
        start = idx + 1
    return positions


def _make_context(text: str, start: int, length: int) -> str:
    """截取匹配词前后各 10 个字符作为上下文"""
    lo = max(0, start - 10)
    hi = min(len(text), start + length + 10)
    return text[lo:hi]


def scan_input(text: str) -> list[RiskFlag]:
    """扫描文本，返回所有风险标记（不改写）。

    匹配规则：
    1. 长匹配优先（先匹配 "荒古圣体" 再匹配 "荒古"），短词不再匹配已被
       长词占用的区间
    2. 大小写不敏感（仅对英文）
    3. 中文直接匹配
    4. 英文词边界匹配（避免误伤）；中文靠多字词整体匹配避免误伤

    context 字段截取匹配词前后各 10 个字符。
    返回的 flags 按匹配位置升序排列。
    """
    if not text:
        return []

    occupied: set[int] = set()
    flags: list[RiskFlag] = []

    entries = sorted(_IP_DICT, key=lambda e: len(e.original), reverse=True)
    for entry in entries:
        if not entry.original:
            continue
        for pos in _find_occurrences(text, entry.original):
            span = range(pos, pos + len(entry.original))
            if any(i in occupied for i in span):
                continue
            occupied.update(span)
            flags.append(
                RiskFlag(
                    original=entry.original,
                    risk=entry.risk,
                    category=entry.category,
                    replacement=entry.safe_replacement,
                    source_ip=entry.source_ip,
                    context=_make_context(text, pos, len(entry.original)),
                    start=pos,
                )
            )

    flags.sort(key=lambda f: f.start)
    return flags


def auto_rewrite(
    text: str,
    flags: list[RiskFlag],
    *,
    replace_high: bool = True,
    replace_medium: bool = False,
) -> str:
    """根据 flags 列表改写文本。

    - replace_high=True：替换所有 HIGH 风险词
    - replace_medium=True：替换所有 MEDIUM 风险词（默认只 warn 不替换）
    - 替换时按位置倒序，避免破坏前面的索引

    返回改写后的字符串。
    """
    targets: list[RiskFlag] = []
    for flag in flags:
        if flag.start < 0 or flag.replacement == flag.original:
            continue
        if flag.risk is RiskLevel.HIGH and replace_high:
            targets.append(flag)
        elif flag.risk is RiskLevel.MEDIUM and replace_medium:
            targets.append(flag)

    result = text
    for flag in sorted(targets, key=lambda f: f.start, reverse=True):
        end = flag.start + len(flag.original)
        result = result[: flag.start] + flag.replacement + result[end:]
    return result


def scan_and_rewrite(
    text: str,
    *,
    replace_high: bool = True,
    replace_medium: bool = False,
) -> ScanResult:
    """一次性调用 scan_input + auto_rewrite，返回完整 ScanResult。

    ScanResult.safe_text 是改写后的安全文本；
    ScanResult.high_count / medium_count 是风险统计。
    """
    flags = scan_input(text)
    safe_text = auto_rewrite(
        text, flags, replace_high=replace_high, replace_medium=replace_medium
    )
    return ScanResult(
        original_text=text,
        safe_text=safe_text,
        flags=flags,
        high_count=sum(1 for f in flags if f.risk is RiskLevel.HIGH),
        medium_count=sum(1 for f in flags if f.risk is RiskLevel.MEDIUM),
    )


def add_ip_entry(entry: IPEntry) -> None:
    """运行时添加 IP 条目（线程不安全，单进程用即可）。

    若已存在同 original 的条目则覆盖。
    """
    for i, existing in enumerate(_IP_DICT):
        if existing.original == entry.original:
            _IP_DICT[i] = entry
            return
    _IP_DICT.append(entry)


def get_dict_snapshot() -> list[IPEntry]:
    """返回当前词典快照（条目本身为 frozen dataclass，不可变）"""
    return [replace(entry) for entry in _IP_DICT]


def load_user_overrides(overrides: list[dict]) -> None:
    """从用户配置覆盖默认词典。overrides 元素格式：

    {"original": "叶凡", "risk": "HIGH", "category": "character",
     "safe_replacement": "我的角色名", "source_ip": "自定义"}

    同 original 的条目会被用户配置替换，不存在则追加。
    """
    for item in overrides:
        add_ip_entry(
            IPEntry(
                original=item["original"],
                risk=RiskLevel(item["risk"]),
                category=item["category"],
                safe_replacement=item["safe_replacement"],
                source_ip=item.get("source_ip"),
            )
        )


def reset_dict() -> None:
    """恢复默认词典（主要供测试使用）"""
    _IP_DICT.clear()
    _IP_DICT.extend(DEFAULT_IP_DICT)
