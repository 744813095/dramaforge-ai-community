from app.api.video import _clean_spoken, _clean_caption


def test_strip_stage_direction_and_speaker():
    assert _clean_spoken("陈总监：「（声音发颤）这方案…」") == "这方案…"
    assert _clean_caption("陈总监：「（声音发颤）这方案…」") == "这方案…"


def test_strip_speaker_with_parenthetical_name():
    assert _clean_spoken("门外女声（王丽）：「陈总，我落了份文件。」") == "陈总，我落了份文件。"


def test_no_speaker_kept_intact():
    assert _clean_spoken("就三个字——快、准、狠！") == "就三个字——快、准、狠！"


def test_half_width_paren_and_quotes():
    assert _clean_spoken('王丽:"就是！"') == "就是！"


def test_empty():
    assert _clean_spoken("") == ""
    assert _clean_spoken(None) == ""
