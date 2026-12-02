"""分镜师 Agent — 从剧本生成分镜"""

import json
import re
from ..base import BaseAIProvider
from ..utils import clean_think_tags, extract_json


SYSTEM_PROMPT = """你是一位专业的短剧分镜师，擅长将剧本拆解为具体的拍摄镜头。

关键原则（必须严格遵守）：
1. 每个镜头只描述一个简单的画面/动作，不要描述镜头运动或多个动作
2. video_prompt 是给 AI 视频生成用的，只能生成 5 秒的单镜头片段
3. video_prompt 必须描述一个清晰的动作画面，不能只是静态特写
4. 画面描述简洁有力，1-2 句英文
5. 每个镜头时长 3-5 秒
6. 关键台词和动作要单独成镜
7. **镜头间必须有动作连续性**：每个镜头的起始状态必须是上一镜头的结束状态

video_prompt 写法要求：
- 必须有明确的人物全身或半身动作，不能只写一只手伸出来
- 必须描述画面中所有出现的人物，不能只写局部
- 不要写运镜（如"镜头上摇"、"特写到全景"）
- 不要写过于抽象的描述，要写具体的可视化画面
- **必须包含动作的起始状态**：让观众知道这个动作从哪里开始

镜头衔接的核心要求：
- 如果镜头1是"男主推门进入"，镜头2必须是"男主已经站在门内，环顾四周"
- 如果镜头1是"女主转身离开"，镜头2必须是"女主背影走向远处"或"男主看着女主离去"
- 如果镜头1是"两人对视"，镜头2必须是"其中一人开口说话"或"一人做出反应"
- **绝对禁止**：镜头1和镜头2之间出现"时间跳跃"或"位置跳跃"而无过渡

video_prompt 写法示例：
❌ 错误："Close-up of a butler trembling as a hand grips his wrist."（只有特写，看不到整体画面，没有动作）
✅ 正确："A man in black suit grabs a butler's wrist firmly, the butler flinches and his knees give way slightly."（完整人物+动作+反应）

❌ 错误："A hand reaches out from off-screen."（看不到人物，只有手）
✅ 正确："A tall man in black steps forward and grabs a butler's wrist with one hand, the butler winces in pain."（有人物有动作）

❌ 错误（无衔接）：镜头1: "A man pushes open a door." 镜头2: "A man sits at a desk reading."（时间跳跃，无过渡）
✅ 正确（有衔接）：镜头1: "A man pushes open a door and steps inside." 镜头2: "The man stands in the doorway, looking around the room steadily."（动作连续）

✅ 正确："A man in black casual clothes walks out of an airport exit, calmly scanning the crowd."（单人动作清晰）
✅ 正确："A little girl in white dress tugs at a man's clothes, looking up at him with anxious eyes."（双人有互动）
✅ 正确："A man in dark suit single-handedly lifts a bodyguard and throws him into a trash bin."（动作明确有力）
"""


VISUAL_JUMP_TOKENS = (
    "公寓",
    "家里",
    "酒店",
    "宴会厅",
    "电梯",
    "总监办公室",
    "陈总监办公室",
    "办公室门",
    "门缝",
    "门外",
    "门口",
    "大门",
    "推开",
    "关上门",
    "反锁",
    "锁上办公室门",
    "走廊",
    "墙角",
    "廊柱",
    "办公区边缘",
    "拐角",
    "技术部",
    "另一端",
    "另一侧",
    "另一角",
    "快步走向",
    "前往",
    "退出",
    "离开",
    "离开办公室",
    "由远及近",
    "镜头回到",
)


