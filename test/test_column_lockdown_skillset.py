"""열 구역 스킬셋 통합 테스트. 시트 행 그대로 from_dict()를 거쳐 로드한다.

- 패시브: 공격할 때마다 [Guard]를 1스택, 적이 [Lockdown] 열에서 [Lockdown]이 없는
  열로 넘어갈 때마다 2스택 얻는다(최대 10). 트리거는 "행동 시"이고, 이탈 스택은
  버프 모디파이어가 자기 타이밍(적 이동 시)으로 받는다. [Guard]는 스택당 받는 대미지 3% 감소, 스택당 계수 +20%p.
- 코스트 2 스킬: 서로 다른 열 3개를 지정해 그 열의 적에게 공격 굴림 170%를 주고,
  적 전원에게 열마다 2턴간 [Lockdown: X열]을 건다. 세 열이 서로 붙어 있지 않으면
  만료 계수 +50%p.
- [Lockdown]: 만료 때 그 열에 있으면 부여자 공격 굴림 × (200% + 스택당 20%p)를
  입고, 부여자의 [Guard]가 모두 사라진다.
- 코스트 3 스킬: [Guard]를 전부 소모해 공격 굴림 × (100% + 스택당 20%p).
"""

import pytest

from battle.core.battlefield_context import BattlefieldContext
from battle.core.commands.admin import ChangePhaseCommand
from battle.core.commands.define import RoundPhaseType
from battle.core.commands.parser import parse_character_command
from battle.core.round_manager import RoundManager
from battle.exceptions import CommandValidationError
from battle.objects.buff.buff_base import BuffAddData
from battle.objects.buff.buffs.buff_column_lockdown import (
    BuffColumnLockdown,
    count_lockdown_exits,
)
from battle.objects.buff.models import BuffData, PassiveBuffData
from battle.objects.define import ActionType, BattlefieldColumnIndex, FactionType
from battle.objects.models import CharacterId
from battle.objects.passive_skill.models import PassiveSkillData
from battle.objects.skill.models import SkillData
from helpers import get_test_preset

CASTER = CharacterId("Caster")
FOE = CharacterId("Foe")
ATK = 10


def _buff_row(**overrides) -> BuffData:
    row = {
        "duration_turn_value": "",
        "duration_count_value": "",
        "duration_count_deduct_condition": "",
        "value_0": "",
        "value_type_0": "",
        "condition": "",
        "condition_value": "",
        "max_stack": "",
        "reference_buff_id": "",
    }
    row.update(overrides)
    return BuffData.from_dict(row)


def _buff_dict() -> dict[str, BuffData]:
    return {
        "Guard": _buff_row(
            id="Guard",
            buff_name="BuffReceivedDamagePerStack",
            type="버프",
            value_0=-3,
            value_type_0="퍼센트",
            value_1=20,
            max_stack=10,
            description="스택당 받는 대미지가 3% 감소한다.",
        ),
        "Lockdown": _buff_row(
            id="Lockdown",
            buff_name="BuffColumnLockdown",
            type="디버프",
            duration_turn_value=2,
            value_0=200,
            value_type_0="퍼센트",
            reference_buff_id="Guard",
            description="",
        ),
    }


def _passive_skill_dict() -> dict[str, PassiveSkillData]:
    passive_buffs = {
        "ExitStack": PassiveBuffData.from_dict(
            {
                "id": "ExitStack",
                "buff_name": "BuffLockdownExitStack",
                "value_0": 2,
                "value_type_0": "정수",
                "condition": "",
                "condition_value": "",
                "description": "",
                "reference_buff_id": "Guard",
            }
        ),
    }
    return {
        "PassiveSkill": PassiveSkillData.from_dict(
            {
                "id": "PassiveSkill",
                "trigger": "행동 시",
                "target_type": "자신",
                "buff_id": "ExitStack",
                "effect_0": "SkillEffectAddBuff",
                "buff_id_0": "Guard",
                "description": "",
            },
            passive_buffs,
        ),
    }


def _skill_dict() -> dict[str, SkillData]:
    return {
        "Cost2Skill": SkillData.from_dict(
            {
                "id": "Cost2Skill",
                "target_rule": "SkillTargetRuleDistinctColumns",
                "target_count": 3,
                "cost": 2,
                "effect_0": "SkillEffectDamage",
                "value_source_0": "공격 굴림값",
                "value_0": 170,
                "value_type_0": "퍼센트",
                "effect_1": "SkillEffectAddColumnLockdown",
                "value_1": 50,
                "value_type_1": "퍼센트",
                "buff_id_1": "Lockdown",
                "description": "",
            }
        ),
        "Cost3Skill": SkillData.from_dict(
            {
                "id": "Cost3Skill",
                "target_rule": "SkillTargetRuleNamed",
                "target_count": 1,
                "cost": 3,
                "effect_0": "SkillEffectDamageConsumingHolderStack",
                "value_0": 100,
                "value_type_0": "퍼센트",
                "buff_id_0": "Guard",
                "description": "",
            }
        ),
    }


