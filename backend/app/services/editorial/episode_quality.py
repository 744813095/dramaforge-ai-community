"""Deterministic, evidence-backed checks for an episode script.

The service intentionally uses small heuristics rather than attempting to judge
whether a story is good.  Its job is to produce reproducible evidence that a
formal reviewer can agree with or dispute, and to bind that evidence to the
exact script that was reviewed.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..compliance import run_full_compliance_check


EDITORIAL_SCHEMA_VERSION = "hongguo_editorial_v1"
DETERMINISTIC_SCHEMA_VERSION = "hongguo_deterministic_v1"
MAX_DIALOGUE_CHARS = 18
MAX_PACE_GAP_SECONDS = 25.0
OPENING_CONFLICT_DEADLINE_SECONDS = 15.0

_SCENE_RE = re.compile(r"^(?:(?:INT|EXT|INT\.?/EXT|内|外)[.．\s])", re.I)
_DURATION_RE = re.compile(r"[【（(]\s*(\d+(?:\.\d+)?)\s*秒\s*[】）)]")
_DIALOGUE_RE = re.compile(r"^\s*([^：:]{1,30})\s*[：:]\s*(.*?)\s*$")
_SOUND_RE = re.compile(r"(?:^音效[：:]|^SFX\b|\[音效\]|【音效】|（音效）)", re.I)
_CHINESE_RE = re.compile(r"[\u3400-\u9fff]")

_OPENING_EVENT_RE = re.compile(
    r"(?:[？?！!]$|拍在|拍下|砸|推门|冲进|冲出|奔|逃|追|抓住|拔出|掏出|倒下|跪下|扇|打碎|开枪|爆炸|警报|"
    r"危险|来不及|快走|别动|住手|签字|离婚|我决定|我要|必须|拒绝|不是|发现|认出|"
    r"突然|竟然|没想到|不许|滚开|救命|你为什么|你敢|谁是|凭什么)",
)
_MEANINGFUL_RE = re.compile(
    r"(?:拍在|砸|推门|冲|奔|逃|追|抓|拔|掏|倒下|跪|打碎|开枪|爆炸|警报|危险|来不及|快走|别动|住手|"
    r"签字|离婚|决定|拒绝|不是|原来|真相|秘密|身份|发现|认出|突然|竟然|没想到|不许|滚开|救命|"
    r"[？?！!])"
)
_CLIFFHANGER_RE = re.compile(
    r"(?:[？?]$|突然|警报|门外|脚步|枪响|电话|手机|响起|停电|爆炸|危险|追来|抓住|冲进|推门|"
    r"发现|必须|决定|拒绝|来不及|倒下|昏迷|未完|下一集|"
    r"抢|伸手|转动|切黑|画面切黑|被打断|"
    # 未完成 / 被截断的动作本身就是钩子：抬到一半的手、迈出的半步、刚要开口。
    # 只认字面词「被打断」会把这些最典型的悬念结尾判成 cliffhanger_missing。
    r"正要|刚要|刚迈|刚伸|刚张|正要开口|还没|未及|迈|扑|抬手|张口|停住|停手|"
    r"转过身|转过头|骤停|戛然|静止|黑屏|心跳)",
)
_PAYOFF_RE = re.compile(
    r"(?:反转|却|竟然|没想到|发现|识破|揭开|成功|赢|打脸|救下|拿到|答应|拒绝|不是|"
    r"决定|签字|离婚|偿还|被捕|获救|揭露)",
)
_CONCRETE_PARTICIPANT_PATTERN = (
    r"(?:你|我|他|她|他们|她们|我们|咱们|"
    r"(?!(?:故事|剧情|悬念|真相|秘密|身份|事情|接下来|本集|这一集|"
    r"这个|这场|这部|一个|一场|一段))[\u3400-\u9fff]{2,4}?)"
)
_CONCRETE_IDENTITY_PATTERN = (
    r"(?!(?:(?:一个|一段|一场|这个|这场|这部|关于)的?)?"
    r"(?:故事|剧情|悬念))[^，。！？]{1,12}"
)
_SPECIFIC_REVEAL_RE = re.compile(
    r"(?:原来是(?:你|我|他|她|他们|她们|我们|[\u3400-\u9fff]{2,4})"
    r"[^，。！？]{0,6}(?:救|害|骗|偷|拿|做|安排|保护|背叛|出卖|举报|杀|帮)"
    r"[^，。！？]{0,12}|真相[^，。！？]{0,10}(?:大白|揭开|揭露)|"
    rf"原来[，,\s]*{_CONCRETE_PARTICIPANT_PATTERN}\s*"
    rf"(?:(?:一直|真正|居然|竟然)\s*)?(?:才\s*)?是\s*{_CONCRETE_IDENTITY_PATTERN}|"
    rf"(?:真凶|凶手|内鬼|卧底|幕后主使|幕后黑手|叛徒|继承人|救命恩人|"
    rf"告密者|举报人|主谋|共犯)\s*(?:(?:原来|居然|竟然)\s*)?是\s*"
    rf"{_CONCRETE_PARTICIPANT_PATTERN}(?=[，。！？；;\s]|$))"
)
_INLINE_ACTION_RE = re.compile(
    r"(?:把|将|拍在|推|拿|抬|放|抓|握|拔|掏|冲|走|跑|转身|拥抱|亲吻|笑着|哭着|冷冷地|大喊|低声)"
)
_EXPOSITION_RE = re.compile(
    r"(?:因为|所以|过去|十年|从小|一直以来|事情是|事实|所谓|也就是说|其实|当年|解释|说明|告诉你|"
    r"所有|全部|原因|历史|背景|计划|规则|情况)",
)
_CROWD_RE = re.compile(r"(?:群众|人群|观众|宾客|军队|保安队|一群|众人|全场|大批|上百|千人|\d+人|五十人|百人)")
_NARRATOR_SPEAKER_RE = re.compile(r"(?:旁白|画外音|画外|内心独白|OS|VO|voice[ -]?over)", re.I)
_ACTOR_ACTION_RE = re.compile(
    r"(?:[\u3400-\u9fff]{2,4}|他|她|我|你|他们|她们|我们|两人|男人|女人|母亲|父亲|警察|医生)"
    r"(?:猛地|突然|立刻|马上|缓缓|狠狠地|悄悄地|冷冷地|笑着|哭着)?"
    r"(?:(?:把|将)[^，。！？]{0,20})?"
    r"(?:拍在|拍下|砸|推开|推门|冲进|冲出|奔|逃|追|抓住|拔出|掏出|倒下|跪下|扇|打碎|开枪|"
    r"转身|拥抱|亲吻|拿起|放下|递给|摔在)"
)
_GENERIC_STORY_FRAME_RE = re.compile(
    r"(?:这是|原来这是|这原来是|没想到这是|竟然这是|"
    r"这(?:竟然|却)(?:是|只是)|这只是|却是)"
    r"[^，。！？]{0,30}(?:故事|剧情|悬念)"
)
_GENERIC_TEASER_RE = re.compile(r"(?:接下来|会怎样|悬念|精彩|敬请|这一集|本集)")
_GENERIC_SURPRISE_ONLY_RE = re.compile(
    r"^(?:这)?(?:没想到|竟然|却)(?:啊|呀|呢|了|如此|这样|罢了)?[。！!…]*$"
)


def script_fingerprint(script: str) -> str:
    """Return the stable identity of the normalized script text."""

    normalized = "\n".join(
        line.rstrip() for line in (script or "").strip().splitlines()
    )
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def summary_matches_script(summary: Any, script: str) -> bool:
    """Return whether a persisted episode summary belongs to this exact script."""

    if isinstance(summary, dict):
        payload = summary
    elif isinstance(summary, str) and summary.strip():
        try:
            payload = json.loads(summary)
        except (TypeError, ValueError):
            return False
    else:
        return False
    return bool(
        isinstance(payload, dict)
        and payload.get("script_fingerprint") == script_fingerprint(script)
    )


def formal_report_matches_script(report: Optional[dict], script: str) -> bool:
    """Check report identity while retaining compatibility with bare identities.

    Formal evidence is deliberately strict: a matching fingerprint without the
    formal source and schema is a legacy or malformed report and cannot authorize
    production.
    """

    if not isinstance(report, dict):
        return False
    if report.get("final_script_fingerprint") != script_fingerprint(script):
        return False
    return bool(
        report.get("source") == "ai_review"
        and report.get("schema_version") == EDITORIAL_SCHEMA_VERSION
    )


def _bounded(text: str, limit: int = 120) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _event(
    event_type: str,
    line: int,
    text: str,
    duration: float,
    *,
    speaker: Optional[str] = None,
    explicit_duration: Optional[float] = None,
    spoken_duration: Optional[float] = None,
) -> dict:
    item = {
        "type": event_type,
        "kind": event_type,
        "line": line,
        "text": text,
        "content": text,
        "duration": round(float(duration), 2),
        "start": 0.0,
        "end": round(float(duration), 2),
        "time_range": [0.0, round(float(duration), 2)],
    }
    if speaker:
        item["speaker"] = speaker
    if explicit_duration is not None:
        item["explicit_duration"] = round(float(explicit_duration), 2)
    if spoken_duration is not None:
        item["spoken_duration"] = round(float(spoken_duration), 2)
    return item


def _dialogue_chars(text: str) -> int:
    return len(_CHINESE_RE.findall(text or ""))


def _finding(
    code: str,
    severity: str,
    dimension: str,
    message: str,
    *,
    line: Optional[int] = None,
    time_range: Optional[Sequence[float]] = None,
    evidence: Iterable[str] = (),
    repair: str = "",
) -> dict:
    bounded_evidence = [_bounded(str(item)) for item in evidence if str(item).strip()]
    if not bounded_evidence:
        bounded_evidence = [message]
    return {
        "code": code,
        "severity": severity,
        "dimension": dimension,
        "message": message,
        "line": line,
        "time_range": list(time_range) if time_range is not None else None,
        "evidence": bounded_evidence,
        "repair": repair,
    }


_SCRIPT_META_RE = re.compile(
    r"^[ \t]*(?:\*\*)?[ \t]*【[ \t]*"
    r"(?:本集完|钩子设计|钩子|人物设定|人物|角色|分集|剧名|故事设定|设定|创作说明|备注|说明)"
    r"[ \t]*】",
    re.M,
)


def strip_script_meta(script: str) -> str:
    """裁掉剧本正文之后的元信息说明段（【本集完】【钩子设计】【人物设定】…）。

    AI 生成的剧本习惯在正文后附一段「钩子设计 / 悬念 / 反转」说明，那是给人
    看的备注，不是剧情。这些段落如果一并送进评审，模型会把结尾读成「在总结
    已有悬念、没有新行动」，于是完整剧本被判成 ``cliffhanger_missing``——
    被拦的理由跟剧本质量无关。
    """

    text = script or ""
    match = _SCRIPT_META_RE.search(text)
    if match:
        text = text[: match.start()].rstrip()
    return text


def _is_scene_heading(line: str) -> bool:
    cleaned = line.strip().strip("*").strip()
    if _SCENE_RE.match(cleaned):
        return True
    # 「**场景一**」这种加粗场景标题也是场景头，不是可见动作。
    return bool(re.fullmatch(r"场\s*景?\s*[0-9一二三四五六七八九十百]+", cleaned))


_SCRIPT_FORMAT_LINE_RE = re.compile(
    r"^(?:"
    r"《[^》]*》"                                              # 片名
    r"|第\s*[0-9一二三四五六七八九十百]+\s*集"                 # 第 1 集 示例标题
    r"|(?:EXT|INT)\."                                          # EXT. 都市雨夜街道 - 夜
    r"|(?:景别|时长|时间|地点|场景|人物|角色|道具|服装|妆造|字幕|画面|镜头|特效|备注|说明|标题|出品|编剧|导演)\s*[：:]"
    r"|【\s*(?:音乐|音效|画外音|旁白|环境音|配乐)"
    r")",
    re.I,
)


def _is_script_format_line(line: str) -> bool:
    """剧本文档的格式标记行（片名/集号/场景头/景别/时长…）。

    这些行不是可见剧情，若被当成 action 事件，就会进入 required_beats，
    于是分镜门禁要求分镜去「映射」一个根本不存在的画面，任何剧本都过不去。
    """
    core = line.strip().strip("*").strip()
    if not core:
        return True
    return bool(_SCRIPT_FORMAT_LINE_RE.match(core))


_STRUCTURAL_LINE_RE = re.compile(
    r"^(?:"
    r"[-*+>#]+\s"                 # markdown 列表 / 引用 / 标题：- **悬念**：…
    r"|\d+[.)]\s"                  # 有序列表：1. ……
    r"|\*{0,2}\s*[（(]"            # 以括号开头的画面描述：**（结尾定格画面：…）
    r"|\*{0,2}\s*[△▲○●]"           # 分镜动作标记：△ 书签背面刻着一行小字
    r")"
)
"""剧本文档里不是台词的行（列表脚注/标题/画面描述/动作标记）。