class StoryboardArtistAgent:
    """AI 分镜师"""

    def __init__(self, provider: BaseAIProvider):
        self.provider = provider

    async def generate_storyboards(
        self,
        script_content: str,
        episode_number: int,
        characters: str = "",
        scene_descriptions: str = "",
    ) -> dict:
        """从剧本生成分镜表"""
        scene_section = f"\n\n## 场景信息\n{scene_descriptions}" if scene_descriptions else ""
        user_prompt = f"""请将以下第 {episode_number} 集剧本拆解为分镜表。只保留最关键的 8-12 个镜头。

## 剧本内容
{script_content[:5200]}

## 角色信息
{characters[:1200]}{scene_section}

请以 JSON 格式输出分镜表。每个镜头像真人剧组拍摄的镜头表一样，必须记录“开头状态”和“结尾状态”，方便下一镜头接戏：

{{
  "storyboards": [
    {{
      "shot_number": 1,
      "shot_type": "中景",
	      "scene": "从剧本场景标题提取的地点/场景名，如公司会议室、陈总监办公室；如果场景信息中有匹配则填匹配场景名",
	      "description": "画面描述",
	      "dialogue": "台词（如有，没有填空字符串）",
	      "duration": 3.0,
	      "video_prompt": "English video prompt, concise",
	      "image_prompt": "English first-frame prompt for image-to-video, not a poster",
	      "characters": ["角色名1", "角色名2"],
	      "transition_from_prev": "描述本镜头如何从上一镜头衔接（第一个镜头填'开场'）",
	      "start_state": "本镜头第一帧的人物位置、姿态、道具状态",
	      "end_state": "本镜头最后一帧的人物位置、姿态、道具状态",
	      "continuity_anchor": "本镜头需要延续的场景、服装、道具、光线和情绪",
	      "prop_continuity": "需要连续出现的关键道具，没有填空字符串",
	      "shot_composition": "single 或 two_shot 或 group；如果镜头中有两人以上同框互动（对话、握手、对视等）填 two_shot 或 group，否则填 single"
	    }}
	  ]
	}}

要求：
- 输出 14-20 个关键镜头，**整集所有镜头 duration 相加必须落在 55-62 秒**（超过 65 秒机器直接拦，平台也拒收）；剧本后半段（转折、证据、结尾动作）必须留够镜头，宁多拍一两个，也不许把后半段压掉
- **事件覆盖（机器校验）**：剧本的每一处关键动作都要落在某个镜头里，允许合并、允许改写措辞，但不许跳过剧本开头第一个画面（含环境空镜）和结尾最后一个动作
- **台词保真（机器校验）**：dialogue 必须引用剧本原台词，可以截短，但不能换成同义句（例：剧本「你明明答应过我」不能写成「你明明也认得我」）
- **情绪不省略**：剧本里的哭、笑、发抖、咬牙等情绪时刻必须拍到，但用后面的自然反应词表达，不许整段删掉
- **开场节奏（机器校验）**：前 30 秒至少要落下 8 个镜头，前 8 镜时长写 3.0-3.5 秒，不要一上来就 5 秒长镜
- **一句一镜（机器校验）**：一个镜头的 dialogue 只能是同一个角色的一句台词、中文不超过 18 字；两个人的对话或多句话必须拆成多个镜头，不要把「甲说完乙接话」塞进同一镜
- 整集按真人剧组拍连续戏的方式设计：优先忠实剧本地点和事件，同一场景内必须连续，禁止每隔一两个镜头无理由换地点
- scene 字段必须使用剧本中的真实地点；允许最多 2 次剧情必需的“转场：”，例如从会议室进入总监办公室
- 至少 60% 镜头必须发生在同一主场景，同一主角服装、发型、妆容不能变；转场后必须重新建立新地点的桌面/门口/电脑/文件等关键空间关系
- 如果原剧本换场，只保留剧情必需转场；不要把会议室、办公室、门口危机等关键事件错误压缩成同一张桌子
- 主角必须作为视觉锚点尽量出现在每个镜头里，保持同一演员、同一服装、同一发型；配角和屏幕信息必须围绕主角的现场反应呈现
- 对于单人镜头（shot_composition=single），主角必须出现在画面前景或清晰三分之二侧身位置；禁止无意义地单独切到配角、电脑屏幕或人群
- 对于对话/互动镜头（shot_composition=two_shot/group），允许双人或多人同框：使用过肩镜头（over-the-shoulder）、双人中景（medium two-shot）、面对面构图；对话场景中两人必须同时出现在画面中，不要把对话拆成两个单人反应镜头
- 要像真人剧组拍连续戏一样，可以换景别和必要地点，但不能换视觉主体；所有信息都通过主角看见、听见、接过文件、看手机、看电脑、屏幕反光、门口声响或现场双人互动呈现
- video_prompt 用英文，必须包含画面中所有人物的完整描述和清晰动作
- 当 shot_composition=two_shot 或 group 时，video_prompt 必须描述画面中每个角色的位置、动作和互动关系，例如 "A woman in white blouse sits at a desk facing a man in dark suit who stands across the desk, they argue intensely"
- video_prompt 禁止只写局部（如"一只手"），必须写完整的人物在画面中
- video_prompt 禁止写静态特写，必须描述一个正在发生的动作或互动
- 不要在 video_prompt 中写运镜（镜头上摇、推进、拉远等），只写画面内容
- characters 字段填写该镜头中出现的角色名字（中文），必须是上面角色信息中的名字
- 每个镜头时长 3-5 秒
- **transition_from_prev** 必须明确说明本镜头的起始状态如何接续上一镜头的结束状态
- video_prompt 的开头必须体现 transition_from_prev 描述的起始状态
- start_state 必须能直接接上上一镜头 end_state；只有 transition_from_prev 明确写“转场：”时才允许换地点，转场后必须延续同一人物服装和上一镜情绪
- end_state 必须给下一镜头留下可接续的明确动作结果
- continuity_anchor 必须写清楚：同一演员、同一服装、同一场景布局、同一光线、同一道具位置、同一情绪
- image_prompt 必须是该镜头第一帧画面，不要写角色证件照、海报、封面、宣传照
- 如果剧本换场，判断是否是剧情必需；必需转场要写“转场：承接上一镜头结尾，进入新地点”，非必需信息才压缩成当前地点里的电脑屏幕、手机信息、文件、屏幕反光或现场互动
- 不要为了表现信息而切到无关环境、无关路人、抽象素材或宣传片画面；每个镜头都必须像同一场戏里的相邻镜头
- 禁止把相邻镜头写成彼此独立的主体，例如“陈总监独自站在屏幕前”“王丽单独鼓掌”“电脑屏幕特写”；必须改成“主角在当前剧情地点里看见/听见/反应到这些信息”
- **重要：至少 30% 的镜头必须是 two_shot 或 group（双人/多人同框）**，尤其是以下场景必须用 two_shot：
  (a) 有台词的对话场景——两人必须同时在画面中，使用过肩镜头或面对面中景
  (b) 角色之间有肢体互动的场景——如推搡、递东西、握手、偷看等
  (c) 角色对峙或情感冲突场景——如质问、争吵、眼神交锋
  当 shot_composition=two_shot 时，video_prompt 必须同时描述两个角色的位置、动作和互动关系
  禁止把对话场景拆成两个单人反应镜头
- 禁止黑屏字幕、字幕卡、纯文字画面、宣传片画面；所有信息都必须通过真人表演、道具和现场动作表达
- 面部表情必须自然克制，description（中文画面描述）和 video_prompt（英文视频提示）中均禁止使用过度夸张的表情词汇，例如中文的「脸色煞白」「瞳孔骤缩」「面如死灰」「瞪大双眼」「目瞪口呆」「咬牙切齿」「五官扭曲」以及英文的 teary eyes、cold sharp eyes、grimacing、wide-eyed terror 等；用自然反应替代，例如中文的「脸色微变」「神情紧张」「表情严肃」「略显不安」以及英文的 anxious、calm、nervous、surprised、focused、determined，避免 AI 生成时脸部扭曲变形
- 必须输出完整的 JSON，不要截断"""

        retry_note = ""
        parsed: dict = {}
        # 分镜是长文本严格 JSON 输出：思考型模型（MiniMax-M3）必须关 thinking，
        # 否则推理会吃掉全部预算，正文为空、finish_reason=length。
        _generate = getattr(self.provider, "generate_text_direct_answer", None) or self.provider.generate_text
        for attempt in range(3):
            result = await _generate(
                system_prompt=SYSTEM_PROMPT,
                user_prompt=user_prompt + retry_note,
                temperature=0.55 if attempt else 0.7,
                max_tokens=12288,
            )

            result = clean_think_tags(result)
            parsed = extract_json(result)
            storyboards = parsed.get("storyboards") if isinstance(parsed, dict) else None
            if not storyboards:
                return parsed

            violations = self._continuity_violations(storyboards) + self._budget_violations(storyboards)
            if not violations:
                return parsed
            retry_note = (
                "\n\n## 上一次输出违规，必须重写\n"
                + "\n".join(f"- {item}" for item in violations)
                + "\n请重新输出完整 JSON。不要解释，不要沿用违规分镜。"
            )

        return parsed

    @staticmethod
    def _budget_violations(storyboards: list[dict]) -> list[str]:
        """镜头数和总时长是硬预算：模型只要超了就必须重写，不能靠门禁兜。"""
        violations: list[str] = []
        count = len(storyboards)
        total = 0.0
        for item in storyboards:
            try:
                total += float(item.get("duration") or 0)
            except (TypeError, ValueError):
                continue
        if count > 20:
            violations.append(f"镜头数 {count} 个，超过 20 个上限：必须合并相邻镜头，收敛到 14-20 个")
        if total > 62:
            violations.append(f"总时长 {total:.1f} 秒，超过 62 秒预算：必须压缩到 55-62 秒")
        return violations

    @staticmethod
    def _continuity_violations(storyboards: list[dict]) -> list[str]:
        scenes = []
        transition_count = 0
        black_card_shots = []
        visual_jump_shots = []
        previous_scene = ""
        for item in storyboards:
            scene = str(item.get("scene") or "").strip()
            if scene:
                scenes.append(scene)
            transition = str(item.get("transition_from_prev") or "")
            if transition.startswith("转场"):
                transition_count += 1
            text = " ".join(
                str(item.get(key) or "")
                for key in ("description", "video_prompt", "image_prompt", "dialogue")
            )
            lowered = text.lower()
            if any(
                token in lowered
                for token in ("黑屏", "字幕", "字幕卡", "白色字幕", "纯文字", "black screen", "title card", "subtitle card", "white text")
            ):
                black_card_shots.append(str(item.get("shot_number") or "?"))
            has_jump_token = any(token in text for token in VISUAL_JUMP_TOKENS)
            is_explicit_transition = transition.startswith("转场") or bool(previous_scene and scene and scene != previous_scene)
            if has_jump_token and not is_explicit_transition:
                visual_jump_shots.append(str(item.get("shot_number") or "?"))
            if scene:
                previous_scene = scene

        violations = []
        unique_scenes = list(dict.fromkeys(scenes))
        if len(unique_scenes) > 3:
            violations.append(f"scene 字段出现 {len(unique_scenes)} 个地点：{', '.join(unique_scenes[:6])}；最多保留 3 个剧情必需地点")
        if transition_count > 2:
            violations.append(f"转场镜头 {transition_count} 个；最多 2 个剧情必需转场，其余改成同一场景内连续动作")
        if black_card_shots:
            violations.append(f"出现黑屏/字幕卡/纯文字镜头：{', '.join(black_card_shots)}；必须改成真人现场动作")
        if visual_jump_shots:
            violations.append(
                f"出现容易让视频无因果换景的空间词：镜头 {', '.join(visual_jump_shots[:8])}；只有剧情必需地点变化可写转场，其余改成当前地点里的电脑、手机、文件和现场互动"
            )
        return violations
