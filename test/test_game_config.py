import os

os.environ.setdefault("ADMIN_MASTODON_ID", "test-admin")
os.environ.setdefault("WORLD_MASTODON_ID", "test-world")

from dataclasses import asdict  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402
from bot import load_data  # noqa: E402
from bot import main as main_module  # noqa: E402
from bot.load_data import load_char_data, load_game_config  # noqa: E402
from bot.sheet_cache import SheetCache  # noqa: E402
from test_sheet_cache import _FakeSpreadsheet  # noqa: E402
from utils import game_config  # noqa: E402
from utils.game_config import GameConfig, parse_config_rows  # noqa: E402


def _rows(**overrides) -> list[dict]:
    """모든 key가 기본값으로 채워진 시트. overrides는 그 행의 value를 바꾼다."""
    return [
        {"key": key, "value": overrides.get(key, value), "value_test": ""}
        for key, value in asdict(GameConfig()).items()
    ]


def test_sheet_values_replace_defaults():
    config, problems = parse_config_rows(
        _rows(attack_dice_count=3, practice_temp_hp_percent=70.0),
        use_test_values=False,
    )

    assert config == GameConfig(attack_dice_count=3, practice_temp_hp_percent=70)
    assert problems == []


@pytest.mark.parametrize(("use_test_values", "expected"), [(True, 5), (False, 3)])
def test_test_value_is_used_only_by_test_instance(use_test_values, expected):
    rows = _rows(attack_dice_count=3)
    rows[0]["value_test"] = 5

    config, _ = parse_config_rows(rows, use_test_values=use_test_values)

    assert config.attack_dice_count == expected


def test_blank_test_value_falls_back_to_value():
    config, _ = parse_config_rows(_rows(attack_dice_count=3), use_test_values=True)

    assert config.attack_dice_count == 3


@pytest.mark.parametrize("raw", ["", "abc", 0, 21, 2.5, True])
def test_invalid_value_uses_default_and_keeps_the_rest(raw):
    config, problems = parse_config_rows(
        _rows(attack_dice_count=raw, keyword_boost_hp_cost=30), use_test_values=False
    )

    assert config == GameConfig(keyword_boost_hp_cost=30)
    assert len(problems) == 1
    assert problems[0].startswith("attack_dice_count:")


def test_missing_unknown_and_duplicate_rows_are_reported():
    rows = _rows()
    del rows[0]
    rows += [{"key": "typo", "value": 1}, {**rows[0], "value": 1}, {"key": ""}]

    config, problems = parse_config_rows(rows, use_test_values=False)

    assert config == GameConfig()
    assert len(problems) == 3


def _cache(spreadsheet: _FakeSpreadsheet) -> SheetCache:
    return SheetCache(
        spreadsheet,
        worksheet_factory=lambda props: spreadsheet._worksheets[props["title"]],
    )


def _sheets(**overrides) -> dict[str, list[list]]:
    return {
        "캐릭터": [["name", "mastodon_id"]],
        "에너미": [["name", "mastodon_id"]],
        "config": [
            ["key", "value", "value_test"],
            *[list(row.values()) for row in _rows(**overrides)],
        ],
    }


def test_config_is_read_in_the_same_request_as_characters():
    """멘션마다 읽어도 API 호출이 늘지 않아야 한다."""
    spreadsheet = _FakeSpreadsheet(_sheets(attack_dice_count=3))
    cache = _cache(spreadsheet)

    load_char_data(spreadsheet, cache=cache)
    config, problems = load_game_config(spreadsheet, cache=cache)

    assert (config.attack_dice_count, problems) == (3, [])
    assert len(spreadsheet.values_batch_get_calls) == 1
    assert all(ws.get_values_call_count == 0 for ws in spreadsheet._worksheets.values())


def test_missing_sheet_uses_defaults_with_a_problem():
    spreadsheet = _FakeSpreadsheet({"캐릭터": [["name"]]})

    config, problems = load_game_config(spreadsheet, cache=_cache(spreadsheet))

    assert config == GameConfig()
    assert len(problems) == 1


def test_read_failure_keeps_the_values_in_use(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise RuntimeError

    in_use = GameConfig(attack_dice_count=4)
    game_config.apply(in_use)
    monkeypatch.setattr(main_module, "load_game_config", _fail)

    state = SimpleNamespace(spreadsheet=None, sheet_cache=None)
    assert main_module.reload_game_config(state) == []
    assert game_config.current() == in_use


def test_same_problems_are_reported_once():
    posts: list[str] = []
    mastodon = SimpleNamespace(
        status_post=lambda text, **kwargs: posts.append(text) or {"id": len(posts)}
    )
    listener = main_module.MastodonBotListener(mastodon, SimpleNamespace(), "bot")

    listener._report_config_problems(["가"])
    listener._report_config_problems(["가"])
    assert len(posts) == 1

    listener._report_config_problems([])
    listener._report_config_problems(["가"])
    assert len(posts) == 2


def test_instance_decides_which_column_to_read(monkeypatch):
    sheets = _sheets(attack_dice_count=3)
    sheets["config"][1][2] = 5
    monkeypatch.setattr(load_data, "is_test_instance", lambda: True)
    spreadsheet = _FakeSpreadsheet(sheets)

    config, _ = load_game_config(spreadsheet, cache=_cache(spreadsheet))

    assert config.attack_dice_count == 5