这些行常带冒号，会被 `_DIALOGUE_RE` 当成「说话人：台词」，于是「悬念：…」
「**（结尾定格画面：…）」这类结构行被算成超长台词，把好剧本误判成硬伤。
"""


def _is_structural_line(line: str) -> bool:
    return bool(_STRUCTURAL_LINE_RE.match((line or "").strip()))


def _is_dialogue(line: str) -> Optional[Tuple[str, str]]:
    if _is_structural_line(line):
        return None
    match = _DIALOGUE_RE.match(line)
    if not match:
        return None
    speaker, text = match.groups()
    # A colon in a sound/action cue is not a spoken line.
    if _SOUND_RE.search(line) or speaker.strip() in {"音效", "SFX", "旁白音效"}:
        return None
    # 方括号标注（【音乐：…】【画面：…】）是舞台/音效提示，不是台词。
    if speaker.strip().startswith(("【", "[")):
        return None
    # 分镜参数行（**景别**：中景→特写）也不是台词。
    if re.search(r"(?:景别|时长|镜头|运镜|画面|构图|光线)\s*\**\s*$", speaker.strip()):
        return None
    return speaker.strip(), text.strip()


def _parse_script(script: str) -> Tuple[List[dict], List[dict], float]:
    """Parse lines into scene and content events with approximate timing."""

    lines = strip_script_meta(script).splitlines()
    scenes: List[dict] = []
    current: Optional[dict] = None

    def finish_scene() -> None:
        nonlocal current
        if current is not None:
            scenes.append(current)
            current = None

    for line_number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line:
            continue
        marker = _DURATION_RE.search(line)
        marker_duration = float(marker.group(1)) if marker else None
        if _is_scene_heading(line):
            finish_scene()
            current = {
                "line": line_number,
                "title": line,
                "duration": marker_duration,
                "events": [],
            }
            continue
        if _is_script_format_line(line):
            # 片名 / 集号 / 景别 / 时长这类排版标记不是可见剧情。
            continue
        if current is None:
            current = {"line": 1, "title": "未标注场景", "duration": None, "events": []}

        # Duration annotations may also be attached to an action or spoken line.
        # Keep the original scene heading intact, but remove the annotation from
        # the evidence excerpt so it does not count as dialogue content.
        content_line = _DURATION_RE.sub("", line).strip()

        dialogue = _is_dialogue(content_line)
        if dialogue:
            speaker, spoken = dialogue
            chars = _dialogue_chars(spoken)
            spoken_duration = max(0.2, chars / 5.0) if chars else 0.2
            duration = spoken_duration
            if marker_duration is not None:
                duration = marker_duration
            # Screenplays often put a visible beat immediately before an inline
            # colon (``林夏把协议拍在桌上：签字。``). Keep that beat as an
            # action event and recover the character name for the spoken event.
            inline_action = _INLINE_ACTION_RE.search(speaker)
            if inline_action:
                action_text = speaker
                action_duration = min(3.0, max(1.5, len(action_text) / 10.0))
                current["events"].append(
                    _event(
                        "action",
                        line_number,
                        action_text,
                        action_duration,
                    )
                )
                name = speaker[: inline_action.start()].strip()
                speaker = name or speaker
            current["events"].append(
                _event(
                    "dialogue",
                    line_number,
                    spoken,
                    duration,
                    speaker=speaker,
                    explicit_duration=marker_duration,
                    spoken_duration=spoken_duration,
                )
            )
        elif _SOUND_RE.search(content_line):
            current["events"].append(
                _event(
                    "sound",
                    line_number,
                    content_line,
                    marker_duration if marker_duration is not None else 1.5,
                    explicit_duration=marker_duration,
                )
            )
        else:
            # Scene headings are handled above; every remaining line is a visible
            # action unless it is an empty formatting line.
            current["events"].append(
                _event(
                    "action",
                    line_number,
                    content_line,
                    marker_duration if marker_duration is not None else 1.5,
                    explicit_duration=marker_duration,
                )
            )
    finish_scene()

    timeline: List[dict] = []
    cursor = 0.0
    for scene in scenes:
        events = scene["events"]
        estimated_content = sum(float(item["duration"]) for item in events)
        assigned_duration = scene["duration"]
        scene_duration = assigned_duration
        if scene_duration is None:
            scene_duration = max(estimated_content, 1.5 if events else 0.0)
        scene_duration = max(float(scene_duration), 0.0)

        scene_item = _event(
            "scene",
            scene["line"],
            scene["title"],
            scene_duration,
            explicit_duration=scene["duration"],
        )
        scene_item["start"] = round(cursor, 2)
        scene_item["end"] = round(cursor + scene_duration, 2)
        scene_item["time_range"] = [scene_item["start"], scene_item["end"]]
        timeline.append(scene_item)

        local_cursor = cursor
        # If a heading gives a fixed duration, scale children only for placement.
        # Unmarked action/sound events have a physical 1.5-second floor; if the
        # container is shorter, retain that floor and let the analyzer report the
        # container conflict instead of emitting impossible timeline timings.
        scale = (
            scene_duration / estimated_content
            if assigned_duration is not None and estimated_content > scene_duration > 0
            else 1.0
        )
        placed_durations: List[float] = []
        for item in events:
            placed = dict(item)
            if item.get("explicit_duration") is not None:
                # A child marker is authoritative and must never be compressed
                # by the parent scene marker.
                placed_duration = float(item["explicit_duration"])
            else:
                placed_duration = float(item["duration"]) * scale
            if (
                item.get("type") in {"action", "sound"}
                and item.get("explicit_duration") is None
            ):
                placed_duration = max(1.5, placed_duration)
            placed["duration"] = round(placed_duration, 2)
            placed["start"] = round(local_cursor, 2)
            placed["end"] = round(local_cursor + placed_duration, 2)
            placed["time_range"] = [placed["start"], placed["end"]]
            timeline.append(placed)
            local_cursor += placed_duration
            placed_durations.append(placed_duration)
        # The physical timeline cannot end before its executable child events.
        # Preserve the marker as explicit_duration on the scene event while
        # extending the actual scene range when necessary.
        physical_duration = max(scene_duration, sum(placed_durations))
        if physical_duration > scene_duration:
            scene_item["duration"] = round(physical_duration, 2)
            scene_item["end"] = round(cursor + physical_duration, 2)
            scene_item["time_range"] = [scene_item["start"], scene_item["end"]]
        cursor += physical_duration

    return timeline, scenes, round(cursor, 2)


def _content_events(timeline: List[dict]) -> List[dict]:
    return [item for item in timeline if item.get("type") != "scene"]


def _event_range(item: Optional[dict]) -> Optional[List[float]]:
    if not item:
        return None
    return [float(item.get("start", 0.0)), float(item.get("end", 0.0))]


def _is_generic_narration(item: dict) -> bool:
    """Return true for meta narration that contains no story event."""

    text = item.get("text", "")
    speaker = str(item.get("speaker") or "")
    narrator = bool(_NARRATOR_SPEAKER_RE.search(speaker))

    # Evidence relationships take precedence over vocabulary.  A story title or
    # prop can contain words such as "故事" without turning a named actor's
    # observable action into meta narration.
    if _ACTOR_ACTION_RE.search(text) or _has_specific_reveal(item):
        return False

    # A sentence that describes itself as a story/plot/suspense is meta content
    # regardless of whether the screenplay assigns it to a narrator alias.
    if _GENERIC_STORY_FRAME_RE.search(text):
        return True

    # Unlabelled lines and narrator aliases still need an actual participant or
    # event relation; teaser copy and standalone surprise conjunctions are not
    # evidence for opening, payoff, or cliffhanger gates.
    return bool(
        (narrator or not speaker)
        and (
            _GENERIC_TEASER_RE.search(text)
            or _GENERIC_SURPRISE_ONLY_RE.fullmatch(text)
        )
    )


def _has_specific_reveal(item: dict) -> bool:
    """Return true for a concrete reveal bound to story participants or facts."""

    return bool(_SPECIFIC_REVEAL_RE.search(item.get("text", "")))


def _has_payoff_relation(item: dict) -> bool:
    """Return true when text expresses a concrete reveal or outcome relation."""

    text = item.get("text", "")
    return bool(_has_specific_reveal(item) or _PAYOFF_RE.search(text))


def _required_beats(
    events: List[dict],
    *,
    opening: Optional[dict],
    estimated_duration: float,
) -> List[dict]:
    """Emit the analyzer-owned identities the storyboard gate must map.

    The storyboard service must never infer narrative roles from an event's
    position.  Keep every observable event mandatory, then attach roles only
    when the very same predicates used by this analyzer establish them.
    """
    final_window_start = max(0.0, estimated_duration - 10.0)
    beats: List[dict] = []
    for index, item in enumerate(events):
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        roles: list[str] = []
        if item is opening:
            # The opening predicate is also this service's concrete conflict /
            # threat predicate; retaining both labels keeps the downstream
            # timing rule evidence-backed instead of position-derived.
            roles.extend(("opening", "conflict"))
        if not _is_generic_narration(item) and _has_payoff_relation(item):
            roles.append("payoff")
        if (
            float(item.get("end", 0.0)) > final_window_start
            and not _is_generic_narration(item)
            and (_CLIFFHANGER_RE.search(text) or _has_specific_reveal(item))
        ):
            roles.append("cliffhanger")
        kind = str(item.get("kind") or item.get("type") or "required")
        beats.append(
            {
                "id": f"{item.get('line')}:{kind}:{index}",
                "event_index": index,
                "kind": kind,
                "line": item.get("line"),
                "start": item.get("start"),
                "end": item.get("end"),
                "time_range": list(item.get("time_range") or []),
                "evidence": [text],
                "roles": roles,
                "required": True,
            }
        )
    return beats


def _opening_finding(events: List[dict]) -> Tuple[Optional[dict], Optional[dict]]:
    for item in events:
        text = item.get("text", "")
        speaker = item.get("speaker", "")
        # Generic narrator teasers are not unanswered story questions. A
        # concrete narrator question (or any visible narrator action) may still
        # qualify through the normal event patterns.
        if not _is_generic_narration(item) and (
            _OPENING_EVENT_RE.search(text) or _has_specific_reveal(item)
        ):
            return item, None
    first = events[0] if events else None
    return None, _finding(
        "opening_hook_missing",
        "blocker",
        "opening_hook",
        "开场缺少可观察的冲突、威胁、反常行动或未解问题",
        line=first.get("line") if first else None,
        time_range=_event_range(first),
        evidence=[first.get("text", "") if first else "（剧本没有可分析的正文事件）"],
        repair="在前15秒加入可见行动、威胁、矛盾、揭示、决定或未解问题",
    )


def _continuity_findings(previous_summary: Optional[dict], events: List[dict]) -> List[dict]:
    if not isinstance(previous_summary, dict):
        return []
    changes = previous_summary.get("relationships_changed") or []
    if isinstance(changes, str):
        changes = [changes]
    old = " ".join(str(item) for item in changes)
    if not old:
        return []
    current = " ".join(str(item.get("text", "")) for item in events)
    # The most important reset is a relationship explicitly ended in the prior
    # episode becoming affectionate without a bridge or reconciliation beat.
    ended = bool(re.search(r"(?:决裂|分手|断绝|反目|敌对|识破)", old))
    affectionate = bool(re.search(r"(?:拥抱|相爱|亲吻|亲密|爱着|甜蜜|笑着拥抱)", current))
    if ended and affectionate:
        item = next((item for item in events if re.search(r"(?:拥抱|相爱|亲吻|亲密|爱着|甜蜜)", item.get("text", ""))), None)
        return [
            _finding(
                "continuity_reset",
                "blocker",
                "continuity",
                "本集人物关系与上一集结构化摘要冲突",
                line=item.get("line") if item else None,
                time_range=_event_range(item),
                evidence=[old, item.get("text", "") if item else current],
                repair="补充关系修复或转变的可见因果，不要无铺垫地重置关系",
            )
        ]
    return []


def _compliance_findings(
    compliance: dict, *, events: Optional[List[dict]] = None
) -> Tuple[List[dict], List[dict]]:
    blockers: List[dict] = []
    warnings: List[dict] = []
    events = events or []

    def context_for(values: Iterable[str], line: Optional[int] = None) -> Tuple[Optional[int], Optional[List[float]]]:
        for event in events:
            if any(value and str(value) in event.get("text", "") for value in values):
                return event.get("line"), _event_range(event)
        if line is not None:
            matching = next((event for event in events if event.get("line") == line), None)
            return line, _event_range(matching)
        return None, None

    sensitive = compliance.get("sensitive_words", {})
    for level, code, severity, message in (
        ("p0_red_line", "compliance_p0", "blocker", "命中 P0 合规红线"),
        ("p1_high_risk", "compliance_p1", "blocker", "命中 P1 合规高风险内容"),
        ("p2_low_risk", "compliance_p2", "warning", "命中 P2 合规低风险内容"),
    ):
        hits = sensitive.get(level) or []
        if not hits:
            continue
        finding_line, finding_range = context_for([str(hit) for hit in hits])
        finding = _finding(
            code,
            severity,
            "compliance",
            message,
            line=finding_line,
            time_range=finding_range,
            evidence=["、".join(str(hit) for hit in hits)],
            repair="按合规检查结果修改或删除风险内容",
        )
        (blockers if severity == "blocker" else warnings).append(finding)
    for issue in compliance.get("dialogue_issues", []) or []:
        issue_line = issue.get("line")
        finding_line, finding_range = context_for(
            [str(issue.get("content") or ""), str(issue.get("issue") or "")],
            line=issue_line,
        )
        finding = _finding(
            "compliance_dialogue_issue",
            "blocker" if issue.get("severity") == "P1" else "warning",
            "compliance",
            str(issue.get("issue") or "台词存在合规问题"),
            line=finding_line,
            time_range=finding_range,
            evidence=[str(issue.get("content") or issue.get("issue") or "")],
            repair="修改不合规台词并重新检查",
        )
        (blockers if finding["severity"] == "blocker" else warnings).append(finding)
    return blockers, warnings


def _score_dimensions(blockers: List[dict], warnings: List[dict]) -> Dict[str, dict]:
    dimensions = {
        "opening_hook": 100,
        "pace": 100,
        "conflict_payoff": 100,
        "dialogue": 100,
        "continuity": 100,
        "producibility": 100,
    }
    evidence: Dict[str, List[str]] = {key: [] for key in dimensions}
    penalties = {"blocker": 30, "warning": 10}
    for item in blockers + warnings:
        dimension = item.get("dimension")
        if dimension not in dimensions:
            continue
        dimensions[dimension] = max(0, dimensions[dimension] - penalties.get(item.get("severity"), 10))
        evidence[dimension].extend(item.get("evidence") or [])
    return {
        key: {"score": value, "evidence": evidence[key][:4]}
        for key, value in dimensions.items()
    }


def analyze_episode_script(
    script: str, *, previous_summary: Optional[dict] = None
) -> Dict[str, Any]:
    """Return deterministic timeline, scores, findings, and script identity."""

    timeline, scenes, estimated_duration = _parse_script(script or "")
    events = _content_events(timeline)
    blockers: List[dict] = []
    warnings: List[dict] = []

    opening, missing_opening = _opening_finding(events)
    if missing_opening:
        blockers.append(missing_opening)
        # When the opening beat lasts beyond the deadline without any observable
        # opposition, record the lateness separately so repair tooling can move
        # the first conflict forward rather than merely adding keywords.
        if estimated_duration > OPENING_CONFLICT_DEADLINE_SECONDS:
            blockers.append(
                _finding(
                    "opening_conflict_late",
                    "blocker",
                    "opening_hook",
                    "前15秒内没有出现核心冲突或可观察推进",
                    line=events[0].get("line") if events else None,
                    time_range=[0.0, OPENING_CONFLICT_DEADLINE_SECONDS],
                    evidence=[events[0].get("text", "") if events else "（无开场事件）"],
                    repair="把核心冲突或可观察的威胁前移到前15秒",
                )
            )
    elif opening and float(opening.get("start", 0.0)) > OPENING_CONFLICT_DEADLINE_SECONDS:
        blockers.append(
            _finding(
                "opening_conflict_late",
                "blocker",
                "opening_hook",
                "核心冲突在开场15秒后才出现",
                line=opening.get("line"),
                time_range=_event_range(opening),
                evidence=[opening.get("text", "")],
                repair="把冲突、威胁或未解问题前移到前15秒",
            )
        )

    dialogue_events = [item for item in events if item.get("type") == "dialogue"]
    for item in dialogue_events:
        chars = _dialogue_chars(item.get("text", ""))
        deliberate = bool(re.search(r"(?:独白|长篇独白|旁白)", item.get("speaker", "")))
        if chars > MAX_DIALOGUE_CHARS and not deliberate:
            blockers.append(
                _finding(
                    "dialogue_line_too_long",
                    "blocker",
                    "dialogue",
                    "单句台词超过18个汉字，难以自然演绎",
                    line=item.get("line"),
                    time_range=_event_range(item),
                    evidence=[item.get("text", "")],
                    repair="拆成短句，并用反应或动作镜头承接",
                )
            )

    # An explicit scene marker is an assigned container duration. Compare the
    # uncompressed speech estimate (and explicitly timed child actions) against
    # it before timeline placement scales children to fit. This prevents a
    # short marker from hiding an unspeakable scene.
    for scene in scenes:
        if scene.get("duration") is None:
            continue
        speech = sum(
            max(
                float(item.get("spoken_duration", item.get("duration", 0.0))),
                float(item.get("explicit_duration", 0.0) or 0.0),
            )
            for item in scene.get("events", [])
            if item.get("type") == "dialogue"
        )
        executable_children = sum(
            max(
                1.5,
                float(item.get("duration", 0.0)),
            )
            for item in scene.get("events", [])
            if item.get("type") in {"action", "sound"}
            and item.get("explicit_duration") is None
        )
        explicitly_timed_actions = sum(
            float(item.get("duration", 0.0))
            for item in scene.get("events", [])
            if item.get("type") in {"action", "sound"}
            and item.get("explicit_duration") is not None
        )
        required_duration = speech + executable_children + explicitly_timed_actions
        if required_duration <= float(scene["duration"]) + 0.01:
            continue
        first = next(
            (item for item in scene["events"] if item.get("type") == "dialogue"),
            None,
        )
        blockers.append(
            _finding(
                "dialogue_overload" if speech > float(scene["duration"]) + 0.01 else "scene_duration_overload",
                "blocker",
                "dialogue" if speech > float(scene["duration"]) + 0.01 else "producibility",
                "场景标注时长不足以容纳未压缩台词和动作",
                line=first.get("line") if first else scene.get("line"),
                time_range=_event_range(
                    next(
                        (
                            event
                            for event in timeline
                            if event.get("type") == "scene"
                            and event.get("line") == scene.get("line")
                        ),
                        None,
                    )
                ),
                evidence=[
                    scene.get("title", ""),
                    first.get("text", "") if first else "（仅动作/音效超载）",
                ],
                repair="缩短台词或增加场景时长，并保留可见反应动作",
            )
        )

    # An explicit line marker is an assigned speaking duration. Compare it to
    # the five-Chinese-characters-per-second estimate as well.
    for item in dialogue_events:
        marker_duration = item.get("explicit_duration")
        spoken_duration = item.get("spoken_duration")
        if marker_duration is not None and spoken_duration is not None and marker_duration + 0.01 < spoken_duration:
            blockers.append(
                _finding(
                    "dialogue_overload",
                    "blocker",
                    "dialogue",
                    "台词标注时长不足以容纳自然语速",
                    line=item.get("line"),
                    time_range=_event_range(item),
                    evidence=[item.get("text", "")],
                    repair="缩短台词或增加台词时长，并保留可见反应动作",
                )
            )

    exposition_run: List[dict] = []
    for item in events:
        if item.get("type") == "dialogue" and _EXPOSITION_RE.search(item.get("text", "")):
            exposition_run.append(item)
        else:
            if len(exposition_run) >= 2:
                first, last = exposition_run[0], exposition_run[-1]
                blockers.append(
                    _finding(
                        "exposition_cluster",
                        "blocker",
                        "dialogue",
                        "连续台词集中解释背景，缺少行动或反应",
                        line=first.get("line"),
                        time_range=[first.get("start", 0.0), last.get("end", 0.0)],
                        evidence=[item.get("text", "") for item in exposition_run[:3]],
                        repair="把背景信息拆入行动、冲突和角色反应中",
                    )
                )
            exposition_run = []
    if len(exposition_run) >= 2:
        first, last = exposition_run[0], exposition_run[-1]
        blockers.append(
            _finding(
                "exposition_cluster",
                "blocker",
                "dialogue",
                "连续台词集中解释背景，缺少行动或反应",
                line=first.get("line"),
                time_range=[first.get("start", 0.0), last.get("end", 0.0)],
                evidence=[item.get("text", "") for item in exposition_run[:3]],
                repair="把背景信息拆入行动、冲突和角色反应中",
            )
        )

    meaningful = [item for item in events if _MEANINGFUL_RE.search(item.get("text", ""))]
    for previous, current in zip(meaningful, meaningful[1:]):
        gap = float(current.get("start", 0.0)) - float(previous.get("end", 0.0))
        if gap > MAX_PACE_GAP_SECONDS:
            warnings.append(
                _finding(
                    "pace_gap",
                    "warning",
                    "pace",
                    "连续可观察推进之间存在超过25秒的节奏空档",
                    line=current.get("line"),
                    time_range=[previous.get("end", 0.0), current.get("start", 0.0)],
                    evidence=[previous.get("text", ""), current.get("text", "")],
                    repair="在空档加入行动、关系变化、揭示或情绪推进",
                )
            )
    if meaningful:
        edge_gaps = (
            (0.0, float(meaningful[0].get("start", 0.0)), meaningful[0]),
            (float(meaningful[-1].get("end", 0.0)), estimated_duration, meaningful[-1]),
        )
        for gap_start, gap_end, evidence_event in edge_gaps:
            if gap_end - gap_start > MAX_PACE_GAP_SECONDS:
                warnings.append(
                    _finding(
                        "pace_gap",
                        "warning",
                        "pace",
                        "连续可观察推进之间存在超过25秒的节奏空档",
                        line=evidence_event.get("line"),
                        time_range=[gap_start, gap_end],
                        evidence=[evidence_event.get("text", "")],
                        repair="在空档加入行动、关系变化、揭示或情绪推进",
                    )
                )
    elif estimated_duration > MAX_PACE_GAP_SECONDS:
        warnings.append(
            _finding(
                "pace_gap",
                "warning",
                "pace",
                "整集没有可识别的故事或情绪推进",
                time_range=[0.0, estimated_duration],
                evidence=["（未检测到可观察推进事件）"],
                repair="每15至25秒加入行动、关系变化、揭示或情绪推进",
            )
        )

    if not any(
        not _is_generic_narration(item) and _has_payoff_relation(item)
        for item in events
    ):
        blockers.append(
            _finding(
                "payoff_missing",
                "blocker",
                "conflict_payoff",
                "缺少可识别的反转、兑现或决定后果",
                line=events[-1].get("line") if events else None,
                time_range=_event_range(events[-1]) if events else None,
                evidence=[events[-1].get("text", "") if events else "（无结尾事件）"],
                repair="让冲突产生至少一个兑现、反转或决定后果",
            )
        )

    final_window_start = max(0.0, estimated_duration - 10.0)
    ending_events = [
        item
        for item in events
        if float(item.get("end", 0.0)) > final_window_start
        and float(item.get("start", 0.0)) < estimated_duration
    ]
    final_event = events[-1] if events else None
    has_ending_evidence = any(
        not _is_generic_narration(item)
        and (
            _CLIFFHANGER_RE.search(item.get("text", ""))
            or _has_specific_reveal(item)
        )
        for item in ending_events
    )
    if not has_ending_evidence:
        blockers.append(
            _finding(
                "cliffhanger_missing",
                "blocker",
                "conflict_payoff",
                "结尾缺少新的问题、决定、危险、揭示或被打断的行动",
                line=final_event.get("line") if final_event else None,
                time_range=[final_window_start, estimated_duration],
                evidence=(
                    [item.get("text", "") for item in ending_events[-3:]]
                    if ending_events
                    else ["（结尾10秒没有可分析事件）"]
                ),
                repair="以未解决的问题、危险、揭示或被打断的行动收尾",
            )
        )

    blockers.extend(_continuity_findings(previous_summary, events))

    locations = [scene.get("title", "") for scene in scenes]
    unique_locations = {re.sub(r"[【（(].*?[】）)]", "", title).strip() for title in locations}
    crowd = any(_CROWD_RE.search(item.get("text", "")) for item in events)
    costume_or_prop_churn = sum(
        1
        for item in events
        if re.search(r"(?:换装|换衣|更衣|服装|礼服|制服|道具|拿出|掏出)", item.get("text", ""))
    ) >= 2
    if len(unique_locations) > 8 or (crowd and len(unique_locations) >= 3) or costume_or_prop_churn:
        item = scenes[min(len(scenes) - 1, 8)] if scenes else None
        blockers.append(
            _finding(
                "production_complexity",
                "blocker",
                "producibility",
                "场景或群众调度复杂度超出短剧单集可控范围",
                line=item.get("line") if item else None,
                evidence=["场景数：%d，独立地点：%d" % (len(scenes), len(unique_locations))],
                repair="合并地点、减少群众和服化道切换，保持制作规模可控",
            )
        )

    compliance = run_full_compliance_check(script or "")
    compliance_blockers, compliance_warnings = _compliance_findings(
        compliance, events=events
    )
    blockers.extend(compliance_blockers)
    warnings.extend(compliance_warnings)

    scores = _score_dimensions(blockers, warnings)
    fingerprint = script_fingerprint(script or "")
    return {
        "schema_version": DETERMINISTIC_SCHEMA_VERSION,
        "scores": scores,
        "blockers": blockers,
        "warnings": warnings,
        "timeline": timeline,
        "required_beats": _required_beats(
            events, opening=opening, estimated_duration=estimated_duration
        ),
        "estimated_duration": estimated_duration,
        "fingerprint": fingerprint,
        "compliance": compliance,
    }
