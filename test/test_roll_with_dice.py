"""[판정/스탯]과 [NdM]을 한 멘션에 적으면 두 결과를 한 답글로 보낸다."""

import random

import pytest
from bot import main as main_module
from bot.main import MastodonBotListener
from test_bot_admin import _FakeMastodon, _make_notification
from test_bot_noncombat import _make_state

_ACCT = "user1"
_DICE_FACES = {6: 4, 100: 42}


@pytest.fixture
def mention(monkeypatch):
    """멘션 본문을 처리하고 (답글 목록, 기록된 커맨드 목록)을 돌려준다."""
    state = _make_state(_ACCT)
    logged: list[str] = []
    monkeypatch.setattr(
        main_module,
        "load_char_data",
        lambda spreadsheet, cache=None: (
            state.char_dict,
            state.name_dict,
            state.noncombat_char_dict,
        ),
    )
    monkeypatch.setattr(
        main_module,
        "_persist_noncombat_log",
        lambda state, info, ref: logged.append(info.command_text),
    )
    monkeypatch.setattr(random, "randint", lambda a, b: _DICE_FACES[b])
    mastodon = _FakeMastodon()
    listener = MastodonBotListener(mastodon, state, bot_acct="bot")

    def _mention(text: str) -> tuple[list[str], list[str]]:
        listener._process_notification(_make_notification(_ACCT, 1, 0, text))
        return [call["status"] for call in mastodon.status_post_calls], logged

    return _mention


@pytest.mark.parametrize(
    "text", ["[1d100] [판정/육체] 건넨다.", "건넨다. [판정/육체] [1d100]"]
)
def test_roll_and_dice_share_one_reply(mention, text):
    replies, logged = mention(text)

    assert len(replies) == 1
    lines = replies[0].splitlines()
    assert lines[0].endswith("◊ 1d100 → 「42」")
    assert lines[1].startswith("◊ 판정: ")
    assert logged == ["[1D100]", "[판정/육체]"]


def test_roll_alone_has_no_dice_line(mention):
    replies, logged = mention("[판정/육체]")

    assert len(replies) == 1
    assert "◊ 1d" not in replies[0]
    assert logged == ["[판정/육체]"]
