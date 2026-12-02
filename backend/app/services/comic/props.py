"""横屏分镜中的道具定型和持有状态。未入画的镜头不会自动画出上镜道具。"""
from __future__ import annotations

from copy import deepcopy
import re


_DESIGN = ("shape", "material", "scale")
_TRACKED = ("holder", "hand", "count", "landmark", "side", "facing", "place", "condition")


class PropContinuityError(ValueError):
    """A shot starts in conflict with the last established state of this prop."""

    def __init__(self, message, *, shot_number, prop_name, source_shot):
        super().__init__(message)
        self.shot_number = shot_number
        self.prop_name = prop_name
        self.source_shot = source_shot


def _text(value):
    return value.strip()[:160] if isinstance(value, str) else ""


def _same_detail(left, right):
    """An omitted descriptive clause supplies no evidence of a change."""
    if not isinstance(left, str) or not isinstance(right, str):
        return left == right
    def clauses(value):
        return tuple(re.sub(r"\s+", "", part) for part in re.split(r"[,，;；。]", value) if part.strip())
    a, b = clauses(left), clauses(right)
    shorter, longer = sorted((a, b), key=len)
    if not shorter or longer[:len(shorter)] != shorter:
        return False
    # A clause declaring a movement or replacement is evidence, even with the same opening landmark.
    delta = "".join(longer[len(shorter):])
    return not re.search(r"移到|移至|挪到|挪至|搬到|推到|转向|转为|改为|换成|变为", delta)


def _location(text):
    """Only short, explicit landmark/side phrases can establish a prose location conflict."""
    head = re.split(r"[，,；;。]", text)[0].strip()
    head = re.sub(r"^(?:位于|仍位于|仍然位于|仍在)", "", head)
    match = re.fullmatch(r"([\u4e00-\u9fff]{1,5}?)(?:的)?([左右前后上下内外])(?:侧|边|方|面)?", head)
    if match:
        return match.groups()
    return (head, "") if re.fullmatch(r"[\u4e00-\u9fff]{1,4}", head) else ("", "")


def _conflict(field, before, after):
    if before is None or after is None or before == after:
        return False
    if field in {"count", "holder"}:
        return True
    if field in {"landmark", "facing"}:
        return before not in after and after not in before
    if field in {"side", "hand"}:
        left, right = (re.search(r"双|左|右|前|后|上|下|内|外|中", value) for value in (before, after))
        return bool(left and right and left.group() != right.group())
    if field != "place":
        return False
    anchor_a, side_a = _location(before)
    anchor_b, side_b = _location(after)
    if anchor_a and anchor_b:
        if anchor_a == anchor_b and side_a and side_b and side_a != side_b:
            return True
        if (side_a or side_b) and set(anchor_a).isdisjoint(anchor_b):
            return True
    for pattern in (r"(?:^|[，,])靠(?:近|着)?([^，,；;。]{1,5})$", r"(?:^|[，,])(?:面向|朝向|正对)([^，,；;。]{1,5})$"):
        a, b = re.search(pattern, before), re.search(pattern, after)
        if a and b and set(a[1]).isdisjoint(b[1]):
            return True
    return bool(re.search(r"[，,](?:移到|移至|挪到|挪至|搬到|推到)\S+", after))


def _mentioned(name, text):
    """全名未出现时，行文常把道具名缩成尾部的名词简称（“钥匙”而非“系红线的黄铜钥匙”），
    任何 ≥2 字的后缀能对上即算提到；接收人与动词要求不变，未写出转手的仍然拦下。"""
    if name in text:
        return True
    return any(name[i:] in text for i in range(1, len(name) - 1))


def _staged_change(shot, name, field, destination, *, before_frame=False):
    if destination is None:
        return ""
    if before_frame:
        text = _text(shot.get("first_frame_pose"))
        if not re.search(r"已经|已从|已被|刚刚|刚接|刚从|刚放", text):
            return ""
    else:
        text = _text(shot.get("performance_direction") or shot.get("action"))
    if not _mentioned(name, text) or str(destination) not in text:
        return ""
    verbs = r"递|交|接|取|松开|拿|放" if field in {"holder", "hand", "count"} else r"移|搬|挪|推|转|放|摆|拿"
    return text if re.search(verbs, text) else ""


def _apply_state(previous, patch):
    state = dict(previous)
    if not isinstance(patch, dict):
        return state
    if "holder" in patch and _text(patch["holder"]) != state.get("holder", ""):
        state.pop("hand", None)
        state.pop("place", None)
    for key in _TRACKED:
        if key not in patch:
            continue
        value = patch[key]
        if key == "count":
            if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value.strip()):
                value = int(value)
            value = value if type(value) is int and value >= 0 else None
        else:
            value = _text(value) or None
        if value is None:
            state.pop(key, None)
        else:
            state[key] = value
    return state


