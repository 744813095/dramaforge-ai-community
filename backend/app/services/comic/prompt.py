"""漫画分镜图提示词包装：把分镜画面描述套上统一画风词，保证跨镜画风一致。"""

COMIC_STYLES = {
    "manga": "日式漫画风格, 精细线稿, 网点阴影, 高对比黑白, 戏剧性分镜构图",
    "manhua": "国漫彩漫风格, 鲜明色彩, 干净线条, 赛璐璐上色, 电影感光影",
    "realistic": "写实插画风格, 厚涂质感, 电影级打光, 细腻质感",
    "live": (
        "真人实拍电影剧照, photorealistic cinematic still, 真实皮肤纹理, "
        "电影级打光, 浅景深, 真实电影摄影质感, 绝对不要漫画不要插画不要动画风格"
    ),
}
_DEFAULT = "manga"


def build_comic_image_prompt(base: str, style: str = _DEFAULT, *, landscape: bool = False) -> str:
    """base=分镜画面描述；style=画风预设键。返回拼好的出图提示词。"""
    if not base or not base.strip():
        raise ValueError("画面描述不能为空")
    style_kw = COMIC_STYLES.get(style, COMIC_STYLES[_DEFAULT])
    composition = "横构图" if landscape else "竖构图"
    return f"{base.strip()}, {style_kw}, {composition}"