def _setup(foe_column: int = 2) -> tuple[BattlefieldContext, RoundManager]:
    ctx = BattlefieldContext(
        buff_dict=_buff_dict(),
        skill_dict=_skill_dict(),
        passive_skill_dict=_passive_skill_dict(),
        milestone_n=0,
    )
    manager = RoundManager(ctx)
    manager.process_command(
        ChangePhaseCommand(
            type_=ActionType.ADMIN, target_phase=RoundPhaseType.ALLY_ACTION
        )
    )
    ctx.add_character(
        get_test_preset(
            CASTER.name,
            atk=ATK,
            attack_range=2,
            max_hp=1000,
            skill_1_id="Cost2Skill",
            skill_2_id="Cost3Skill",
            passive_skill_id="PassiveSkill",
        ),
        FactionType.ALLY,
        BattlefieldColumnIndex(2),
    )
    ctx.add_character(
        get_test_preset(FOE.name, atk=ATK, max_hp=1000),
        FactionType.ENEMY,
        BattlefieldColumnIndex(foe_column),
    )
    return ctx, manager


def _run(ctx, manager, user: CharacterId, command: str):
    parsed = parse_character_command(user, command, ctx)
    assert parsed is not None
    return manager.process_command(parsed)


def _end_round(manager: RoundManager) -> None:
    manager.to_phase(RoundPhaseType.ENEMY_POST_ACTION)
    manager.to_phase(RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY)
    manager.to_phase(RoundPhaseType.ENEMY_PRE_ACTION)


def _lost(ctx, who: CharacterId) -> int:
    return 1000 - ctx.characters[who].status.curr_hp


def _guard(ctx) -> int:
    return ctx.get_buff_stack(CASTER, "Guard")


def _lockdowns(ctx) -> list[BuffColumnLockdown]:
    return [
        b
        for b in ctx.buff_container.get_buffs_by(FOE, None)
        if isinstance(b, BuffColumnLockdown)
    ]


def _set_guard(ctx, amount: int) -> None:
    ctx.buff_container.add(
        BuffAddData(
            given_by=CASTER, applied_to=CASTER, buff_id="Guard", stack_value=amount
        )
    )


