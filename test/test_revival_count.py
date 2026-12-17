"""부활 횟수(revival_count)에 따른 상시 수치 효과 테스트.

부활 횟수는 GM이 "캐릭터" 시트에서 직접 관리하는 값이고, 봇은 배치 시점에
읽어 아래 세 가지에만 반영한다 — 받는 대미지 증가, 턴당 코스트, 이동 코스트.
"""

import pytest
from battle.core.battlefield_context import BattlefieldContext
from battle.core.command_processors import process_ally_command
from battle.core.commands.parser import parse_character_command
from battle.objects.define import (
    BattlefieldColumnIndex,
    CombatStatType,
    FactionType,
    ValueSourceType,
    ValueType,
)
from battle.objects.extensions import get_total_cost
from battle.objects.models import CharacterId
from battle.objects.skill.effects import SkillEffectDamage
from battle.objects.skill.models import SkillData
from battle.practice.context import PracticeBattlefieldContext
from battle.practice.define import PracticeBattleMode, SideType
from helpers import get_test_preset

_ATTACKER = CharacterId("Bearer")
_TARGET = CharacterId("Adversary")

_FIXED_DAMAGE = 30


def _damage_skill() -> SkillData:
    """받는 대미지 배율만 검증하도록 굴림 없는 고정 대미지 스킬을 쓴다."""
    return SkillData(
        id="Cost2Skill",
        target_rule="SkillTargetRuleNamed",
        target_count=1,
        cost=2,
        effects=[
            SkillEffectDamage(
                ValueSourceType.FIXED, _FIXED_DAMAGE, ValueType.INTEGER, None, None
            )
        ],
        description="",
    )


def _make_context(
    *,
    attacker_revival: int = 0,
    target_revival: int = 0,
    attacker_max_cost: int = 3,
) -> BattlefieldContext:
    context = BattlefieldContext(
        buff_dict={}, skill_dict={"Cost2Skill": _damage_skill()}
    )
    context.add_character(
        get_test_preset(
            _ATTACKER.name,
            max_cost=attacker_max_cost,
            revival_count=attacker_revival,
            skill_1_id="Cost2Skill",
        ),
        FactionType.ALLY,
        BattlefieldColumnIndex(3),
    )
    context.add_character(
        get_test_preset(_TARGET.name, revival_count=target_revival),
        FactionType.ENEMY,
        BattlefieldColumnIndex(3),
    )
    return context


def _run(context: BattlefieldContext, text: str):
    command = parse_character_command(_ATTACKER, text, context)
    assert command is not None
    return process_ally_command(context, command)


# ── 받는 대미지 페널티 ───────────────────────────────────────────────────────


def test_revival_increases_received_damage():
    """부활 횟수 × 10%만큼 받는 대미지가 늘어난다."""
    plain = _make_context(target_revival=0)
    _run(plain, f"[Cost2Skill/{_TARGET.name}]")
    plain_damage = 100 - plain.characters[_TARGET].status.curr_hp

    revived = _make_context(target_revival=2)
    _run(revived, f"[Cost2Skill/{_TARGET.name}]")
    revived_damage = 100 - revived.characters[_TARGET].status.curr_hp

    # 버프가 아니라 상시로 붙는 메커니즘이므로 고정 대미지에도 적용된다.
    assert plain_damage == _FIXED_DAMAGE
    assert revived_damage == 36  # 30 × (1 + 0.2)


def test_revival_penalty_absent_without_revival():
    """부활한 적이 없으면 페널티 modifier 자체가 붙지 않는다."""
    context = _make_context(target_revival=0)
    assert context.characters[_TARGET].status.revival_penalty is None


# ── 코스트 보정 (4회 이상) ───────────────────────────────────────────────────


def test_revival_4_increases_cost_per_turn():
    """부활 4회 이상이면 턴당 코스트가 +1 된다."""
    context = _make_context(attacker_revival=4, attacker_max_cost=3)
    status = context.characters[_ATTACKER].status
    assert status[CombatStatType.COST_PER_TURN] == 4
    assert status.remaining_cost == 4


def test_cost_per_turn_unchanged_below_threshold():
    """부활 3회까지는 턴당 코스트가 그대로다."""
    context = _make_context(attacker_revival=3, attacker_max_cost=3)
    assert context.characters[_ATTACKER].status[CombatStatType.COST_PER_TURN] == 3


def test_revival_4_increases_move_cost_per_move_part():
    """부활 4회 이상이면 이동 코스트가 이동 파트마다 +1 된다."""
    context = _make_context(attacker_revival=4)
    command = parse_character_command(_ATTACKER, "[이동/5 - 이동/6]", context)
    assert command is not None
    # 4열 → 5열(1) + 5열 → 6열(1) = 2, 이동 파트가 2개이므로 +2
    assert get_total_cost(command.parts, _ATTACKER, context) == 4


def test_move_cost_unchanged_below_threshold():
    """부활 3회까지는 이동 코스트가 그대로다."""
    context = _make_context(attacker_revival=3)
    command = parse_character_command(_ATTACKER, "[이동/5 - 이동/6]", context)
    assert command is not None
    assert get_total_cost(command.parts, _ATTACKER, context) == 2


# ── 대련 부활 페널티 감경 ────────────────────────────────────────────────────


def _practice_revival_damage(mode: PracticeBattleMode, target_revival: int) -> int:
    context = PracticeBattlefieldContext(
        buff_dict={}, skill_dict={"Cost2Skill": _damage_skill()}, mode=mode
    )
    context.add_character(
        get_test_preset(_ATTACKER.name, skill_1_id="Cost2Skill"),
        SideType.SIDE_1,
        BattlefieldColumnIndex(3),
    )
    context.add_character(
        get_test_preset(_TARGET.name, revival_count=target_revival),
        SideType.SIDE_2,
        BattlefieldColumnIndex(3),
    )
    hp_before = context.characters[_TARGET].status.curr_hp
    _run(context, f"[Cost2Skill/{_TARGET.name}]")
    return hp_before - context.characters[_TARGET].status.curr_hp


def test_practice_halves_revival_penalty():
    """대련에서는 부활 페널티가 절반(회당 +5%)만 붙는다."""
    assert _practice_revival_damage(PracticeBattleMode.PRACTICE, 2) == 33  # 30 × 1.1
    assert _practice_revival_damage(PracticeBattleMode.PRACTICE, 3) == 34  # 30 × 1.15


def test_practice_without_revival_is_unaffected():
    assert _practice_revival_damage(PracticeBattleMode.PRACTICE, 0) == _FIXED_DAMAGE


@pytest.mark.parametrize(
    "mode", [PracticeBattleMode.DUEL, PracticeBattleMode.INVESTIGATION]
)
def test_duel_and_investigation_keep_full_revival_penalty(mode: PracticeBattleMode):
    """결투와 상시전투는 본 전투와 같이 페널티를 전부 받는다."""
    assert _practice_revival_damage(mode, 2) == 36  # 30 × 1.2
