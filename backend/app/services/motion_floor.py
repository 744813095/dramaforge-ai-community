"""i2v 运动量下限 —— 给每一镜补一个**主体语义动作**，消灭幻灯片感。

## 为什么需要这一层

实测 v3 成片（`generated/qwen-tokenplan-test/ep01-v3/`）：

- 近静止帧占比 **17.4%**（阈值 5%），145 帧帧差 < 0.6，且**连续挤在第 1/26/27 秒**
- 六条 i2v_prompt 里，「缓缓 / 轻轻 / 微微」共出现 6 次，**动的全是环境**
  （晨雾、稻穗、溪水、布幔、炊烟、灯火、云雾）
- 人物动作写的是「保持蹲坐」「静立于竹竿旁」「微微侧头」—— **都是状态，不是动作**

模型忠实执行了提示词。一镜 5.17 秒，人物的语义动作是零，模型只能用环境微动
填帧差 —— 那就是幻灯片。

根因是提示词层的系统性偏差，三层叠加：

1. ``lead_video/prompt.py`` 的 ``MAGNITUDE_OK`` 白名单**只有减速词**
   （缓慢/轻微/微微/轻轻/极缓/渐渐），整个提示词层没有「最小运动量」的概念。
2. ``check_action()`` 校验四个维度（过大 / 复合 / 缺幅度词 / 过长），
   **唯独没有「过小」**。它只拦「动得太狠把脸撕了」，不拦「根本没动」。
3. 逐镜手写的 prompt 也顺着同一套美学，把「静」写到了极致。

## 本模块做什么

把「幅度」从一维（缓慢 ↔ 剧烈）扩成**两维**：幅度大小 × 主体语义动作的有无。

    MOTION_FLOOR    一组「动作明确但不产生位移」的人物动作词
    ensure_motion_floor(prompt, action_hint=...)   幂等补齐，永不抛异常
    audit_motion(prompt)                          只报告不改写
    has_subject_motion(prompt)                    判据（两者共用，避免错位）

## 两件正交的事

``ensure_motion_floor`` 会做两件事，彼此独立：

1. **补主体动作** —— ``has_subject_motion`` 判为「没有」时追加一条分句。
2. **解除状态词歧义** —— 原文含「静立 / 保持蹲坐」这类词时，补一句
   ``STATIC_RELEASE_NOTE``（中文，给模型看）。i2v 最常见的失败是这类词把模型
   锚死在静止上，补的动作被静上加静抵消 —— 只丢英文幂等标签治不了。

## 硬约束（照抄 `lead_video/prompt.py` 的既有结论）

- **一镜只给一个微动作。** 复合动作（一边转身一边抬手）在 i2v 里必崩
  （见该模块 docstring 硬约束 2）。所以注入的是**独立分句**，不是往原句里塞动词。
- **动作要有幅度词。** 注入的分句自带 ``MAGNITUDE_OK`` 里的词，自己满足校验，
  不蹭原 prompt 的。
- **末帧构图要回到首帧。** 每个动作词自带收尾句（如「手臂自然落回身侧」），
  保证动作做完人还在原位 —— 否则下一镜转场会跳。
- **动作词必须「结果留在原地」**，不产生位移。这是与「保持构图不变、镜头固定」
  共存的前提。

⚠️ **不改** ``lead_video/prompt.py`` 的 ``MAGNITUDE_OK`` / ``check_action`` ——
那两个符号被 66 个既有测试锁定。本模块复用其**措辞语义**（用词保持一致），
下限逻辑独立实现。

⚠️ **本模块不调用任何 provider，也不碰 ORM。** 与 ``video_prompt_policy.py``
同级，可被 pipeline / API / 前端预览任一层安全复用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: 幂等标记。prompt 一旦含它，``ensure_motion_floor`` 直接返回，不再注入。
#: 复用项目既有标记模式（``LEAD_PROMPT_V1`` / ``COMIC_PROMPT_V1``）。
MOTION_FLOOR_TAG = "MOTION_FLOOR_V1"

#: 注入分句的前缀。放在行首便于人工识别与前端高亮。
MOTION_CLAUSE_PREFIX = "主体动作："

#: 注入分句主体（``人物<幅度词><动作><object>``，**不含**收尾句与前缀）的长度上限。
#: 对齐 ``lead_video/prompt.py`` 的 40 字夹取口径 —— 免得同一条动作在
#: 两条路线里一个被截一个不被截。收尾句不占这个额度：它是安全冗余，放不下就整句不要。
MOTION_CLAUSE_MAX = 56


@dataclass(frozen=True)
class MotionEntry:
    """一个主体动作词：动作本身 + 幅度词 + 收尾句。"""

    #: 动作词（也是 ``has_subject_motion`` 的命中判据）
    verb: str
    #: 动作对象，拼在动词后面（如「抬手**理鬓边**」）
    target: str
    #: 幅度词，取自 ``lead_video.MAGNITUDE_OK`` 的措辞
    magnitude: str
    #: 收尾句 —— 保证动作做完人回到原位，末帧构图接近首帧
    closing: str

    def clause(self) -> str:
        """拼成注入用的独立分句（不含 ``MOTION_CLAUSE_PREFIX`` 前缀）。"""
        return f"人物{self.magnitude}{self.verb}{self.target}，{self.closing}"


#: 主体动作词表 —— 全部「结果留在原地」，不产生位移。
#:
#: 选词标准（三条同时满足）：
#:   ① 动作明确，模型不会理解成「保持不动」
#:   ② 结果留原地，与固定机位 / 构图不变不冲突
#:   ③ 不涉及手在画面中心的精细操作（针线、持物），避免手部崩坏
MOTION_FLOOR: tuple[MotionEntry, ...] = (
    # 同一动词若有两条，「收尾句短的在前、长的在后」是刻意的 ——
    # 见 pick_action：短的那条只要有一处词被正文占用就会整条跳过，
    # 长的排在后面正好补位（「低头看向手边」→「低头整理衣襟」）。
    #
    # ⚠️ ``magnitude`` **只能取 ``MAGNITUDE_OK`` 里的词**，且词形要逐字一致 ——
    # 白名单里没有「缓缓」，写「缓缓」会被 ``check_action`` 判缺幅度词
    # （实测：第一版全表用「缓缓」，8 条分句当场红了）。
    # 「缓缓」在中文提示词里太常用，但改 ``MAGNITUDE_OK`` 会动到 66 个既有测试，
    # 所以这里把措辞改掉，而不是去扩白名单。
    MotionEntry("侧身转头", "看向远处", "轻微", "随后转回原朝向"),
    MotionEntry("转头", "看向远处", "缓慢", "随后转回原朝向"),
    MotionEntry("抬手", "理了理鬓边", "轻轻", "手臂随后落回身侧"),
    MotionEntry("低头", "看向手边", "微微", "随后抬眼回到原处"),
    MotionEntry("抬眼", "望向远处", "缓慢", "目光随后收回原处"),
    MotionEntry("伸手", "理了理衣袖", "轻轻", "手随后收回身侧"),
    MotionEntry("点头", "应了一声", "轻轻", "随后回到原姿态"),
    MotionEntry("侧头", "倾听周围动静", "轻轻", "随后转回原朝向"),
    MotionEntry("抬手", "拢了拢衣袖", "缓慢", "手臂随后自然落回身侧"),
    MotionEntry("微微侧身", "面向光源", "轻微", "随后转回原朝向"),
    MotionEntry("低头", "整理衣襟", "轻微", "双手随后自然落回身侧"),
)

#: 兜底顺序（表本身的声明顺序，显式写出以防将来重排表时改变行为）。
_PRIORITY: tuple[str, ...] = tuple(e.verb for e in MOTION_FLOOR)

#: 同动词多条时取**最后**一条：``_BY_VERB`` / ``_CLAUSE_BY_VERB`` 的 dict 语义即如此。
#: 这与表里「短收尾在前、长收尾在后」的排法一致，见 ``MOTION_FLOOR`` 上方的注释。
_BY_VERB: dict[str, MotionEntry] = {e.verb: e for e in MOTION_FLOOR}
_CLAUSE_BY_VERB: dict[str, str] = {e.verb: e.clause() for e in MOTION_FLOOR}

#: 纯状态词 —— 出现这些**不算**有主体动作。
#:
#: 这些词正是 v3 六镜的人物描述（「静立」「保持蹲坐」「微微侧头」）。
#: 之所以要显式列出来：``has_subject_motion`` 走的是**动作词白名单**，
#: 本可以不管状态词；但把状态词列出来有两个好处 ——
#: ① 让「为什么这一镜被判为无动作」可读；② 前端预览可以把命中原因显示出来。
STATIC_POSE_WORDS: tuple[str, ...] = (
    "静立", "站立不动", "保持站立", "保持蹲坐", "蹲坐不动", "保持坐姿",
    "保持不动", "静止", "纹丝不动", "保持姿态", "维持姿态", "停留在原地",
)

#: 显式空镜标记 —— 命中即原样返回（允许纯环境动）。
EMPTY_SHOT_MARKERS: tuple[str, ...] = ("空镜", "empty_shot", "EMPTY_SHOT")

#: 状态词的**豁免标记**：整条 prompt 里一旦出现它，说明状态词已被运动量下限
#: 处理过，不再是「没动作」的证据。
#:
#: 为什么要专门写个中文标记，而不是直接判 ``MOTION_FLOOR_TAG``：
#: 标签是给代码看的（幂等短路靠它），中文标记是给**模型**看的 ——
#: 它要能读明白「站着别动」与「手在动」并不冲突。i2v 的常见失败是
#: 「人物保持蹲坐」把模型锚死在静止上，让动作被静上加静抵消；
#: 补一句转向说明，比只丢个英文标签管用。
STATIC_RELEASE_NOTE = "（人物保持当前姿态不移动位置，仅做上述动作）"

#: 主角指代词，用于 ``has_subject_motion`` 定位「人物做了什么」。
_SUBJECT_WORDS: tuple[str, ...] = ("人物", "女子", "男子", "她", "他", "主角")

#: 指代词到动作词之间的最大间隔（字符）。
#: 收紧到 8 是实测推敲的结果：v3 镜1 写的是「人物缓步前行」，「**前行**」会子串撞上
#: 词表里的「抬步」；窗口放到 12 就会把这一镜误判成「已有动作」，从而漏掉。
#: 8 字既能命中全部合法写法（「人物缓缓抬眼」「女子微微低头」间隔都 ≤4），
#: 又不至于把远景描述捞进来。
_SUBJECT_WINDOW = 8

_TAG_RE = re.compile(re.escape(MOTION_FLOOR_TAG), re.IGNORECASE)

#: 动作槽位标记 —— 认这些标记后面的动作，不要求前置主语。
#: 见 ``declared_action``：lead_video 线把动作写在专用槽位里，槽位内没有指代词。
ACTION_SLOT_MARKERS: tuple[str, ...] = ("单一微动作：", "单一微动作:", "微动作：")

#: 从槽位标记之后取多长一段找动作词。动作本身 ≤40 字（``normalize_action`` 的夹取口径），
#: 留到 48 足够覆盖，又不至于把槽位后面的环境描述一起捞进来。
_SLOT_WINDOW = 48


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def is_empty_shot(text: str) -> bool:
    """是否显式声明为空镜（允许纯环境动）。"""
    lowered = _text(text).lower()
    return any(m.lower() in lowered for m in EMPTY_SHOT_MARKERS)


def declared_action(text: str) -> bool:
    """prompt 里是否**显式声明过一个动作槽位**，且槽位里是词表内的动作。

    为什么需要这条通路：``build_i2v_prompt``（lead_video 线）把动作写在
    ``单一微动作：缓慢转头看向远处`` 这样的**专用槽位**里，槽位内没有主语
    ——「缓慢转头看向远处」本身就是这一镜唯一的主体动作，却因为
    ``has_subject_motion`` 要求动作词前有指代词而被判成「没有动作」。

    那层主语要求是给**自由散文**用的防误判（防「抬眼可见的远山」），
    在专用槽位里就是纯误伤。所以这里单独认槽位，不放松散文判据。

    认槽位要两个条件同时成立：① 出现槽位标记；② 标记后确实跟着词表内的动作。
    只认标记会让「单一微动作：（待定）」这类占位符混过去。
    """
    body = _text(text)
    if not body:
        return False
    for marker in ACTION_SLOT_MARKERS:
        idx = body.find(marker)
        if idx < 0:
            continue
        # 只看槽位标记之后的一小段：够覆盖动作本身，又不至于把后文环境描述捞进来。
        slot = body[idx + len(marker): idx + len(marker) + _SLOT_WINDOW]
        if any(entry.verb in slot for entry in MOTION_FLOOR):
            return True
    return False


def unpin_static_pose(prompt: str) -> bool:
    """判断这条 prompt 是否含会被模型当「别动」读的状态词（静立 / 保持蹲坐…）。"""
    body = _text(prompt)
    return any(w in body for w in STATIC_POSE_WORDS)


def has_subject_motion(text: str) -> bool:
    """prompt 里是否已经存在一个**主体语义动作**。

    两条通路（任一成立即算）：

    1. **专用槽位**（``declared_action``）—— ``单一微动作：xxx`` 这类显式声明。
    2. **散文指代** —— ``MOTION_FLOOR`` 的任一词出现，**且**该词前面有主角指代词
       （人物/女子/男子/她/他/主角）。

    为什么散文那条要求指代词在前：``抬眼`` 这类词可能出现在环境描述里
    （「竹影抬眼」这种写法在环境描摹中确实会冒出来）。要求 `人物` 在前，
    是把它锁死在「人物做了这个动作」上。

    注意：**不认**纯状态词（静立 / 保持蹲坐 / 微微侧头）。那正是 v3 的病根 ——
    但它只影响本函数的返回值，不影响措辞：「有动作」与「状态词需不需要补说明」
    是两件正交的事，后者由 ``ensure_motion_floor`` 里的 ``needs_release`` 分支处理。
    """
    body = _text(text)
    if not body:
        return False
    if declared_action(body):
        return True
    for entry in MOTION_FLOOR:
        start = 0
        while True:
            idx = body.find(entry.verb, start)
            if idx < 0:
                break
            prefix = body[max(0, idx - _SUBJECT_WINDOW): idx]
            if any(s in prefix for s in _SUBJECT_WORDS):
                return True
            start = idx + len(entry.verb)
    return False


def pick_action(action_hint: str = "", *, avoid: str = "") -> MotionEntry:
    """选一个动作词：优先从 ``action_hint`` 里找，否则按 ``MOTION_FLOOR`` 表序兜底。

    ``action_hint`` 命中就按表序取先出现的那个 —— 分镜动作栏是这一镜真正发生的事
    （如「蹲在车轮旁检查轮胎」），比兜底词贴题得多，可预测性靠表序保证。

    ``avoid`` 是当前 prompt 正文。**只有在没有 hint 时才用它排重**：
    已经出现过的动作词会被跳过，避免「人物抬眼…… 主体动作：人物缓缓抬眼」这种
    自我重复。同一动词有多条时短的在前 —— 短的那条只要有一个词被占用就整条跳过，
    长的正好补位（「低头看向手边」→「低头整理衣襟」）。

    hint 命中时不排重是刻意的：分镜写「女子微微低头」意味着这一镜就该低头，
    此时换成一个不相干的兜底动作（「抬手」）比重复更糟 —— 而且词重复只是措辞
    问题，动作本身仍是独立分句，不会触发 ``COMPOUND_MARKERS``。
    """
    hint = _text(action_hint)
    if hint:
        for entry in MOTION_FLOOR:
            if entry.verb in hint:
                return entry

    body = _text(avoid)
    for entry in MOTION_FLOOR:
        if entry.verb not in body:
            return entry
    # 全部动作词都在正文里出现过了 —— 随便给一个，宁可有轻微重复也不给零动作。
    return MOTION_FLOOR[0]


def build_motion_clause(entry: MotionEntry) -> str:
    """拼出完整注入分句（含前缀与幂等标记）。

    **动作本身必须完整，绝不截断。** 动作是这条分句的全部意义，切掉尾巴会得到
    半句乱码（「人物缓缓抬起手理了理鬓」）。超预算时按优先级舍弃收尾句 ——
    v3 六条实测里，出现「人物保持蹲坐」的镜 4 就会触发这条路径。
    """
    action_part = f"人物{entry.magnitude}{entry.verb}{entry.target}"
    body = f"{MOTION_CLAUSE_PREFIX}{action_part}"
    if len(action_part) <= MOTION_CLAUSE_MAX:
        body = f"{body}，{entry.closing}"
    return f"{body}【{MOTION_FLOOR_TAG}】"


def ensure_motion_floor(
    prompt: str,
    *,
    action_hint: str = "",
    is_empty: bool = False,
) -> str:
    """给 prompt 补齐主体动作。**幂等**，**永不抛异常**。

    短路顺序（与 ``audit_motion`` 共用同一套判据）：

    1. 已含 ``MOTION_FLOOR_TAG`` → 原样返回
    2. 空镜（显式参数或 prompt 含空镜标记）→ 原样返回
    3. 已有主体动作（``has_subject_motion``）→ 原样返回

    都不命中才追加 ``；主体动作：人物<幅度词><动作>，<收尾句>【标记】``。

    永不抛异常的理由：运动量修正不该让一集出不了片 —— 与
    ``comic/delivery_qa.py`` 的「永不阻断出片」原则一致。任何内部异常都
    返回原 prompt，由事后 ``measure_motion`` 兜底。
    """
    try:
        original = "" if prompt is None else str(prompt)
        if not original:
            return original

        # 标记即幂等：它记的是「运动量下限这一层已经处理过这一镜」，至于当时
        # 判的是「已合规」还是「补了一条」，由 ``audit_motion`` 事后复核。
        # 所以这里绝不因为「标在但动作词没了」二次注入 —— 那是改写别人的成品。
        if _TAG_RE.search(original):
            return original
        if is_empty or is_empty_shot(original):
            return original

        # has_subject_motion 只影响**是否补动作**；状态词的说明句是另一件事 ——
        # 「人物静立 + 主体动作：抬手」会让模型左右为难（一边说别动一边说动手），
        # 所以只要原文有状态词就补一句说明解除歧义。这一条与「有没有动作」正交。
        needs_action = not has_subject_motion(original)
        needs_release = unpin_static_pose(original)
        if not needs_action and not needs_release:
            return original

        parts: list[str] = []
        if needs_action:
            parts.append(build_motion_clause(pick_action(action_hint, avoid=original)))
        if needs_release:
            parts.append(STATIC_RELEASE_NOTE)

        body = original.rstrip()
        separator = "" if body.endswith(("；", ";", "。", "，", ",")) else "；"
        return f"{body}{separator}{'；'.join(parts)}"
    except Exception:  # noqa: BLE001 —— 见 docstring：修正层不许炸掉出片
        return "" if prompt is None else str(prompt)


def audit_motion(prompt: str) -> list[str]:
    """只读体检：返回问题列表（空列表 = 通过）。永不抛异常。

    与 ``ensure_motion_floor`` 的短路顺序**逐条对应** —— 出现「audit 说没问题、
    ensure 又去注入」的错位，就是这里不一致了。
    """
    try:
        # 先看原文再看归一化后的正文：纯空白输入要报「为空」，而不是被归一化成
        # 空串后谎报「已处理」（那样会漏掉真正空 prompt 的告警）。
        if not _text(prompt):
            return ["prompt 为空"]
        body = _text(prompt)

        problems: list[str] = []
        if is_empty_shot(body):
            return problems  # 空镜豁免

        # 状态词**本身不算缺陷**：它只是「没有动作」的解释，不是独立问题。
        # 真正要报的是下面那条「缺少主体语义动作」。若状态词还在、但动作已补上
        # （``主体动作：…`` / ``STATIC_RELEASE_NOTE``），说明这一镜已被处理好 ——
        # 报「疑似纯状态描述」就是误报（第一版正是在这里红的）。
        pose = next((w for w in STATIC_POSE_WORDS if w in body), "")

        if not has_subject_motion(body) and STATIC_RELEASE_NOTE not in body:
            if pose:
                problems.append(
                    f"疑似纯状态描述「{pose}」：状态不算动作，人物像素不会变"
                )
            problems.append(
                "缺少主体语义动作：i2v 会退化成幻灯片（环境微动撑不起帧差）"
            )
        elif pose and STATIC_RELEASE_NOTE not in body:
            # 有动作，但原文还留着「保持蹲坐」这类词 —— 模型可能理解成「别动」，
            # 与补进去的动作互相抵消。这一类只提醒，不算硬缺陷。
            problems.append(
                f"状态词「{pose}」未解除歧义：建议补 {STATIC_RELEASE_NOTE}"
            )

        if not _TAG_RE.search(body):
            problems.append(
                f"未标记 {MOTION_FLOOR_TAG}：未被运动量下限处理过（或 prompt 已被手工改写）"
            )
        return problems
    except Exception:  # noqa: BLE001
        return ["运动量体检异常（已忽略，不阻断出片）"]


def motion_shot_log(shot_number: int, prompt: str) -> str:
    """低运动镜的日志行 —— 给后续调 ``MOTION_FLOOR`` 词表留证据。"""
    return f"[motion_floor] 镜{shot_number} 运动量不足：{_text(prompt)[:160]}"


__all__ = [
    "ACTION_SLOT_MARKERS",
    "EMPTY_SHOT_MARKERS",
    "MOTION_CLAUSE_MAX",
    "MOTION_CLAUSE_PREFIX",
    "MOTION_FLOOR",
    "MOTION_FLOOR_TAG",
    "STATIC_POSE_WORDS",
    "STATIC_RELEASE_NOTE",
    "MotionEntry",
    "audit_motion",
    "build_motion_clause",
    "declared_action",
    "ensure_motion_floor",
    "has_subject_motion",
    "is_empty_shot",
    "motion_shot_log",
    "pick_action",
    "unpin_static_pose",
]
