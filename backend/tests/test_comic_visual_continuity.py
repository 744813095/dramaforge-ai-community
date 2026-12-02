from app.services.comic.prompt_policy import (
    compose_positive_prompt,
    resolve_comic_prompt_policy,
)
from app.services.comic.recipes import get_recipe, list_recipes, merge_recipe_into_options
from app.services.comic.visual_director import (
    coverage_for_shot,
    get_director,
    list_directors,
    merge_director_into_options,
)


def test_shot_edit_replaces_previous_coverage_without_resetting_scene():
    policy = resolve_comic_prompt_policy(
        style="live", recipe_name="wuxia_combat",
        visual_director_name=None, enable_visual_director=True,
    )
    original = "来客迈进院门。"
    wide = compose_positive_prompt(original, policy, shot_type="全景")
    detail = compose_positive_prompt(wide, policy, shot_type="特写")
    assert original in detail
    assert coverage_for_shot("全景") not in detail
    assert detail.endswith(coverage_for_shot("特写"))
    assert compose_positive_prompt(detail, policy, shot_type="特写") == detail
    assert compose_positive_prompt(detail, policy, shot_type="自由景别") == compose_positive_prompt(original, policy)


def test_disabled_director_leaves_recipe_and_user_text():
    policy = resolve_comic_prompt_policy(
        style="live", recipe_name="wuxia_combat",
        visual_director_name="urban", enable_visual_director=False,
    )
    prompt = compose_positive_prompt("院门打开。", policy, shot_type="近景")
    assert prompt.startswith("院门打开。")
    assert get_recipe("wuxia_combat").positives[0] in prompt
    assert coverage_for_shot("近景") not in prompt


def test_saved_presets_resolve_and_manual_values_win():
    assert {option["name"] for option in list_recipes()} == {
        "xuanhuan", "dushi", "tianping", "xuanyi", "gufeng_tianyuan", "songdai_duanju", "wuxia_combat",
    }
    for option in list_recipes():
        assert get_director(option["name"]).name in {p["name"] for p in list_directors()}
    merged = merge_recipe_into_options("songdai_duanju", {"palette": ["群青"], "style": "manga"})
    assert merged["palette"] == ["群青"] and merged["style"] == "manga"
    assert merge_director_into_options("gufeng_tianyuan", {"lighting": "阴天"})["lighting"] == "阴天"
