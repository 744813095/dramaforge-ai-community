"""合规检查服务 — 自动化剧本合规校验"""

import re
from ..ai.agents.script_writer import load_knowledge


# P0 红线关键词（绝对禁止）
P0_PATTERNS = [
    r"裸露", r"性行为", r"色情", r"未成年.*(?:色情|性)",
    r"(?:吸毒|贩毒|制毒)", r"美化.*(?:毒品|赌博|暴力)",
    r"邪教", r"煽动.*(?:分裂|对立)", r"歪曲.*历史",
    r"自杀.*(?:方法|教程)", r"教唆.*犯罪",
]

# P1 高风险灰区
P1_PATTERNS = [
    r"强吻", r"强行.*(?:带走|限制)", r"跟踪.*(?:浪漫|深情)",
    r"以暴制暴", r"私刑.*正义", r"法外.*开恩",
    r"家暴.*(?:美德|忍耐)", r"性骚扰.*(?:霸道|浪漫)",
    r"赌博.*(?:翻身|技巧)", r"诈骗.*(?:流程|手法)",
    r"校园.*暴力.*(?:美化|浪漫)",
]

# P2 低风险灰区
P2_PATTERNS = [
    r"恐怖.*(?:过度|惊吓)", r"迷信.*(?:作为.*手段)",
    r"炫富.*(?:核心)", r"医疗.*(?:不专业|误导)",
    r"歧视", r"重男轻女.*(?:正面|美化)",
]

# 台词不合规模式
DIALOGUE_ISSUES = [
    (r"(?:脏话|他妈|卧槽|草泥马|操你)", "台词含脏话"),
    (r"(?:人身攻击|侮辱|谩骂)", "台词含人身攻击"),
    (r"(?:歧视.*(?:黑人|女人|穷人))", "台词含歧视内容"),
]


def check_sensitive_words(text: str) -> dict:
    """检查敏感词，按优先级分类返回"""
    p0_hits = []
    p1_hits = []
    p2_hits = []

    for pattern in P0_PATTERNS:
        matches = re.findall(pattern, text)
        if matches:
            p0_hits.extend(matches)

    for pattern in P1_PATTERNS:
        matches = re.findall(pattern, text)
        if matches:
            p1_hits.extend(matches)

    for pattern in P2_PATTERNS:
        matches = re.findall(pattern, text)
        if matches:
            p2_hits.extend(matches)

    return {
        "p0_red_line": sorted(set(p0_hits)),
        "p1_high_risk": sorted(set(p1_hits)),
        "p2_low_risk": sorted(set(p2_hits)),
        "has_p0": len(p0_hits) > 0,
        "has_p1": len(p1_hits) > 0,
        "total_issues": len(p0_hits) + len(p1_hits) + len(p2_hits),
    }


def check_dialogue_compliance(script_content: str) -> list[dict]:
    """检查台词合规性"""
    issues = []
    for line_num, line in enumerate(script_content.split("\n"), 1):
        line = line.strip()
        if not line:
            continue
        for pattern, desc in DIALOGUE_ISSUES:
            if re.search(pattern, line):
                issues.append({
                    "line": line_num,
                    "content": line[:100],
                    "issue": desc,
                    "severity": "P1",
                })
    return issues


def check_rhythm_structure(script_content: str) -> dict:
    """检查剧本节奏结构"""
    lines = script_content.split("\n")
    scenes = []
    current_scene = None

    for line in lines:
        line = line.strip()
        # 匹配场景标题
        if re.match(r'^(?:INT|EXT|内|外)[.．\s]', line, re.IGNORECASE):
            if current_scene:
                scenes.append(current_scene)
            current_scene = {"title": line, "lines": []}
        elif current_scene:
            current_scene["lines"].append(line)

    if current_scene:
        scenes.append(current_scene)

    total_scenes = len(scenes)
    has_hook = False
    has_cliffhanger = False
    dialogue_count = 0

    # 检查前5秒是否有钩子（前几行是否包含冲突/悬念词）
    first_lines = "\n".join(lines[:20])
    hook_patterns = [r"(?:冲突|矛盾|争吵|震惊|突然|意外|反转|悬念|追更)", r"(?:？|\?)(?:.*|$)"]
    for pattern in hook_patterns:
        if re.search(pattern, first_lines):
            has_hook = True
            break

    # 检查结尾是否有悬念
    last_lines = "\n".join(lines[-15:])
    cliff_patterns = [r"(?:悬念|追更|下一集|？|\?|震惊|意外|反转)"]
    for pattern in cliff_patterns:
        if re.search(pattern, last_lines):
            has_cliffhanger = True
            break

    # 统计台词数
    for line in lines:
        if re.match(r'^[^：:]+[：:]', line):
            dialogue_count += 1

    # 计算节奏得分
    rhythm_score = 5.0
    if has_hook:
        rhythm_score += 1.5
    if has_cliffhanger:
        rhythm_score += 1.5
    if total_scenes >= 3:
        rhythm_score += 1.0
    if dialogue_count >= 5:
        rhythm_score += 1.0
    rhythm_score = min(10.0, rhythm_score)

    return {
        "total_scenes": total_scenes,
        "has_opening_hook": has_hook,
        "has_cliffhanger": has_cliffhanger,
        "dialogue_count": dialogue_count,
        "rhythm_score": round(rhythm_score, 1),
        "scene_titles": [s["title"] for s in scenes[:8]],
    }


def run_full_compliance_check(script_content: str) -> dict:
    """执行完整合规检查"""
    sensitive = check_sensitive_words(script_content)
    dialogue_issues = check_dialogue_compliance(script_content)
    rhythm = check_rhythm_structure(script_content)

    # 计算整体风险等级
    if sensitive["has_p0"]:
        risk_level = "P0_红色警报"
        verdict = "禁止发布"
    elif sensitive["has_p1"] or len(dialogue_issues) > 0:
        risk_level = "P1_高风险"
        verdict = "必须修改"
    elif sensitive["p2_low_risk"]:
        risk_level = "P2_低风险"
        verdict = "建议优化"
    else:
        risk_level = "P3_安全"
        verdict = "合规通过"

    return {
        "sensitive_words": sensitive,
        "dialogue_issues": dialogue_issues,
        "rhythm_check": rhythm,
        "risk_level": risk_level,
        "verdict": verdict,
        "summary": {
            "total_issues": sensitive["total_issues"] + len(dialogue_issues),
            "rhythm_score": rhythm["rhythm_score"],
            "has_hook": rhythm["has_opening_hook"],
            "has_cliffhanger": rhythm["has_cliffhanger"],
        },
    }
