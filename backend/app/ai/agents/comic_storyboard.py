"""漫剧分镜 agent：复用分镜拆解，产出每镜的 image_prompt + motion + 预估 duration。

shots_from_breakdown 为纯后处理（可测）；generate_comic_breakdown 走 LLM（不进单测）。
"""
import json
import math
import re
from typing import Optional

from ..utils import clean_think_tags
from ...services.comic.motion import movement_to_motion
from ...services.comic.prompt import build_comic_image_prompt
from ...services.comic.props import PropContinuityError, plan_shot_props

_MIN_DUR = 1.5
_CHAR_PER_SEC = 5.0  # 中文配音约每秒 5 字，用于预估时长


def estimate_duration(dialogue: str) -> float:
    n = len((dialogue or "").strip())
    if n == 0:
        return 2.5
    return max(_MIN_DUR, round(n / _CHAR_PER_SEC, 1))


# 兼容旧名
_estimate_duration = estimate_duration


def shots_from_breakdown(raw_shots: list, style: str = "manga") -> list:
    """把原始分镜（description/movement/shot_type/dialogue）转成漫剧 shots（无角色库时的兜底）。"""
    shots = []
    for r in raw_shots:
        desc = r.get("description") or r.get("action") or ""
        shots.append({
            "image_prompt": build_comic_image_prompt(desc, style=style),
            "motion": movement_to_motion(r.get("movement"), r.get("shot_type")),
            "duration": estimate_duration(r.get("dialogue", "")),
            "dialogue": r.get("dialogue", ""),
        })
    return shots


SYSTEM_PROMPT = """你是一位专业的竖屏漫剧分镜师，擅长把剧本拆成高密度连续漫画分镜（通常 12-18 镜）。
每个分镜是一格可独立出图的画面，强调：强情绪、清晰主体、低成本室内场景为主、镜头之间人物服装发型一致。
禁止黑屏、纯字幕卡、无画面的说明镜头。"""


def _script_and_notes(script):
    """Trailing production instructions apply to all segments, outside the narrative timeline."""
    lines = script.splitlines(keepends=True)
    stop = len(lines)
    instruction = re.compile(
        r"^(?:(?:全剧|全片|拍摄|分镜|导演|制作|画面|创作|全局)(?:设定|要求|说明|备注|限制|约束)\s*[：:]"
        r"|(?:不要|不用|禁止)(?:展示|出现|表现|生成|拍摄|添加|使用))"
    )
    while stop and (not lines[stop - 1].strip() or instruction.match(lines[stop - 1].lstrip())):
        stop -= 1
    return "".join(lines[:stop]), "".join(lines[stop:])


def _partition_script(script, count):
    """Choose cuts near equal lengths, preserving complete spoken lines and original wording."""
    if len(script.strip()) < 50 * count:
        return []
    delimiters = {"“": "”", "「": "」", "『": "』", '"': '"'}
    quotes, breaks = [], []
    for i, char in enumerate(script):
        if quotes and char == quotes[-1]:
            quotes.pop()
        elif char in delimiters:
            quotes.append(delimiters[char])
        if not quotes and (char in "\n。！？.!?" or (char in "”」』\"" and i and script[i-1] in "。！？.!?…")):
            end = i + 1
            if end < len(script) and (not breaks or script[breaks[-1]:end].strip()):
                breaks.append(end)
    if len(breaks) < count - 1:
        return []
    cuts = [0]
    previous = -1
    for n in range(1, count):
        last = len(breaks) - (count - n)
        previous = min(range(previous + 1, last + 1), key=lambda k: abs(breaks[k] - len(script) * n / count))
        cuts.append(breaks[previous])
    cuts.append(len(script))
    parts = [script[a:b] for a, b in zip(cuts, cuts[1:])]
    return parts if all(p.strip() for p in parts) else []