def plan_shot_props(rows, previous=None, *, offset=0, require_fields=False):
    """Return a new plan and its handoff to the next segment; failed retries never change prior state."""
    catalog = deepcopy(previous or {})
    last_shot_in_segment = {}
    planned = []
    for number, shot in enumerate(rows, offset + 1):
        entries = shot.get("props") if isinstance(shot, dict) else None
        if entries is None and not require_fields:
            planned.append(shot)
            continue
        if not isinstance(entries, list):
            raise ValueError(f"镜 {number} 缺少 props 数组，没有入画或参与动作的关键道具时请填 []")
        normalized = []
        names = set()
        for prop in entries:
            name = _text(prop.get("name")) if isinstance(prop, dict) else ""
            if not name or name in names:
                raise ValueError(f"镜 {number} 的每件道具需要一个唯一且稳定的名称")
            names.add(name)
            known = catalog.setdefault(name, {"design": {}, "state": {}})
            design = known["design"]
            notes = []
            for field in _DESIGN:
                declared = _text(prop.get(field))
                if declared and field in design and not _same_detail(design[field], declared):
                    notes.append(f"{field} 本镜写作“{declared}”。首帧和视频继续采用首次定型“{design[field]}”。")
                if field not in design and declared:
                    design[field] = declared
            if require_fields and not all(design.get(field) for field in _DESIGN):
                raise ValueError(f"镜 {number} 的{name}缺少轮廓 shape、材质 material 或与手掌的尺度 scale。若是同一件道具，请沿用已登记的名称")
            bridge = _text(prop.get("bridge"))
            start = _apply_state(known["state"], prop.get("start"))
            end = _apply_state(start, prop.get("end"))
            action = _text(prop.get("action"))
            staged_action = ""
            for field in _TRACKED:
                prior = known["state"].get(field)
                initial, final = start.get(field), end.get(field)
                if prior is not None and prior != initial and not bridge:
                    evidence = _staged_change(shot, name, field, initial, before_frame=True)
                    if _conflict(field, prior, initial) and not evidence:
                        source_shot = last_shot_in_segment.get(name)
                        source = "上镜" if source_shot == number - 1 else "前次出现时"
                        raise PropContinuityError(
                            f"镜 {number} 的{name}起幅 {field} 为{initial}，{source}收幅为{prior}；请承接或写明剧本已有的镜外变化",
                            shot_number=number, prop_name=name, source_shot=source_shot,
                        )
                    if not evidence and not _same_detail(prior, initial):
                        notes.append(f"对照上镜收幅复核 {field}：“{prior}”／“{initial or '未知'}”。")
                if initial is not None and initial != final and not action:
                    # 同一次转手会同时改 holder/hand/count；本镜已找到交接证据时，其余字段沿用同一证据。
                    evidence = staged_action or _staged_change(shot, name, field, final)
                    if _conflict(field, initial, final) and not evidence:
                        raise ValueError(f"镜 {number} 的{name}从{initial}变为{final}，请写出导致改变的动作")
                    if evidence:
                        staged_action = evidence
                    elif not _same_detail(initial, final):
                        notes.append(f"实看本镜起幅和收幅的 {field}：“{initial}”／“{final or '未知'}”。")
            known["state"] = end
            last_shot_in_segment[name] = number
            normalized.append({"name": name, **design, "start": start, "end": end, "action": action or staged_action,
                               "visible_start": prop.get("visible_start") is not False,
                               "visible_end": prop.get("visible_end", prop.get("visible_start")) is not False,
                               **({"bridge": bridge} if bridge else {}), **({"continuity_notes": notes} if notes else {})})
        planned.append({**shot, "props": normalized})
    return planned, catalog


def _state_text(state):
    pieces = [state.get("holder"), state.get("hand"), state.get("landmark"), state.get("side"),
              state.get("place"), f"面向{state['facing']}" if state.get("facing") else "", state.get("condition")]
    if "count" in state:
        pieces.append(f"数量{state['count']}")
    return "，".join(piece for piece in pieces if piece)


def prop_direction(motion, *, video=False):
    details = []
    for prop in motion.get("props") or []:
        if not isinstance(prop, dict) or not _text(prop.get("name")):
            continue
        visible_start = prop.get("visible_start", True)
        visible_end = prop.get("visible_end", visible_start)
        if not visible_start and not (video and visible_end):
            continue
        design = "，".join(_text(prop[k]) for k in _DESIGN if _text(prop.get(k)))
        line = f"{prop['name']}（{design}）" if design else prop["name"]
        start = _state_text(prop.get("start") or {}) if visible_start else "镜外"
        if start:
            line += f"；起幅：{start}"
        if video:
            if prop.get("action"):
                line += f"；动作：{prop['action']}"
            end = _state_text(prop.get("end") or {}) if visible_end else "镜外"
            if end:
                line += f"；收幅：{end}"
        details.append(line)
    return (" 道具定型与位置：" + "。".join(details) + "。") if details else ""
