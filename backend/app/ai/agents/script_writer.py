"""
编剧引擎 — 结合 short-drama 方法论的 AI 编剧 Agent
核心能力：选题定位 → 故事骨架 → 角色设计 → 分集大纲 → 逐集剧本 → 质量自检
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

from ..base import BaseAIProvider
from ..utils import clean_think_tags, extract_json
from ...config import KNOWLEDGE_DIR


@lru_cache(maxsize=32)
def load_knowledge(filename: str) -> str:
    """加载编剧知识库"""
    filepath = KNOWLEDGE_DIR / "references" / filename
    if filepath.exists():
        return filepath.read_text(encoding="utf-8")
    return ""


SYSTEM_PROMPT = """为短视频平台创作分集微短剧。根据用户提供的人物和题材写出可拍摄的场景，用对白和动作推进每一集的故事。

你的创作遵循以下专业原则：
1. 每一集都有明确的钩子（前3秒必须抓住观众）
2. 节奏紧凑，废话不超过5秒
3. 爽点分布均匀，每集至少1个爽点
4. 付费卡点设计精准（通常在第5-8集设置第一个付费点）
5. 角色有鲜明的记忆点和口头禅
6. 全剧必须像真人连续拍摄的剧集：人物关系、事件因果、服装道具、场景位置和情绪状态要前后接上，不能每集像新故事

输出要求：
- 格式严格按要求输出
- 台词口语化，不说书面语
- 每个场景标注景别和时长
"""


class ScriptWriterAgent:
    """AI 编剧 Agent"""

    def __init__(self, provider: BaseAIProvider):
        self.provider = provider

    async def generate_story_plan(
        self,
        genre: str,
        audience: str,
        tone: str,
        ending_type: str,
        total_episodes: int,
        extra_requirements: str = "",
    ) -> dict:
        """生成故事骨架（/plan 阶段）"""
        genre_guide = load_knowledge("genre-guide.md")
        opening_rules = load_knowledge("opening-rules.md")
        paywall_design = load_knowledge("paywall-design.md")
        rhythm_curve = load_knowledge("rhythm-curve.md")
        satisfaction_matrix = load_knowledge("satisfaction-matrix.md")

        ep1 = total_episodes // 4
        ep2 = total_episodes * 3 // 4
        extra_line = f"- 额外要求：{extra_requirements}" if extra_requirements else ""

        user_prompt = f"""请为一部微短剧生成完整的故事骨架和创作策略。

## 基本信息
- 题材：{genre}
- 目标受众：{audience}
- 故事基调：{tone}
- 结局类型：{ending_type}
- 集数：{total_episodes}集
- 单集时长：约1-3分钟
{extra_line}

## 参考资料
{genre_guide[:2000]}

{opening_rules[:1500]}

{paywall_design[:1500]}

{rhythm_curve[:1500]}

{satisfaction_matrix[:1500]}

请生成以下内容，以 JSON 格式输出：