def _parse_shot_array(text: str) -> list:
    """从 LLM 输出中解析 JSON 数组。解析失败抛 RuntimeError。"""
    cleaned = clean_think_tags(text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    candidates = [cleaned]
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start != -1 and end != -1 and end > start:
        candidates.append(cleaned[start:end + 1])

    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, list):
            return data

    # Report structure only. Model reasoning, story text and provider bodies stay out of task history.
    if "<think>" in (text or "") and "</think>" not in text:
        raise RuntimeError("未返回完整 JSON 数组，思考标记未闭合，可能已截断")
    if start < 0:
        raise RuntimeError("未找到 JSON 数组")
    complete = 0
    rest = cleaned[start + 1:].lstrip()
    decoder = json.JSONDecoder()
    while rest:
        try:
            _, offset = decoder.raw_decode(rest)
        except ValueError:
            break
        complete += 1
        rest = rest[offset:].lstrip()
        if not rest.startswith(","):
            break
        rest = rest[1:].lstrip()
    reason = "数组未闭合，可能已截断" if not cleaned.endswith("]") else "格式或嵌套结构损坏"
    raise RuntimeError(f"JSON {reason}，开头可完整读取 {complete} 项")


def _density_block(*, min_shots: int = 12, max_shots: int = 18, dense: bool = True) -> str:
    if not dense:
        return "- 8-14 个镜头；开场第一镜要有强钩子画面"
    return f"""
- 镜头数量必须在 {min_shots}-{max_shots} 个之间（竖屏短剧节奏，宁多勿少）
- 全集对白汉字合计不少于 220 字，至少 8 个镜头有台词。时长靠把话说完，禁止用空镜、静音或黑场凑秒数
- 第 1 镜 beat 必须为 hook，并且必须有 8-16 字台词，直接把冲突说出来
- 最后一镜必须有台词，停在悬念、误会或身份揭晓，不要收成总结
- 景别以近景和特写为主，全景最多 2 镜
- 前 15 秒累计时长内必须出现明确冲突：对峙、羞辱、反转、揭秘、肢体冲突或情绪爆发（至少 2 镜带 hook/reveal/action beat）
- 单镜台词尽量不超过 18 字；长对白拆成多镜"""


