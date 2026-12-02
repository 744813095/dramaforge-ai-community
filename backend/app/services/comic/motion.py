"""分镜 movement + shot_type → 漫剧运镜参数（纯函数，无副作用）。v2 路由升级。

路由策略（仅产生 committed renderer 支持的类型）：
- 特写（close-up）→ push
- 近景/中近 → push
- 中景/全景 → pan（横摇）或 track（斜向），从 beat 反推方向
- 远景/大远景 → pull
- 俯拍/仰拍/鸟瞰 → pan
- 运镜文案（推/拉/摇/移/跟/固定）覆盖景别推断
- 兜底：static
"""
from typing import Optional


# movement 文案 → 运镜类型（最高优先级）
_MOVEMENT_MAP = {
    "推": "push",
    "拉": "pull",
    "摇": "pan",
    "移": "track",
    "跟": "track",
    "固定": "static",
    "固定机位": "static",
}

# shot_type → 默认运镜
_SHOT_TYPE_MAP = {
    "特写": "push",
    "近景": "push",
    "中近景": "push",
    "中景": "push",
    "全景": "pan",
    "远景": "pull",
    "大远景": "pull",
    "俯拍": "pan",
    "仰拍": "pan",
    "鸟瞰": "pan",
    "航拍": "track",
}


def movement_to_motion(
    movement: Optional[str],
    shot_type: Optional[str] = None,
    beat: Optional[str] = None,
) -> dict:
    """把分镜 movement + shot_type + beat 映射成运镜参数字典。

    v2 行为：
    1. 如果 movement 是显式运镜指令（推/拉/摇/移/跟），用 movement
    2. 否则按 shot_type 推断
    3. 都没匹配 → static（呼吸式推近）

    beat 参数当前保留位，未来可加 "action → track"、"reveal → pull" 等增强。
    """
    m = (movement or "").strip()
    st = (shot_type or "").strip()

    # 优先级 1：movement 显式指令，包括固定机位的兼容契约
    if m in _MOVEMENT_MAP:
        motion = {"type": _MOVEMENT_MAP[m]}
    elif st in _SHOT_TYPE_MAP:
        motion = {"type": _SHOT_TYPE_MAP[st]}
    else:
        motion = {"type": "static"}
    if (beat or "").strip().lower() == "hook" and motion["type"] == "static":
        return {"type": "push"}
    return motion