class TestCast:
    def test_damages_foes_in_designated_columns_and_locks_every_column(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[Cost2Skill/2/3/4]")
        assert _lost(ctx, FOE) == 17
        assert sorted(b.column for b in _lockdowns(ctx)) == [1, 2, 3]

    def test_foe_outside_columns_takes_no_cast_damage_but_is_locked(self):
        ctx, manager = _setup(foe_column=4)
        _run(ctx, manager, CASTER, "[Cost2Skill/1/2/3]")
        assert _lost(ctx, FOE) == 0
        assert len(_lockdowns(ctx)) == 3

    @pytest.mark.parametrize("command", ["[Cost2Skill/2/2/3]", "[Cost2Skill/2/3]"])
    def test_requires_three_distinct_columns(self, command):
        ctx, manager = _setup()
        with pytest.raises(CommandValidationError):
            _run(ctx, manager, CASTER, command)

    def test_empty_column_out_of_range_is_rejected(self):
        ctx, manager = _setup(foe_column=2)
        with pytest.raises(CommandValidationError):
            _run(ctx, manager, CASTER, "[Cost2Skill/3/4/6]")


class TestExpiry:
    def test_fires_after_two_rounds_and_clears_stacks(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[Cost2Skill/2/3/4]")
        _set_guard(ctx, 3)
        _end_round(manager)
        assert _lost(ctx, FOE) == 17
        manager.to_phase(RoundPhaseType.ALLY_ACTION)
        _end_round(manager)
        # 시전으로 1스택 + 3스택: 10 × (200 + 4 × 20)% = 28
        assert _lost(ctx, FOE) == 17 + 28
        assert _guard(ctx) == 0
        assert _lockdowns(ctx) == []

    def test_spread_columns_add_bonus(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[Cost2Skill/1/3/5]")
        _end_round(manager)
        manager.to_phase(RoundPhaseType.ALLY_ACTION)
        _end_round(manager)
        # 10 × 170% + 10 × (200 + 50 + 1 × 20)%
        assert _lost(ctx, FOE) == 17 + 27

    def test_no_damage_when_foe_left_the_columns(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[Cost2Skill/2/3/4]")
        _end_round(manager)
        _run(ctx, manager, FOE, "[이동/5]")
        manager.to_phase(RoundPhaseType.ALLY_ACTION)
        _end_round(manager)
        assert _lost(ctx, FOE) == 17

    def test_recast_on_same_column_keeps_both_instances(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[Cost2Skill/2/3/4]")
        _end_round(manager)
        manager.to_phase(RoundPhaseType.ALLY_ACTION)
        _run(ctx, manager, CASTER, "[Cost2Skill/2/3/4]")
        assert len(_lockdowns(ctx)) == 6
        _end_round(manager)
        # 시전 두 번(2스택) + 첫 구역 만료 한 번: 10 × (200 + 2 × 20)%
        assert _lost(ctx, FOE) == 17 * 2 + 24
        assert len(_lockdowns(ctx)) == 3


class TestExitStacks:
    def test_leaving_lockdown_gives_two_stacks(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[Cost2Skill/2/3/4]")
        _end_round(manager)
        _run(ctx, manager, FOE, "[이동/5]")
        # 시전 1 + 이탈 2
        assert _guard(ctx) == 3

    def test_passing_through_spread_columns_counts_each_exit(self):
        ctx, manager = _setup(foe_column=0)
        _run(ctx, manager, CASTER, "[Cost2Skill/1/3/5]")
        _end_round(manager)
        _run(ctx, manager, FOE, "[이동/4]")
        # 시전 1 + 0→1, 2→3 두 번 빠져나간다
        assert _guard(ctx) == 5

    def test_moving_inside_lockdown_gives_nothing(self):
        ctx, manager = _setup(foe_column=1)
        _run(ctx, manager, CASTER, "[Cost2Skill/2/3/4]")
        _end_round(manager)
        _run(ctx, manager, FOE, "[이동/4]")
        assert _guard(ctx) == 1

    @pytest.mark.parametrize(
        ("columns", "start", "end", "exits"),
        [
            ({1, 2, 3}, 2, 5, 1),
            ({0, 2, 4}, 0, 5, 3),
            ({0, 2, 4}, 5, 0, 2),
            ({1, 2, 3}, 0, 3, 0),
        ],
    )
    def test_count_exits(self, columns, start, end, exits):
        assert count_lockdown_exits(columns, start, end) == exits


class TestAttackStack:
    def test_basic_attack_gives_one_stack(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[공격/Foe]")
        assert _guard(ctx) == 1

    def test_being_attacked_gives_nothing(self):
        ctx, manager = _setup(foe_column=2)
        manager.to_phase(RoundPhaseType.ENEMY_POST_ACTION)
        manager.to_phase(RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY)
        manager.to_phase(RoundPhaseType.ENEMY_PRE_ACTION)
        _run(ctx, manager, FOE, "[공격/Caster]")
        manager.to_phase(RoundPhaseType.ALLY_ACTION)
        manager.to_phase(RoundPhaseType.ENEMY_POST_ACTION)
        assert _guard(ctx) == 0


class TestGuard:
    def test_reduces_received_damage_per_stack(self):
        ctx, manager = _setup(foe_column=2)
        _set_guard(ctx, 10)
        manager.to_phase(RoundPhaseType.ENEMY_POST_ACTION)
        manager.to_phase(RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY)
        manager.to_phase(RoundPhaseType.ENEMY_PRE_ACTION)
        _run(ctx, manager, FOE, "[공격/Caster]")
        manager.to_phase(RoundPhaseType.ALLY_ACTION)
        manager.to_phase(RoundPhaseType.ENEMY_POST_ACTION)
        assert _lost(ctx, CASTER) == 7


class TestCost3:
    def test_consumes_all_stacks(self):
        ctx, manager = _setup(foe_column=2)
        _set_guard(ctx, 10)
        _run(ctx, manager, CASTER, "[Cost3Skill/Foe]")
        # 10 × (100 + 10 × 20)%
        assert _lost(ctx, FOE) == 30
        assert _guard(ctx) == 0

    def test_usable_without_stacks(self):
        ctx, manager = _setup(foe_column=2)
        _run(ctx, manager, CASTER, "[Cost3Skill/Foe]")
        assert _lost(ctx, FOE) == 10