def _build_user_prompt(
    episode_script: str,
    character_names: Optional[list] = None,
    *,
    min_shots: int = 12,
    max_shots: int = 18,
    dense: bool = True,
    landscape_drama: bool = False,
    target_seconds: Optional[int] = None,
) -> str:
    cast = "、".join(character_names[:8]) if character_names else "（按剧本推断，2-4 人）"
    density = _density_block(min_shots=min_shots, max_shots=max_shots, dense=dense)
    if landscape_drama:
        density = (f"- 拆为 {min_shots} 至 {max_shots} 镜。保留原文对白和结尾；可用无台词的反应、停顿和动作特写。"
                   "交接道具应交代数量、起始持有者和最终持有者，保持左右站位。")
        if target_seconds:
            density += f"\n- 本段剪完目标 {target_seconds} 秒，逐镜 edit_seconds 合计接近该数。开场可连续用短切交代人、物和动作；对白和反应依剧情变速。"
    staging_fields = (
        "- props：逐镜列出参与剧情的关键道具，不出现也不发生变化时填 []。每件用稳定的 name 区分具体物件（即使同类也分别取名）。"
        "首次出现填写 shape（轮廓、长短或辨认细节）、material（材质及表面）、scale（同人物手掌相比多大）。以剧本为准，未指定的外观依剧情统一定型；"
        "以后只引用同一个 name，不重复设计。双人镜、持物的人物镜和手部插镜均要引用同件道具。\n"
        "- 道具的 start/end 为起幅/收幅状态对象。可写 holder（持有者；放下时填无人持有）、hand（人物自身左手/右手/双手）、"
        "place（相对演员或台面的位置）、count（实际件数）、condition（开合/损坏等状态）。不变的字段可省略以承接上镜；"
        "关键空间关系明确时另用 landmark（稳定地标短名）、side（相对地标的左/右/前/后/上/下/内/外/中）、"
        "facing（道具朝向的地标短名）。地标是场内位置，不随正反打换边；不确定留空，别重复修饰固定名称。"
        "holder 指真正拿着、承重或携带物件的人。触碰、倚靠、按住、指向或帮扶不会自动转移持有者；"
        "有固定位置的家具用 place/facing，接触写进表演。只有本段原文已经发生的递接才改 holder，后段才发生的事件不可提前。"
        "剧本未能确定持有者时不要猜，明确未知用 null。转手、换手或放下要在 action 写出动作并填写 end 的变化。"
        "若剧本明确在两镜之间改变状态，才用 bridge 说明依据并改写 start。visible_start/visible_end 表示起幅/收幅物件是否在取景内，镜外填 false。\n"
        '- frame_cast：本镜能看清脸的人物数组。每项写 name（全篇保持同名）、position（本镜画幅内的左/中/右）、appearance（沿用剧本的年龄、发型和衣着）。肩膀、背影、画外声音不列入，纯手部、道具或无人建立镜返回 []。\n'
        "- edit_seconds：该镜使用真实动作素材的剪辑长度，0.8–5秒。手或视线反应可在0.8–2秒切走；交接与对白须有读懂动作或说完话的时间。\n"
        "- frame_subject：按画面中心选 人脸/双人/手部/道具/环境。手部特写写出手从哪边入画、袖口与物体特征，不需要重复交代整张人脸。\n"
        "- first_frame_pose：只写开拍瞬间能定格的一幅画，包括本镜画面边界、可见角色衣着发型和站位、物件起始持有者、数量与左右手。"
        "特写只写进入画面的脸或手。上镜已经交出的物件不得回到原持有者。\n"
        "- performance_direction：从首帧开始按先后顺序写可见动作，结尾明确道具的持有者及人物视线。"
        "采用双人建立位置、正反打、反应或手部插镜等剧情需要的机位；道具离框时仍追踪其去向。"
    ) if landscape_drama else ""
    voice_field = "- voice_id：每个说话角色固定音色，自然男声 Casual_Guy 或自然女声 Friendly_Person，无对白留空。" if landscape_drama else ""
    cut_field = ("- dialogue_cut_at（可选，单位秒，从本镜开头计算）：当一句较长台词的后半句需要搭配下一镜的反应或手部动作，"
                 "可在本镜指定尚未说完时的切点；本镜保留整句台词，紧接的反应镜 dialogue 留空。"
                 "没有此剪辑意图时省略本字段。") if landscape_drama else ""
    return f"""请将以下剧本拆解为有序的漫剧分镜，输出一个 JSON 数组（不要包裹在对象里）。
已知角色（分镜 characters 字段只能从此列表选）：{cast}

数组每个元素是一个镜头对象，字段：
- description：画面描述（中文，具体可视化，必须非空；写清人物动作、表情、关键道具）
- scene：场景名（中文，同一场戏尽量复用同一场景名，减少跳场）
- characters：本镜出镜角色名数组（1-3 人）
- movement：运镜，取值之一：推/拉/摇/移/固定
- shot_type：景别，取值之一：远景/全景/中景/近景/特写
- dialogue：该镜台词（中文，可为空；有台词时尽量短句，适合配音）
{staging_fields}
{voice_field}
{cut_field}
- emotion：情绪词（如愤怒、委屈、震惊、甜蜜），可为空
- beat：叙事节拍，取值之一：hook（开场钩子）/ dialogue / emotion / action / reveal / suspense

硬性要求：
- 只输出 JSON 数组，不要 Markdown 解释
{density}
- 同一角色在全集保持同一套服装发型描述口径
- 镜头按剧情顺序排列

## 剧本内容
{episode_script if landscape_drama else episode_script[:7200]}"""


def _apply_prop_patches(group, patches, *, offset, allowed_numbers, prop_name):
    updated = list(group)
    seen = set()
    for patch in patches:
        if not isinstance(patch, dict) or set(patch) - {"shot_number", "props", "first_frame_pose", "performance_direction"}:
            raise ValueError("只接受带镜号的道具、首幅或表演补丁，不可改写对白和其他字段")
        number = patch.get("shot_number")
        if type(number) is not int or number not in allowed_numbers or number in seen:
            raise ValueError("补丁镜号重复或超出需要修正的镜头")
        seen.add(number)
        i = number - offset - 1
        shot = dict(updated[i])
        if "props" in patch:
            items = patch["props"]
            if not isinstance(items, list) or not all(isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip() for p in items):
                raise ValueError("补丁 props 需要带 name 的道具对象")
            if prop_name and any(p["name"] != prop_name for p in items):
                raise ValueError("只可修改本次冲突的道具")
            replacements = {p["name"]: p for p in items}
            if len(replacements) != len(items):
                raise ValueError("同一道具只能修正一次")
            original = shot.get("props")
            merged = {p["name"]: p for p in (original if isinstance(original, list) else [])
                      if isinstance(p, dict) and isinstance(p.get("name"), str)}
            merged.update(replacements)
            shot["props"] = list(merged.values())
        for field in ("first_frame_pose", "performance_direction"):
            if field in patch:
                if not isinstance(patch[field], str) or not patch[field].strip():
                    raise ValueError("补丁中的首幅、表演指令需为非空文字")
                shot[field] = patch[field]
        updated[i] = shot
    if not seen or updated == group:
        raise ValueError("补丁没有修改待修分镜")
    return updated


