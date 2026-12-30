import pytest
from bot.load_data import load_daily_quest_pools
from spreadsheets.models.quest import DailyQuestContentData


class _FakeSpreadsheet:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def worksheet(self, name):
        assert name == "일일 의뢰"
        return self

    def get_all_records(self, value_render_option=None):
        return self._rows


def _row(category="", name="", content="", active=True, **extra) -> dict:
    return {
        "client_category": category,
        "client_category_active": active,
        "client_name": name,
        "client_name_active": active,
        "quest_content": content,
        "quest_content_active": active,
        **extra,
    }


def test_special_for_applies_only_to_quest_content():
    """같은 행의 client_category/client_name은 캐릭터 조건과 무관하게 남는다."""
    pools = load_daily_quest_pools(
        _FakeSpreadsheet(
            [
                _row("분류1", "이름1", "전용", quest_content_special_for="user1,user2"),
                _row("분류2", "", "일반", quest_content_special_for=""),
                _row("꺼짐", "꺼짐", "꺼짐", active=False),
            ]
        )
    )

    assert pools.client_categories == ["분류1", "분류2"]
    assert pools.client_names == ["이름1"]
    assert pools.quest_contents == [
        DailyQuestContentData("전용", ("user1", "user2")),
        DailyQuestContentData("일반"),
    ]


def test_sheet_without_special_for_column():
    pools = load_daily_quest_pools(_FakeSpreadsheet([_row("분류", "이름", "내용")]))

    assert pools.quest_contents == [DailyQuestContentData("내용")]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", 1), (None, 1), (3, 3), (3.0, 3), ("2", 2), (-1, 1), (1.5, 1), ("많이", 1)],
)
def test_weight_column(raw, expected):
    pools = load_daily_quest_pools(
        _FakeSpreadsheet([_row(content="내용", quest_content_weight=raw)])
    )

    assert pools.quest_contents == [DailyQuestContentData("내용", weight=expected)]


def test_zero_weight_quest_is_not_drawn():
    pools = load_daily_quest_pools(
        _FakeSpreadsheet([_row(content="내용", quest_content_weight=0)])
    )

    assert pools.quest_contents == []
