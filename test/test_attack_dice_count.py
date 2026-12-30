import pytest
from battle.practice.context import PracticeBattlefieldContext
from battle.practice.define import PracticeBattleMode
from bot.session import BattleSession
from utils.game_config import GameConfig, apply


def test_running_main_battle_follows_config_change():
    context = BattleSession({}, {}).context
    apply(GameConfig(attack_dice_count=3))

    assert context.milestone_n == 3


@pytest.mark.parametrize("mode", list(PracticeBattleMode))
def test_running_practice_follows_config_change(mode):
    context = PracticeBattlefieldContext({}, {}, mode=mode)
    apply(GameConfig(attack_dice_count=3))

    assert context.milestone_n == 3


def test_explicit_dice_count_is_not_overridden_by_config():
    context = PracticeBattlefieldContext({}, {}, milestone_n=0)
    apply(GameConfig(attack_dice_count=3))

    assert context.milestone_n == 0