{{
  "title_candidates": [
    {{"title": "剧名1", "reason": "选择理由"}},
    {{"title": "剧名2", "reason": "选择理由"}},
    {{"title": "剧名3", "reason": "选择理由"}}
  ],
  "logline": "一句话故事线",
  "core_conflict": "核心冲突描述",
  "setting": {{
    "era": "时代背景",
    "location": "主要地点",
    "social_context": "社会环境描述"
  }},
  "three_act_structure": {{
    "act1": {{
      "episodes": "第1-{ep1}集",
      "core_events": "核心事件描述",
      "character_setup": "人物关系建立"
    }},
    "act2": {{
      "episodes": "第{ep1 + 1}-{ep2}集",
      "conflict_escalation": "冲突升级描述",
      "turning_points": "转折点列表"
    }},
    "act3": {{
      "episodes": "第{ep2 + 1}-{total_episodes}集",
      "climax": "终极对决描述",
      "resolution": "结局处理"
    }}
  }},
  "rhythm_curve": "用文字描述全剧节奏波形，标注高潮点、低谷点、付费卡点位置",
  "paywall_points": [
    {{"episode": 5, "type": "悬念型", "hook": "卡点悬念描述"}},
    {{"episode": 15, "type": "反转型", "hook": "卡点悬念描述"}}
  ],
  "satisfaction_distribution": "全剧爽点分布规划"
}}"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.85,
            max_tokens=4096,
        )

        result = clean_think_tags(result)
        return extract_json(result)

    async def infer_story_plan_from_scripts(
        self,
        *,
        title: str,
        genre: str,
        audience: str,
        tone: str,
        ending_type: str,
        total_episodes: int,
        episodes: list,
        characters: Optional[list] = None,
        extra_requirements: str = "",
    ) -> dict:
        """根据已有分集剧本反推故事骨架（不覆盖剧本本身）。"""
        genre_guide = load_knowledge("genre-guide.md")
        paywall_design = load_knowledge("paywall-design.md")
        rhythm_curve = load_knowledge("rhythm-curve.md")

        ep1 = max(1, total_episodes // 4)
        ep2 = max(ep1 + 1, total_episodes * 3 // 4)
        extra_line = f"- 额外要求：{extra_requirements}" if extra_requirements else ""

        episode_blocks = []
        for ep in episodes:
            number = ep.get("episode_number") or ep.get("number") or "?"
            ep_title = (ep.get("title") or "").strip() or f"第{number}集"
            outline = (ep.get("outline") or "").strip()
            script = (ep.get("script_content") or "").strip()
            if len(script) > 1800:
                script = script[:1800] + "\n…（已截断）"
            parts = [f"### 第{number}集《{ep_title}》"]
            if outline:
                parts.append(f"大纲：{outline}")
            if script:
                parts.append(f"剧本：\n{script}")
            episode_blocks.append("\n".join(parts))

        char_block = ""
        if characters:
            lines = []
            for c in characters:
                name = c.get("name") or "未命名"
                role = c.get("role_type") or ""
                desc = c.get("role_description") or c.get("personality") or ""
                lines.append(f"- {name}（{role}）：{desc}".rstrip("："))
            char_block = "## 已有角色\n" + "\n".join(lines)

        user_prompt = f"""下面是一部已写好分集剧本的微短剧。请根据现有剧本内容反推完整故事骨架，
要求忠实于已有剧情，不要另起炉灶改写故事主线。

## 基本信息
- 剧名：{title}
- 题材：{genre}
- 目标受众：{audience}
- 故事基调：{tone}
- 结局类型：{ending_type}
- 集数：{total_episodes}集
{extra_line}

{char_block}

## 分集剧本
{chr(10).join(episode_blocks) or "（暂无分集正文，请依据项目设定推断）"}

## 参考资料
{genre_guide[:1500]}

{paywall_design[:1200]}

{rhythm_curve[:1200]}

请生成以下内容，以 JSON 格式输出（字段必须齐全）：

{{
  "title_candidates": [
    {{"title": "{title}", "reason": "现有项目剧名"}},
    {{"title": "备选名1", "reason": "选择理由"}},
    {{"title": "备选名2", "reason": "选择理由"}}
  ],
  "logline": "一句话故事线（概括已有剧本）",
  "core_conflict": "核心冲突描述",
  "setting": {{
    "era": "时代背景",
    "location": "主要地点",
    "social_context": "社会环境描述"
  }},
  "three_act_structure": {{
    "act1": {{
      "episodes": "第1-{ep1}集",
      "core_events": "核心事件描述",
      "character_setup": "人物关系建立"
    }},
    "act2": {{
      "episodes": "第{ep1 + 1}-{ep2}集",
      "conflict_escalation": "冲突升级描述",
      "turning_points": "转折点列表"
    }},
    "act3": {{
      "episodes": "第{ep2 + 1}-{total_episodes}集",
      "climax": "终极对决描述",
      "resolution": "结局处理"
    }}
  }},
  "rhythm_curve": "用文字描述全剧节奏波形，标注高潮点、低谷点、付费卡点位置",
  "paywall_points": [
    {{"episode": 1, "type": "悬念型", "hook": "卡点悬念描述"}}
  ],
  "satisfaction_distribution": "全剧爽点分布规划",
  "inferred_from_scripts": true
}}"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.4,
            max_tokens=4096,
        )

        result = clean_think_tags(result)
        plan = extract_json(result)
        if isinstance(plan, dict):
            plan["inferred_from_scripts"] = True
        return plan

    async def generate_characters(
        self,
        story_plan: dict,
        total_episodes: int,
    ) -> dict:
        """生成角色体系（/characters 阶段）"""
        villain_design = load_knowledge("villain-design.md")

        user_prompt = f"""基于以下故事骨架，生成完整的角色体系。

## 故事骨架
{json.dumps(story_plan, ensure_ascii=False, indent=2)}

## 反派设计参考
{villain_design[:2000]}

## 年龄和外貌硬性规则
- 每个角色必须给出明确年龄或年龄段，不允许空泛写"青年/中年/老人"。
- 萌宝/幼儿园小朋友必须是儿童年龄，例如"5岁"、"6岁"，外貌必须是儿童，不得成人化。
- 婆婆、爷爷、奶奶、老太爷、老夫人必须是中老年或老年，必须写皱纹、白发/染发、富态/消瘦、年龄感等真实特征。
- 妈妈、父亲、家主、董事长、太太等必须符合身份年龄，不要统一写成20岁美女/帅哥。
- 反派可以有压迫感和辨识度，但不要把所有反派都写成高颜值模特。
- 外貌描述必须只写视觉元素：年龄感、身高体型、发型、五官、皮肤状态、服装、配饰、标志性特征。
- 如果角色身份和外貌冲突，以身份和年龄为准。例如"王淑芬（苏家婆婆）"应是55-65岁中老年女性，而不是年轻美女。

请生成角色体系，以 JSON 格式输出：

{{
  "characters": [
    {{
      "name": "角色名",
      "role_type": "protagonist|antagonist|supporting|minor",
      "age": "明确年龄或年龄段，如5岁、32岁、55-65岁、70岁左右",
      "appearance": "外貌描述（3-5句，只写视觉特征，必须体现age和身份）",
      "personality": ["性格关键词1", "关键词2", "关键词3"],
      "public_identity": "公开身份",
      "true_identity": "真实身份（如有反差）",
      "motivation": "核心动机",
      "core_conflict": "最大冲突点",
      "satisfaction_role": "在故事中承担什么爽点",
      "catchphrase": "口头禅或语言特征",
      "arc": "角色弧线概述"
    }}
  ],
  "relationships": "角色关系描述（文字描述即可）",
  "relationship_mermaid": "Mermaid 格式的关系图"
}}"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.85,
            max_tokens=8192,
        )

        result = clean_think_tags(result)
        return extract_json(result)

    async def generate_episode_outline(
        self,
        story_plan: dict,
        characters: dict,
        episode_number: int,
    ) -> str:
        """生成分集大纲"""
        user_prompt = f"""基于以下故事骨架和角色设定，生成第 {episode_number} 集的大纲。

## 故事骨架
{json.dumps(story_plan, ensure_ascii=False)[:1500]}

## 主要角色
{json.dumps(characters, ensure_ascii=False)[:1000]}

请输出第 {episode_number} 集的大纲，包含：
1. 集标题
2. 一句话概述
3. 本集主要事件（3-5个要点）
4. 本集爽点/钩子
5. 结尾悬念（引向下一集）
"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.85,
            max_tokens=2048,
        )
        return clean_think_tags(result)

    async def generate_episode_script(
        self,
        story_plan: dict,
        characters: dict,
        episode_number: int,
        outline: str,
        prev_episode_summary: str = "",
    ) -> str:
        """生成单集完整剧本"""
        hook_design = load_knowledge("hook-design.md")

        user_prompt = f"""请编写第 {episode_number} 集的完整剧本。

## 分集大纲
{outline}

## 故事骨架
{json.dumps(story_plan, ensure_ascii=False)[:800]}

## 主要角色
{json.dumps(characters, ensure_ascii=False)[:800]}

{"## 上一集回顾" + chr(10) + prev_episode_summary if prev_episode_summary else ""}

## 钩子设计参考
{hook_design[:1000]}

请按文学剧本格式输出，包含：
- 场景标题（INT./EXT. + 地点 + 时间）
- 景别标注（远景/全景/中景/近景/特写）
- 画面描述
- 角色台词（用角色名：台词格式）
- 动作/表情指示
- 音乐/音效提示
- 每个场景标注预估时长

连续性硬性要求：
- 第 {episode_number} 集必须承接上一集未解决冲突和人物情绪，不要重置人物关系
- 同一场景内动作必须连续，不能突然跳到另一个时间/位置而没有转场
- 每场戏标清 INT./EXT.、地点、时间，并保持服装、道具、手机/文件/门把手等关键物件前后一致
- 如果换场，必须用一句画面或音效交代过渡；不要让观众感觉镜头互不相关

总时长控制在 1-3 分钟。"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.85,
            max_tokens=4096,
        )
        return clean_think_tags(result)

    async def generate_episode_summary(
        self,
        episode_number: int,
        script_content: str,
    ) -> dict:
        """生成结构化跨集摘要，用于后续集的连贯性"""
        user_prompt = f"""请对以下第 {episode_number} 集剧本生成结构化摘要，用于后续集创作时保持连贯性。

## 剧本内容
{script_content[:3000]}

请以 JSON 格式输出摘要：

{{
  "episode_number": {episode_number},
  "title": "集标题",
  "one_line_summary": "一句话概述本集",
  "key_events": ["事件1", "事件2", "事件3"],
  "character_developments": [
    {{"character": "角色名", "change": "本集发生的变化"}}
  ],
  "unresolved_conflicts": ["未解决的冲突1", "未解决的冲突2"],
  "emotional_arc": "本集情绪走向（如：低谷→愤怒→反击）",
  "cliffhanger": "本集结尾悬念",
  "relationships_changed": ["关系变化描述"],
  "foreshadowing": ["伏笔/待回收的线索"]
}}"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=1500,
        )
        result = clean_think_tags(result)
        return extract_json(result)

    async def review_episode(
        self,
        episode_number: int,
        script_content: str,
    ) -> dict:
        """质量自检（/review 阶段）"""
        user_prompt = f"""请对以下第 {episode_number} 集剧本进行质量自检。