async def generate_comic_breakdown(
    episode_script: str,
    manager,
    *,
    character_names: Optional[list] = None,
    min_shots: int = 12,
    max_shots: int = 18,
    dense_storyboard: bool = True,
    landscape_drama: bool = False,
    text_config_id: Optional[int] = None,
    target_seconds: Optional[int] = None,
    on_segment_progress=None,
    segment_cache=None,
) -> list:
    """调用 LLM 把整集剧本拆解为原始分镜数组 list[dict]。"""
    provider = await manager.get_text_provider(text_config_id) if text_config_id else await manager.get_text_provider()
    system = (SYSTEM_PROMPT.replace("竖屏", "横屏").replace("（通常 12-18 镜）", "") + " 保持同场站位和道具数量。交代递接前后的持有者。对白可跨镜，穿插正脸、反应和手部动作。") if landscape_drama else SYSTEM_PROMPT
    parts = [episode_script]
    context = ""
    requests = {"model_requests": 0, "repair_requests": 0}

    async def generate_array_text(*, repair=False, **kwargs):
        requests["model_requests"] += 1
        if repair:
            requests["repair_requests"] += 1
        method = getattr(provider, "generate_storyboard_text", None) if landscape_drama else None
        if method:
            return await method(**kwargs)
        return await provider.generate_text(**kwargs), ""

    async def report(done, total, shot_count, detail):
        if on_segment_progress and total > 1:
            await on_segment_progress({
                "completed_segments": done, "total_segments": total, "planned_shots": shot_count,
                "message": f"分镜 {done}/{total} 段，已规划 {shot_count} 镜。{detail}",
                **requests,
            })

    if landscape_drama and target_seconds and max_shots > 28:
        count = math.ceil(max_shots / 7)
        narrative, notes = _script_and_notes(episode_script)
        opening, newline, later = narrative.partition("\n")
        shared_opening = bool(newline and later.strip() and not any(q in opening for q in '“「『"')
                              and re.match(r"^\s*(?:约?\s*\d+\s*(?:分钟|秒)[，,。 ]|(?:场景设定|人物设定|开场设定)[：:])", opening))
        if shared_opening:
            context = "\n开场人物与空间设定（后来的道具状态以已登记的收幅为准）：\n" + opening[:350]
        note_context = ""
        if notes.strip():
            note_context = "\n全剧拍摄要求（应用于每段，不作为结尾事件或台词）：\n" + notes.strip()
            context += note_context
        parts = _partition_script(later if shared_opening else narrative, count)
        if parts and shared_opening:
            parts[0] = opening + newline + parts[0]
        if not parts:
            outline_prompt = (f"把下列故事依次分成 {count} 段，每段成片约 {round(target_seconds / count)} 秒。"
                         "分段覆盖从开头到结尾的完整事件。保留每句原台词、说话人、可演的动作、人物衣着、道具、位置和持有者。"
                         "涉及同一件道具时，全篇沿用同名，并在首次出场段保留剧本里提到的形状、材质和相对大小。"
                         "需要扩展时用服务情节的具体表演和对答。相邻段承接但不重演；每段写清开场状态和收束状态。\n"
                         + narrative + note_context)
            for attempt in range(2):
                outline, diagnostic = await generate_array_text(
                    system_prompt="你是连续剧情的分场编剧。只输出由字符串组成的 JSON 数组，每项是一段交给分镜师的详细剧情。",
                    user_prompt=outline_prompt, temperature=0.5, max_tokens=max(8000, count * 900) * (attempt + 1),
                )
                try:
                    parts = _parse_shot_array(outline)
                    if len(parts) != count or not all(isinstance(part, str) and part.strip() for part in parts):
                        raise RuntimeError(f"需要 {count} 段完整剧情，收到 {len(parts)} 项")
                    break
                except RuntimeError as exc:
                    reason = str(exc) + (f"（{diagnostic}）" if diagnostic else "")
                    if attempt:
                        raise RuntimeError(f"长集剧情分段失败（目标 {count} 段，第2次）：{reason}") from exc
                    await report(0, count, 0, f"剧情分段首次未完成，正在重试。{reason}")
                    outline_prompt += f"\n首次未完成：{reason}。请直接输出全部 {count} 段的 JSON，确保闭合。"
    shots = []
    props = {}
    for index, part in enumerate(parts):
        # Use the same remainder order for both bounds so a segment's low never exceeds its high.
        def portion(total: int) -> int:
            base, remainder = divmod(total, len(parts))
            return base + int(index < remainder)
        low, high = portion(min_shots), portion(max_shots)
        segment = f"本段原文（第 {index + 1}/{len(parts)} 段，仅拆这段剧情）：\n{part}" if len(parts) > 1 else part
        prompt = _build_user_prompt(
            segment, character_names, min_shots=low, max_shots=high, dense=dense_storyboard,
            landscape_drama=landscape_drama, target_seconds=portion(target_seconds) if target_seconds else None,
        )
        if len(parts) > 1:
            prompt += (context + "\n本段每句原对白按原顺序逐字保留在 dialogue，允许跨镜；不要用旁白代替或重演别段。"
                       "在本段第一镜承接之前人物与道具的位置，最后一镜停在本段结尾。")
            if shots:
                prior = shots[-1]
                staging = prior.get("performance_direction") or prior.get("description")
                if isinstance(staging, str) and staging:
                    prompt += "\n上段最后一镜的动作（只承接收势，不重演）：\n" + staging[:240]
        if props:
            prompt += "\n前段已登记的道具（design 为固定造型，state 为前段收束时最后已知状态）。引用同名，不重演交接：\n" + json.dumps(props, ensure_ascii=False)
        original_prompt = prompt
        use_cache = segment_cache is not None and len(parts) > 1
        if use_cache:
            stored = segment_cache.read(index, system, original_prompt)
            if isinstance(stored, list) and low <= len(stored) <= high and all(isinstance(s, dict) for s in stored):
                try:
                    _, cached_props = plan_shot_props(stored, props, offset=len(shots), require_fields=True)
                except ValueError:
                    pass
                else:
                    props = cached_props
                    shots.extend(stored)
                    await report(index + 1, len(parts), len(shots), f"复用第 {index + 1} 段已通过的 {len(stored)} 镜。")
                    continue
        parse_failures = []
        draft = segment_cache.read_draft(index, system, original_prompt) if use_cache else None
        if isinstance(draft, list) and low <= len(draft) <= high and all(isinstance(s, dict) for s in draft):
            await report(index, len(parts), len(shots), f"恢复第 {index+1} 段 {len(draft)} 镜待修稿。")
        else:
            draft = None
        for attempt in range(2 if landscape_drama else 1):
            result, diagnostic = ("", "") if draft is not None else await generate_array_text(
                    system_prompt=system, user_prompt=prompt, temperature=0.65,
                    max_tokens=min(32000, max(8000, high * 850) * (attempt + 1)) if landscape_drama else 8000)
            try:
                group = draft if draft is not None else _parse_shot_array(result)
                if not all(isinstance(shot, dict) for shot in group):
                    raise RuntimeError("JSON 含有镜头对象以外的元素")
            except RuntimeError as exc:
                reason = str(exc) + (f"（{diagnostic}）" if diagnostic else "")
                parse_failures.append(f"第{attempt + 1}次：{reason}")
                if not landscape_drama or attempt:
                    raise RuntimeError(f"第 {index + 1}/{len(parts)} 段分镜需要 {low}–{high} 镜，"
                                       + "；".join(parse_failures)) from exc
                await report(index, len(parts), len(shots), f"第 {index + 1} 段 JSON 需重试，目标 {low}–{high} 镜。{reason}")
                prompt += f"\n首次分镜失败：{exc}。请用简洁字段直接输出 {low}–{high} 镜的完整 JSON。"
                continue
            if not (landscape_drama and target_seconds) or low <= len(group) <= high:
                if landscape_drama:
                    patch_error = ""
                    for revision in range(4):
                        try:
                            _, props = plan_shot_props(group, props, offset=len(shots), require_fields=True)
                            break
                        except ValueError as exc:
                            reason = str(exc)
                            continuity_error = exc if isinstance(exc, PropContinuityError) else None
                        if use_cache:
                            segment_cache.write_draft(index, system, original_prompt, group)
                        if revision == 3:
                            await report(index, len(parts), len(shots), f"第 {index + 1} 段定点修稿未通过。{reason}")
                            raise ValueError(f"第 {index + 1}/{len(parts)} 段修稿 3 次后仍未通过：{reason}。{patch_error}")
                        source_context = ""
                        if continuity_error is not None:
                            number = continuity_error.shot_number
                            name = continuity_error.prop_name
                            allowed = {number}
                            if continuity_error.source_shot is not None:
                                allowed.add(continuity_error.source_shot)
                                source_context = f"该道具前次出现在镜 {continuity_error.source_shot}；中间没入画的镜不改变其状态。"
                            else:
                                source_context = "该道具状态来自已通过的前段，前段锁定，只修本段。"
                        else:
                            number = int(re.match(r"镜 (\d+)", reason)[1])
                            allowed = {n for n in (number - 1, number) if len(shots) < n <= len(shots) + len(group)}
                            local = group[number - len(shots) - 1]
                            entries = local.get("props")
                            name = next((p["name"] for p in (entries if isinstance(entries, list) else [])
                                         if isinstance(p, dict) and isinstance(p.get("name"), str)
                                         and f"的{p['name']}" in reason), None)
                        table = [{**{k: row[k] for k in ("description", "dialogue", "props", "first_frame_pose", "performance_direction") if k in row},
                                  "shot_number": no} for no, row in enumerate(group, len(shots) + 1)]
                        repair_prompt = (f"第 {index + 1}/{len(parts)} 段原文：{part}\n前段收幅道具：{json.dumps(props, ensure_ascii=False)}"
                            f"\n本段原稿（镜号为全局镜号）：{json.dumps(table, ensure_ascii=False)}\n待修：{reason}。{patch_error}"
                            f"\n{source_context}只允许镜号 {sorted(allowed)}，只返回需要改的镜。"
                            "以原文为准，禁止虚构镜外动作/bridge 来解释错误或把后文提前。家具接触只写表演及地标朝向；"
                            "若没有转交，沿用上镜已知持有人；不能确定不要捏造。"
                            "输出 JSON 数组 [{\"shot_number\":全局整数,\"props\":[需要替换的同名道具的完整对象]}]。"
                            "没有变化的 start/end 字段可省略承接。原稿台词、镜数和顺序锁定。必要时可修 first_frame_pose、performance_direction。")
                        await report(index, len(parts), len(shots), f"第 {index + 1} 段定点修稿 {revision + 1}/3。{reason}")
                        patch_text, diagnostic = await generate_array_text(repair=True, system_prompt="你是场记。只输出逐镜 JSON 修订补丁。",
                            user_prompt=repair_prompt, temperature=0.25, max_tokens=4000)
                        try:
                            group = _apply_prop_patches(group, _parse_shot_array(patch_text), offset=len(shots),
                                                        allowed_numbers=allowed, prop_name=name)
                            patch_error = ""
                        except (ValueError, RuntimeError) as exc:
                            patch_error = f"上次补丁未采用：{exc}。{diagnostic}"
                shots.extend(group)
                if use_cache:
                    segment_cache.write(index, system, original_prompt, group)
                await report(index + 1, len(parts), len(shots), f"第 {index + 1} 段完成 {len(group)} 镜。")
                break
            if attempt:
                raise RuntimeError(f"第 {index + 1} 段生成 {len(group)} 镜，时长预算需要 {low}–{high} 镜。请重试拆镜。")
            await report(index, len(parts), len(shots), f"第 {index + 1} 段得到 {len(group)} 镜，按 {low}–{high} 镜重试。")
            prompt += f"\n上次只有 {len(group)} 镜，请重排事件、动作、反应与对白，使镜数达到 {low}–{high}。"
    return shots
