import pytest
from bot.load_data import (
    deactivate_special_daily_quest_text,
    load_daily_quest_pools,
    load_daily_quest_result_messages,
)

_QUEST_ROWS = [
    [
        "client_name",
        "quest_content",
        "quest_content_active",
        "quest_content_special_for",
    ],
    ["이름", "일반", True, ""],
    ["", "", "", ""],
    ["", "꺼짐", False, "user1"],
    ["", "전용", True, "user1"],
    ["", "공용", True, "user1,user2"],
]
_RESULT_ROWS = [
    ["success_type", "message", "active", "special_for"],
    ["성공", "일반", True, ""],
    ["성공", "전용", True, "user1"],
]


class _FakeWorksheet:
    def __init__(self, rows):
        self._rows = rows

    def get_all_records(self, value_render_option=None):
        header, *rows = self._rows
        return [dict(zip(header, row)) for row in rows]

    def row_values(self, row):
        return self._rows[row - 1]


class _FakeSpreadsheet:
    def __init__(self, fail=False):
        self.writes = []
        self._fail = fail

    def worksheet(self, name):
        return _FakeWorksheet(
            {"일일 의뢰": _QUEST_ROWS, "일일 의뢰 결과 메시지": _RESULT_ROWS}[name]
        )

    def values_batch_update(self, body):
        if self._fail:
            raise RuntimeError("429")
        self.writes += [(d["range"], d["values"]) for d in body["data"]]


@pytest.fixture(autouse=True)
def _production(monkeypatch):
    monkeypatch.setenv("MASTODON_API_BASE_URL", "https://example.com")


def test_special_quest_is_turned_off_at_its_sheet_row():
    """빈 행과 꺼진 행을 건너뛰어도 행 번호가 밀리지 않는다."""
    db = _FakeSpreadsheet()
    general, special, shared = load_daily_quest_pools(db).quest_contents

    deactivate_special_daily_quest_text(db, general)
    deactivate_special_daily_quest_text(db, shared)
    assert db.writes == []

    deactivate_special_daily_quest_text(db, special)
    assert db.writes == [("'일일 의뢰'!C5", [[False]])]


def test_special_result_message_is_turned_off():
    db = _FakeSpreadsheet()
    general, special = load_daily_quest_result_messages(db)

    deactivate_special_daily_quest_text(db, general)
    deactivate_special_daily_quest_text(db, special)

    assert db.writes == [("'일일 의뢰 결과 메시지'!C3", [[False]])]


def test_test_instance_leaves_the_shared_sheet_alone(monkeypatch):
    monkeypatch.setenv("MASTODON_API_BASE_URL", "https://test.xetead.quest")
    db = _FakeSpreadsheet()

    deactivate_special_daily_quest_text(db, load_daily_quest_result_messages(db)[1])

    assert db.writes == []


def test_write_failure_does_not_raise():
    db = _FakeSpreadsheet(fail=True)

    deactivate_special_daily_quest_text(db, load_daily_quest_result_messages(db)[1])