## 剧本内容
{script_content}

请按以下 5 个维度评分（每项 1-10 分），并以 JSON 格式输出：
连贯性评分必须严格检查：上一集承接、同集场景转场、角色行为因果、情绪递进、服装道具/地点/时间是否像真人拍戏一样连续。

{{
  "scores": {{
    "rhythm": {{"score": 0, "comment": "节奏评价"}},
    "satisfaction": {{"score": 0, "comment": "爽点评价"}},
    "dialogue": {{"score": 0, "comment": "台词评价"}},
    "format": {{"score": 0, "comment": "格式规范性评价"}},
    "continuity": {{"score": 0, "comment": "连贯性评价"}}
  }},
  "total_score": 0,
  "issues": [
    {{"severity": "严重|建议", "description": "问题描述", "suggestion": "修改建议"}}
  ],
  "overall_comment": "总评",
  "verdict": "通过|微调|需修改|需重写"
}}"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=2048,
        )

        result = clean_think_tags(result)
        review = extract_json(result)
        review["source"] = "ai_review"
        return review

    async def review_episode_editorially(
        self,
        *,
        episode_number: int,
        script_content: str,
        deterministic_report: dict,
        previous_summary: Optional[dict],
        story_plan: dict,
        episode_outline: Optional[str],
        characters: list,
    ) -> dict:
        """Return a strict six-dimension editorial evidence payload."""

        # 只审剧情正文：剧本尾部常附【本集完】【钩子设计】等说明段，混进正文会
        # 让模型把结尾读成「在总结已有悬念」，好剧本被误判 cliffhanger_missing。
        from ...services.editorial.episode_quality import strip_script_meta

        script_content = strip_script_meta(script_content)

        user_prompt = f"""请对第 {episode_number} 集的完整当前剧本做正式编辑审核。
你只提供维度分和可验证证据；总分、通过结论与确定性 blocker 的去留由服务器决定。
必须逐条核对确定性 finding，用剧本中的具体可见事件表示同意或反对；不得输出隐藏推理。

## 精确待审剧本（不得省略或换版）
{script_content}

## 服务器确定性证据
{json.dumps(deterministic_report, ensure_ascii=False, indent=2)}

## 上一集结构化摘要
{json.dumps(previous_summary, ensure_ascii=False, indent=2)}

## 故事计划与本集结果约束
{json.dumps(story_plan, ensure_ascii=False, indent=2)}

## 分集大纲与本集结果（不得偏离）
{episode_outline or "（未提供分集大纲）"}

## 角色设定与锁定信息
{json.dumps(characters, ensure_ascii=False, indent=2)}

仅输出下列 JSON 对象，六个维度必须且只能各出现一次。每维度 score 为 0-100 数字，evidence 必须是至少一条剧本证据的数组。
{{
  "scores": {{
    "opening_hook": {{"score": 0, "evidence": ["开场具体证据"]}},
    "pace": {{"score": 0, "evidence": ["节奏具体证据"]}},
    "conflict_payoff": {{"score": 0, "evidence": ["冲突与兑现具体证据"]}},
    "dialogue": {{"score": 0, "evidence": ["台词具体证据"]}},
    "continuity": {{"score": 0, "evidence": ["连续性具体证据"]}},
    "producibility": {{"score": 0, "evidence": ["可制作性具体证据"]}}
  }},
  "blockers": [{{"code": "stable_code", "dimension": "pace", "message": "问题", "evidence": ["证据"], "repair": "修复方向"}}],
  "warnings": [{{"code": "stable_code", "dimension": "dialogue", "message": "风险", "evidence": ["证据"], "repair": "修复方向"}}],
  "repair_targets": [{{"code": "stable_code", "instruction": "只修这一项", "impact": 0}}]
}}"""

        # 正式评审要求严格 JSON：思考型模型必须关 thinking，否则正文为空。
        _generate = getattr(self.provider, "generate_text_direct_answer", None) or self.provider.generate_text
        result = await _generate(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.2,
            # 思考型文本模型（如 MiniMax-M3）会先把预算烧在推理上，
            # 4096 会被 reasoning 吃光导致正文为空、finish=length。
            max_tokens=8192,
        )
        cleaned = clean_think_tags(result)
        # Formal evidence is intentionally stricter than the legacy agent
        # helpers.  ``extract_json`` repairs partial objects for creative
        # generation, but a repaired review could turn a provider failure into
        # trusted editorial evidence.  Preserve malformed text for the
        # normalization gate to reject fail-closed.
        try:
            payload = json.loads(cleaned)
        except (TypeError, json.JSONDecodeError):
            return {"raw_text": cleaned}
        return payload if isinstance(payload, dict) else {"raw_text": cleaned}

    async def rewrite_episode_from_findings(
        self,
        *,
        episode_number: int,
        script_content: str,
        findings: list,
        story_plan: dict,
        episode_outline: Optional[str],
        characters: list,
        previous_summary: Optional[dict],
    ) -> str:
        """Rewrite only the supplied blockers and highest-impact targets."""

        user_prompt = f"""请根据下列已筛选 finding，定向改写第 {episode_number} 集剧本。

## 当前完整剧本
{script_content}

## 仅允许修复的 blockers 与最高影响 repair targets
{json.dumps(findings, ensure_ascii=False, indent=2)}

## 故事计划
{json.dumps(story_plan, ensure_ascii=False, indent=2)}

## 分集大纲与本集结果（不得偏离）
{episode_outline or "（未提供分集大纲）"}

## 角色锁定
{json.dumps(characters, ensure_ascii=False, indent=2)}

## 上一集结构化摘要
{json.dumps(previous_summary, ensure_ascii=False, indent=2)}

硬性保留约束：
- 保留原定本集结果和主要因果，不改主线设定。
- 保留原角色阵容、身份、动机与关系，不新增角色。
- 保留原地点、服装、道具与其状态，不新增大场面。
- 保留跨集未解决状态、伏笔和情绪承接，不提前消解。
- 只修复上述 finding，保留剧本格式和集数。

直接输出改写后的完整剧本，不要解释，不要输出 JSON 或 Markdown 代码块。"""

        # 定向改写也是长文本严格输出：思考型模型同样要关 thinking。
        _generate = getattr(self.provider, "generate_text_direct_answer", None) or self.provider.generate_text
        result = await _generate(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.55,
            max_tokens=8192,
        )
        return clean_think_tags(result)

    async def polish_episode(
        self,
        episode_number: int,
        script_content: str,
        review_notes: str = "",
    ) -> str:
        """按短剧发布标准二次改写单集剧本"""
        hook_design = load_knowledge("hook-design.md")
        rhythm_curve = load_knowledge("rhythm-curve.md")
        satisfaction_matrix = load_knowledge("satisfaction-matrix.md")

        user_prompt = f"""请对第 {episode_number} 集短剧剧本做发布前二次改写。

## 原剧本
{script_content}

## 已有审核意见
{review_notes or "无"}

## 钩子/节奏/爽点参考
{hook_design[:800]}

{rhythm_curve[:800]}

{satisfaction_matrix[:800]}

改写目标：
1. 前 5 秒必须有强钩子，直接进入冲突或悬念
2. 台词更短、更口语、更适合演员念
3. 每 20-30 秒有一次情绪推进或信息反转
4. 至少保留 1 个明确爽点，结尾必须留追更钩子
5. 不改变主线设定，不新增难以拍摄的大场面
6. 保留文学剧本格式：场景标题、景别、画面描述、角色台词、动作/表情、音乐/音效、时长

请直接输出改写后的完整剧本，不要解释。"""

        result = await self.provider.generate_text(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.75,
            max_tokens=8192,
        )
        return clean_think_tags(result)
