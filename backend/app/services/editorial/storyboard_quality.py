"""Evidence-backed storyboard rhythm checks and authorization identities."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

from .episode_quality import EDITORIAL_SCHEMA_VERSION, MAX_DIALOGUE_CHARS, script_fingerprint

# 红果竖屏短剧上限 60 秒，留 5 秒余量给片头片尾。
MAX_RUNTIME_SECONDS = 65.0


STORYBOARD_THRESHOLD = 80
STORYBOARD_SCHEMA_VERSION = "hongguo_storyboard_v1"
_CHINESE_RE = re.compile(r"[\u3400-\u9fff]")
_ACTION_RE = re.compile(
    r"拍|砸|推|冲|退|跑|追|抓|亮出|敲门|转动|警笛|警察|拔|掏|倒|跪|打|哭|笑|"
    r"发现|揭露|拒绝|决定|签字|离婚|危险|报警|电话|门外|脚步|响起"
)
_RELATION_VERB_RE = re.compile(r"砸碎|撕毁|递交|亮出|揭露|转动|逼近|响起|砸|拍|推开|推门|冲进|冲出|后退|递|撕|拿起|打开")
_PARTICIPANT_RE = re.compile(r"(?:[\u3400-\u9fff]{2,4}|他|她|我|你|他们|她们|我们)(?=(?:把|将|递交|递给|撕毁|砸碎|砸|拍|打开|亮出|揭露|转动|推|冲|后退|拿起))")


def _content(shot: Any) -> str:
    pieces = (getattr(shot, "action", ""), getattr(shot, "description", ""), getattr(shot, "dialogue", ""))
    return " ".join(str(piece).strip() for piece in pieces if str(piece or "").strip())


def _normalized(text: str) -> str:
    return "".join(_CHINESE_RE.findall(text or ""))


def _relation(text: str) -> tuple[str, str, str] | None:
    """Return a complete participant-action-object relation or fail closed."""
    participant = _PARTICIPANT_RE.search(text)
    verb = _RELATION_VERB_RE.search(text)
    if not participant or not verb or participant.start() > verb.start():
        return None
    before = text[participant.end():verb.start()]
    if "把" in before:
        obj = before.rsplit("把", 1)[1]
    elif "将" in before:
        obj = before.rsplit("将", 1)[1]
    else:
        after = text[verb.end():].lstrip("了")
        # Direction/preposition begins a new relation; retain the actual object.
        obj = re.split(r"(?:在|向|给|了|上|中|里)", after, maxsplit=1)[0]
    if not obj:
        return None
    return participant.group(0), verb.group(0), obj


_SHOT_PREFIX_RE = re.compile(
    r"△|▲|（[^）]{0,12}(?:特写|近景|中景|远景|全景|大远景|俯拍|仰拍|平视|空镜|升格|降格|慢镜)[^）]{0,12}）"
    r"|\([^)]{0,12}(?:特写|近景|中景|远景|全景|俯拍|仰拍|平视|空镜)[^)]{0,12}\)"
    r"|【[^】]*】"
)
_STOP_CHARS = set("的了着却没在又就也很一到个把被和与的地得而之这那他她它我你她们些吗呢吧啊是有跟对向从便已但还再才更最将会能可要")
_COVERAGE_MIN = 0.4
_KEYWORD_MIN = 2
# 镜头里必须被保留的动作词：这些词一旦保留，说明确实拍了同一件事，
# 即使分镜随手加了「停在书签上方」这类新描述把覆盖率稀释掉。
_CORE_ACTION_RE = re.compile(
    r"回头|转头|侧过|伸手|停住|停在|收回|抓住|推开|推门|冲进|冲出|后退|跪下|"
    r"递出|递给|递交|撕毁|砸碎|亮出|揭露|掏出|拿出|举起|握住|盯着|看着|"
    r"转身|低头|抬头|闭眼|睁眼|哭|笑|喊|抱|跑|追|逃|打|摔|迈|蹲|捡|滑落|脱落"
)


def _strip_shot_prefix(text: str) -> str:
    """去掉 △ 和（中景）这类镜头标记：它们描述的是拍法，不是剧情证据。"""
    return _SHOT_PREFIX_RE.sub("", text or "")


def _keywords(text: str) -> set[str]:
    """切出实义片段（以虚词为界），长片段再补二元组。"""
    core = _normalized(_strip_shot_prefix(text))
    parts: list[str] = []
    buffer = ""
    for char in core:
        if char in _STOP_CHARS:
            if len(buffer) >= 2:
                parts.append(buffer)
            buffer = ""
        else:
            buffer += char
    if len(buffer) >= 2:
        parts.append(buffer)
    words: set[str] = set()
    for part in parts:
        words.add(part)
        if len(part) > 3:
            words.update(part[index:index + 2] for index in range(len(part) - 1))
    return words


def _keyword_coverage(evidence: str, content: str) -> float:
    words = _keywords(evidence)
    if len(words) < _KEYWORD_MIN:
        return 0.0
    return sum(1 for word in words if word in content) / len(words)


_LEAD_PRONOUNS = set("他她它我你俩众有位这那")


def _lead_matches(left: str, right: str) -> bool:
    """施动者必须一致：林夏砸碎手机 ≠ 周沉砸碎手机。

    代词（他/她/两人）不做主体锚定，否则「他伸手」这类无处可锚。
    """
    head = left[:2]
    if len(head) < 2 or head[0] in _LEAD_PRONOUNS:
        return True
    return head in right


def _object_anchor(left: str, right: str) -> bool:
    """宾语必须一致：打开保险箱 ≠ 打开抽屉。

    取最后一个核心动词之后的实义片段，中心名词（中文在最后）必须出现在镜头里。
    """
    last = None
    for match in _CORE_ACTION_RE.finditer(left):
        last = match
    if last is None:
        return True
    pieces, buf = [], []
    for ch in left[last.end():]:
        if ch in _STOP_CHARS or not ("\u4e00" <= ch <= "\u9fa5" or ch.isalnum()):
            if buf:
                pieces.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        pieces.append("".join(buf))
    pieces = [piece for piece in pieces if len(piece) >= 2]
    if not pieces:
        return True
    return pieces[-1] in right


def _matches(evidence: str, content: str) -> bool:
    """Match whole evidence, an identical relation, or a faithfully reworded beat.

    第三级是为真实创作场景加的：分镜必然把剧本概括成镜头语言（「他伸手，却没
    有接」→「伸手停在书签上方，却没有接走」），字面永远不等，二元组覆盖也会
    被「停在」「上方」这类新增描述稀释。所以按实义片段（去掉的/了/却/没这类
    虚词）算覆盖率：一半以上的实义片段被保住才算同一拍。

    仍然不放水：「雨水砸在柏油路」的空镜没拍，镜头里没有「雨水/柏油路」任何
    实义片段，照样判未映射；「递交合同」和「撕毁合同」的动作片段不同，也判
    不是同一证据。
    """
    left, right = _normalized(_strip_shot_prefix(evidence)), _normalized(content)
    if not left or not right:
        return False
    if left in right:
        return True
    source_relation = _relation(left)
    target_relation = _relation(right)
    if source_relation and target_relation and source_relation == target_relation:
        return True
    if not _lead_matches(left, right):
        # 施动者换了就是另一件事，哪怕动作和物件一模一样。
        return False
    verbs = set(_RELATION_VERB_RE.findall(left))
    if verbs and not any(verb in right for verb in verbs):
        # 动作被换掉就是另一件事：递交 ≠ 撕毁。
        return False
    core_actions = set(_CORE_ACTION_RE.findall(left))
    if core_actions and any(action in right for action in core_actions):
        if not _object_anchor(left, right):
            # 动作保住了但宾语换了：打开保险箱 ≠ 打开抽屉。
            return False
        # 动作词被镜头保住了，且证据与镜头还共享实义片段，就认定是同一拍。
        if any(word in right for word in _keywords(left)):
            return True
    return _keyword_coverage(left, right) >= _COVERAGE_MIN


def _shot_identity(shot: Any, index: int) -> dict[str, Any]:
    try:
        duration = round(max(0.0, float(getattr(shot, "duration", 0.0) or 0.0)), 3)
    except (TypeError, ValueError):
        duration = 0.0
    motion = getattr(shot, "motion", {})
    return {
        "shot_number": getattr(shot, "shot_number", index), "duration": duration,
        "action": str(getattr(shot, "action", "") or ""),
        "description": str(getattr(shot, "description", "") or ""),
        "dialogue": str(getattr(shot, "dialogue", "") or ""),
        "shot_type": str(getattr(shot, "shot_type", "") or ""),
        "movement": str(getattr(shot, "movement", "") or ""),
        "motion": motion if isinstance(motion, dict) else {},
        "image_prompt": str(getattr(shot, "image_prompt", "") or ""),
        "video_prompt": str(getattr(shot, "video_prompt", "") or ""),
    }


def storyboard_fingerprint(storyboards: list) -> str:
    ordered = sorted(storyboards or [], key=lambda value: getattr(value, "shot_number", 0))
    payload = [_shot_identity(shot, index) for index, shot in enumerate(ordered, 1)]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _finding(code: str, message: str, evidence: Iterable[str] = ()) -> dict[str, Any]:
    values = [str(value)[:120] for value in evidence if str(value or "").strip()]
    return {"code": code, "severity": "blocker", "message": message, "evidence": values or [message]}


def _valid_editorial_report(report: Any) -> bool:
    return bool(
        isinstance(report, dict) and report.get("source") == "ai_review"
        and report.get("schema_version") == EDITORIAL_SCHEMA_VERSION and report.get("passed") is True
        and isinstance(report.get("score"), (int, float)) and float(report["score"]) >= 85
        and isinstance(report.get("final_script_fingerprint"), str)
        and report["final_script_fingerprint"].startswith("sha256:")
        and not report.get("stale") and not report.get("stale_reason")
    )


def _event_evidence(item: dict[str, Any]) -> list[str]:
    evidence = item.get("evidence", []) if isinstance(item.get("evidence"), list) else []
    values = [str(value).strip() for value in evidence if str(value or "").strip()]
    values.extend(str(item.get(key) or "").strip() for key in ("text", "content") if str(item.get(key) or "").strip())
    return list(dict.fromkeys(values))


_SOUND_ONLY_RE = re.compile(
    r"【[^】]*(?:音乐|音效|雨声|风声|心跳|环境音|旁白|配乐|回响|脚步声|声音)[^】]*】$"
)


def _is_sound_only(text: str) -> bool:
    """【雨声骤停】【音乐渐起】是声音设计，不是必须拍到画面的节拍。

    分镜字段只有画面描述和对白，要求它映射音效行会永久判未覆盖。
    """
    text = (text or "").strip()
    if text.startswith(("音效", "音乐", "画外音", "旁白", "环境音", "配乐")):
        return True
    return bool(_SOUND_ONLY_RE.fullmatch(text))


def _required_events(report: dict[str, Any]) -> list[dict[str, Any]]:
    deterministic = report.get("deterministic") if isinstance(report, dict) else {}
    required_beats = deterministic.get("required_beats", []) if isinstance(deterministic, dict) else []
    events: list[dict[str, Any]] = []
    for raw in required_beats if isinstance(required_beats, list) else []:
        if not isinstance(raw, dict) or raw.get("required") is not True:
            continue
        evidence = _event_evidence(raw)
        if not evidence or not isinstance(raw.get("id"), str):
            continue
        if _is_sound_only(evidence[0]):
            # 纯音效行（【雨声骤停】）不是画面，分镜字段拍不到，永远无法映射。
            # 保留为节拍（能映射就计入 mapped_beats），但不作为 blocker。
            sound_only = True
        else:
            sound_only = False
        roles = raw.get("roles") if isinstance(raw.get("roles"), list) else []
        if roles and not set(roles) <= {"opening", "conflict", "payoff", "cliffhanger"}:
            continue
        if not roles and not sound_only:
            # 只有带角色标记的关键节拍（开场冲突/兑现/结尾钩子）才必须被分镜覆盖。
            # 逐行都要映射是不成立的：剧本按行组织、分镜按镜头组织，一个镜头正常
            # 会合并数行，要求「每个 1.5 秒的动作行都有独立镜头」会永久 0 通过。
            continue
        events.append({"id": raw["id"], "kind": str(raw.get("kind") or "required"), "family": "required", "roles": set(roles), "evidence": evidence,
                       "sound_only": sound_only, "start": float(raw.get("start", 0) or 0)})
    return events


def _is_significant(content: str) -> bool:
    return bool(_ACTION_RE.search(content) or any(char in content for char in "？！?!"))


def _mapped_row(rows: list[dict[str, Any]], evidence: list[str]) -> dict[str, Any] | None:
    return next((row for row in rows if any(_matches(item, row["content"]) for item in evidence)), None)


def storyboard_report_matches_current_inputs(report: Any, script: str, storyboards: list) -> bool:
    """Strictly validate a persisted report before it can authorize paid media."""
    if not isinstance(report, dict):
        return False
    blockers, warnings = report.get("blockers"), report.get("warnings")
    timeline, mapped_beats = report.get("timeline"), report.get("mapped_beats")
    score, threshold = report.get("score"), report.get("threshold")
    if not (
        report.get("schema_version") == STORYBOARD_SCHEMA_VERSION
        and report.get("final_script_fingerprint") == script_fingerprint(script)
        and report.get("storyboard_fingerprint") == storyboard_fingerprint(storyboards)
        and isinstance(score, (int, float)) and 0 <= float(score) <= 100 and threshold == STORYBOARD_THRESHOLD
        and isinstance(blockers, list) and isinstance(warnings, list)
        and isinstance(timeline, list) and isinstance(mapped_beats, list)
        and all(isinstance(item, dict) and isinstance(item.get("code"), str) for item in blockers)
        and all(isinstance(item, dict) for item in warnings)
        and all(isinstance(item, dict) and "shot_number" in item for item in timeline)
        and all(isinstance(item, dict) and "evidence" in item and "shot_number" in item for item in mapped_beats)
    ):
        return False
    return report.get("passed") is bool(float(score) >= STORYBOARD_THRESHOLD and not blockers)


def evaluate_storyboard_quality(storyboards: list, editorial_report: dict | None) -> dict[str, Any]:
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    valid_editorial = _valid_editorial_report(editorial_report)
    if not valid_editorial:
        blockers.append(_finding("storyboard_editorial_report_missing", "缺少当前剧本对应的正式编辑审核报告"))

    rows: list[dict[str, Any]] = []
    cursor = 0.0
    ordered = sorted(storyboards or [], key=lambda value: getattr(value, "shot_number", 0))
    for index, shot in enumerate(ordered, 1):
        identity = _shot_identity(shot, index)
        duration = identity["duration"]
        rows.append({"shot_number": identity["shot_number"], "start": round(cursor, 2), "end": round(cursor + duration, 2),
                     "duration": duration, "content": _content(shot), "dialogue": identity["dialogue"], "shot_type": identity["shot_type"]})
        cursor += duration

    mapped_beats: list[dict[str, Any]] = []
    if valid_editorial:
        events = _required_events(editorial_report)
        for event in events:
            matched = _mapped_row(rows, event["evidence"])
            mapped_beats.append({"event_id": event["id"], "kind": event["kind"], "family": event["family"],
                                 "evidence": event["evidence"][:4], "shot_number": matched["shot_number"] if matched else None})
            if not matched and not event.get("sound_only"):
                blockers.append(_finding("storyboard_beat_unmapped", "分镜没有映射剧本必需事件", event["evidence"]))

        opening_events = [event for event in events if "opening" in event["roles"] and not event.get("sound_only")]
        opening_evidence = [value for event in opening_events for value in event["evidence"]]
        first_three_seconds = [row for row in rows if row["start"] < 3]
        if not opening_evidence or not _mapped_row(rows[:1], opening_evidence) or not _mapped_row(first_three_seconds, opening_evidence):
            if not any(item["code"] == "storyboard_opening_unmapped" for item in blockers):
                blockers.append(_finding("storyboard_opening_unmapped", "首镜及前三秒没有映射剧本开场事件", opening_evidence))
        conflict_events = [event for event in events if "conflict" in event["roles"] and not event.get("sound_only")]
        conflict_evidence = [value for event in conflict_events for value in event["evidence"]]
        if not _mapped_row([row for row in rows if row["start"] < 15], conflict_evidence):
            blockers.append(_finding("storyboard_conflict_late", "前15秒分镜没有映射剧本冲突证据", conflict_evidence))
        cliffhanger_events = [event for event in events if "cliffhanger" in event["roles"] and not event.get("sound_only")]
        final_evidence = [value for event in cliffhanger_events for value in event["evidence"]]
        if not _mapped_row(rows[-1:], final_evidence):
            blockers.append(_finding("storyboard_cliffhanger_unmapped", "结尾分镜没有映射剧本悬念事件", final_evidence))

    deterministic = editorial_report.get("deterministic", {}) if isinstance(editorial_report, dict) else {}
    estimated_duration = deterministic.get("estimated_duration") if isinstance(deterministic, dict) else None
    if not (isinstance(estimated_duration, (int, float)) and float(estimated_duration) < 30) and sum(1 for row in rows if row["start"] < 30) < 8:
        blockers.append(_finding("storyboard_opening_density_low", "前30秒镜头密度不足8镜"))

    total_runtime = rows[-1]["end"] if rows else 0.0
    if total_runtime > MAX_RUNTIME_SECONDS:
        # 红果竖屏短剧上限 60 秒，超了平台直接拒收，机器必须在这里拦住。
        blockers.append(_finding("storyboard_runtime_over_limit", f"分镜总时长 {total_runtime:.1f} 秒，超过 {MAX_RUNTIME_SECONDS} 秒上限"))

    last_significant = 0.0
    for row in rows:
        if _is_significant(row["content"]):
            last_significant = row["end"]
        elif row["end"] - last_significant > 25:
            blockers.append(_finding("storyboard_pace_gap", "连续超过25秒没有可观察的剧情或情绪推进", [row["content"]]))
            break

    for row in rows:
        dialogue_chars = len(_CHINESE_RE.findall(row["dialogue"]))
        if dialogue_chars > MAX_DIALOGUE_CHARS or dialogue_chars > row["duration"] * 5.0 + 0.01:
            blockers.append(_finding("storyboard_dialogue_overload", "分镜台词必须可自然口播并拆分长句", [row["content"]]))
            break

    for first, second, third in zip(rows, rows[1:], rows[2:]):
        if first["shot_type"] == second["shot_type"] == third["shot_type"] and _normalized(first["content"]) == _normalized(second["content"]) == _normalized(third["content"]):
            blockers.append(_finding("storyboard_composition_repetition", "连续镜头缺少动作、反应或构图变化", [first["content"]]))
            break

    score = max(0, 100 - 15 * len({item["code"] for item in blockers}) - 5 * len(warnings))
    formal_fingerprint = editorial_report.get("final_script_fingerprint") if isinstance(editorial_report, dict) else None
    return {"schema_version": STORYBOARD_SCHEMA_VERSION, "final_script_fingerprint": formal_fingerprint,
            "storyboard_fingerprint": storyboard_fingerprint(ordered), "score": score,
            "passed": bool(score >= STORYBOARD_THRESHOLD and not blockers), "threshold": STORYBOARD_THRESHOLD,
            "blockers": blockers, "warnings": warnings, "timeline": rows, "mapped_beats": mapped_beats}
