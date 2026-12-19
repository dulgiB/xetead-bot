"""
충전/폭발 스킬(코스트 2), 이동 체력 대가 돌진(코스트 3), 잃은 체력 비례 주는
대미지 패시브 테스트.

CLAUDE.md 정책에 따라 실제 캠페인 캐릭터/스킬명 대신 일반화된 이름을 쓴다.
milestone_n=0 + atk 고정으로 굴림을 없애 수치를 직접 비교한다.
"""

from typing import Optional

import pytest
from battle.core.battlefield_context import BattlefieldContext
from battle.core.command_processors import process_ally_command
from battle.core.command_calculator import MOVE_HP_COST_LABEL
from battle.core.commands.define import RoundPhaseType
from battle.core.commands.models import BattleLogEntryKind
from battle.core.commands.parser import parse_character_command
from battle.core.round_manager import RoundManager
from battle.exceptions import CommandValidationError
from battle.objects.buff.buff_base import BuffAddData
from battle.objects.buff.models import BuffData
from battle.objects.define import (
    BattlefieldColumnIndex,
    BuffCountDeductCondition,
    BuffType,
    FactionType,
    ValueSourceType,
    ValueType,
)
from battle.objects.buff.buffs.buff_given_damage_by_lost_hp import (
    GivenDamageByLostHpModEvent,
)
from battle.objects.models import CharacterId
from battle.objects.passive_skill.models import (
    PassiveSkillData,
    PassiveSkillTargetType,
    PassiveSkillTrigger,
)
from battle.objects.skill.effects import (
    SkillEffectDamage,
    SkillEffectDamageAndAddHolderBuff,
    SkillEffectDamageAndConsumeHolderBuff,
    SkillEffectMoveWithHpCost,
)
from battle.objects.skill.effects.effect_splash_along_path import (
    SkillEffectSplashAlongPath,
)
from battle.objects.skill.models import SkillData
from helpers import get_test_preset

CHARGE = "버프_1"
RELEASED = "버프_2"
PASSIVE = "패시브_버프"
CASTER = CharacterId("시전자")
TARGET = CharacterId("적군 1")
PATH = CharacterId("적군 2")


def _buff(buff_id: str, class_name: str, **kwargs) -> BuffData:
    fields: dict = dict(
        id=buff_id,
        description="",
        buff_class_name=class_name,
        duration_turn_value=None,
        duration_count_value=None,
        duration_count_deduct_condition=None,
        value_type=ValueType.PERCENT,
        value=0,
        condition_=None,
        condition_value=None,
        buff_type=BuffType.NEUTRAL,
    )
    fields.update(kwargs)
    return BuffData(**fields)


BUFFS = {
    CHARGE: _buff(
        CHARGE,
        "BuffReceivedDamageConvertOnRoundStart",
        duration_turn_value=2,
        value=20,
        reference_buff_id=RELEASED,
    ),
    RELEASED: _buff(
        RELEASED,
        "BuffGivenAndReceivedDamage",
        duration_turn_value=2,
        duration_count_value=1,
        duration_count_deduct_condition=BuffCountDeductCondition.ON_ATTACK,
        value=80,
        value_2=30,
    ),
    PASSIVE: _buff(PASSIVE, "BuffGivenDamageByLostHp", value=50, value_2=30),
}

CHARGE_SKILL = SkillData(
    id="Cost2Skill",
    target_rule="SkillTargetRuleNamed",
    target_count=1,
    cost=2,
    effects=[
        SkillEffectDamageAndAddHolderBuff(
            ValueSourceType.STAT_ATK_ROLL, 170, ValueType.PERCENT, CHARGE, None
        ),
        SkillEffectDamageAndConsumeHolderBuff(
            ValueSourceType.STAT_ATK_ROLL, 270, ValueType.PERCENT, CHARGE, None
        ),
    ],
    description="",
)

DASH_SKILL = SkillData(
    id="Cost3Skill",
    target_rule="SkillTargetRuleNamed",
    target_count=1,
    cost=3,
    effects=[
        SkillEffectMoveWithHpCost(
            ValueSourceType.TARGET_CURR_POSITION, 5, None, None, None
        ),
        SkillEffectDamage(
            ValueSourceType.STAT_ATK_ROLL, 320, ValueType.PERCENT, None, None
        ),
        SkillEffectSplashAlongPath(
            ValueSourceType.STAT_ATK_ROLL, 50, ValueType.PERCENT, None, None
        ),
    ],
    description="",
)


def _battle(
    *,
    caster_hp: int = 90,
    caster_col: int = 0,
    max_cost: int = 7,
    revival_count: int = 0,
    passive: Optional[PassiveSkillData] = None,
) -> tuple[BattlefieldContext, RoundManager]:
    ctx = BattlefieldContext(
        buff_dict=dict(BUFFS),
        skill_dict={"Cost2Skill": CHARGE_SKILL, "Cost3Skill": DASH_SKILL},
        passive_skill_dict={"PassiveSkill": passive} if passive else {},
        milestone_n=0,
    )
    manager = RoundManager(ctx)
    ctx.add_character(
        get_test_preset(
            CASTER.name,
            atk=100,
            max_hp=90,
            initial_hp=caster_hp,
            max_cost=max_cost,
            revival_count=revival_count,
            passive_skill_id="PassiveSkill" if passive else None,
            skill_1_id="Cost2Skill",
            skill_2_id="Cost3Skill",
        ),
        FactionType.ALLY,
        BattlefieldColumnIndex(caster_col),
    )
    ctx.add_character(
        get_test_preset(TARGET.name, max_hp=10000),
        FactionType.ENEMY,
        BattlefieldColumnIndex(3),
    )
    ctx.add_character(
        get_test_preset(PATH.name, max_hp=10000),
        FactionType.ENEMY,
        BattlefieldColumnIndex(1),
    )
    manager.to_phase(RoundPhaseType.ENEMY_PRE_ACTION)
    manager.to_phase(RoundPhaseType.ALLY_ACTION)
    return ctx, manager


def _next_round(manager: RoundManager) -> None:
    manager.to_phase(RoundPhaseType.ENEMY_POST_ACTION)
    manager.to_phase(RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY)
    manager.to_phase(RoundPhaseType.ENEMY_PRE_ACTION)
    manager.to_phase(RoundPhaseType.ALLY_ACTION)


def _damage_taken(ctx: BattlefieldContext, char_id: CharacterId) -> int:
    return 10000 - ctx.characters[char_id].status.curr_hp


def _holds(ctx: BattlefieldContext, buff_id: str) -> bool:
    return ctx.buff_container.get_buff(CASTER, buff_id) is not None


def _run(ctx: BattlefieldContext, manager: RoundManager, text: str):
    return manager.process_command(parse_character_command(CASTER, text, ctx))


class TestChargeAndRelease:
    def test_first_use_charges(self):
        ctx, manager = _battle()
        _run(ctx, manager, "[Cost2Skill/적군 1]")
        assert _damage_taken(ctx, TARGET) == 170
        assert _holds(ctx, CHARGE)

    def test_second_use_in_the_same_round_releases(self):
        ctx, manager = _battle()
        _run(ctx, manager, "[Cost2Skill/적군 1]")
        _run(ctx, manager, "[Cost2Skill/적군 1]")
        assert _damage_taken(ctx, TARGET) == 170 + 270
        assert not _holds(ctx, CHARGE)
        assert not _holds(ctx, RELEASED)

    def test_two_parts_in_one_command_charge_then_release(self):
        ctx, manager = _battle()
        _run(ctx, manager, "[Cost2Skill/적군 1 - Cost2Skill/적군 1]")
        assert _damage_taken(ctx, TARGET) == 170 + 270
        assert not _holds(ctx, CHARGE)

    def test_charge_raises_received_damage(self):
        ctx, manager = _battle()
        _run(ctx, manager, "[Cost2Skill/적군 1]")
        enemy = ctx.characters[TARGET]
        enemy.status.remaining_cost = 3
        manager.to_phase(RoundPhaseType.ENEMY_PRE_ACTION)
        hp_before = ctx.characters[CASTER].status.curr_hp
        manager.process_command(parse_character_command(TARGET, "[공격/시전자]", ctx))
        manager.to_phase(RoundPhaseType.ENEMY_POST_ACTION)
        # 적 atk 5 × 1.2
        assert hp_before - ctx.characters[CASTER].status.curr_hp == 6

    def test_charge_converts_at_next_round_start(self):
        ctx, manager = _battle()
        _run(ctx, manager, "[Cost2Skill/적군 1]")
        _next_round(manager)
        assert not _holds(ctx, CHARGE)
        released = ctx.buff_container.get_buff(CASTER, RELEASED)
        assert released is not None
        assert released.given_by == CASTER

    def test_released_buff_boosts_only_the_next_part(self):
        ctx, manager = _battle()
        _run(ctx, manager, "[Cost2Skill/적군 1]")
        _next_round(manager)
        _run(ctx, manager, "[Cost2Skill/적군 1 - 공격/적군 1]")
        # 170 + (170 × 1.8) + 기본 공격 100(배율 없음)
        assert _damage_taken(ctx, TARGET) == 170 + 306 + 100
        assert not _holds(ctx, RELEASED)
        # 강화된 상태로 쓴 코스트 2 스킬은 다시 충전한다.
        assert _holds(ctx, CHARGE)


class TestHpCostDash:
    def test_pays_hp_per_column_before_hitting(self):
        ctx, _ = _battle()
        result = process_ally_command(
            ctx, parse_character_command(CASTER, "[Cost3Skill/적군 1]", ctx)
        )
        assert ctx.characters[CASTER].status.curr_hp == 90 - 15
        assert ctx.find_character_position(CASTER) == BattlefieldColumnIndex(3)
        assert _damage_taken(ctx, TARGET) == 320
        assert _damage_taken(ctx, PATH) == 50
        entries = [e for part in result.part_results for e in part.log_entries]
        cost_entry = next(
            e
            for e in entries
            if e.target_name == CASTER.name and e.kind == BattleLogEntryKind.DAMAGE
        )
        assert cost_entry.source_labels == (MOVE_HP_COST_LABEL,)
        assert cost_entry.value == 15
        assert cost_entry.hp_after == 75

    def test_rejected_without_cost_when_hp_not_above_the_price(self):
        ctx, manager = _battle(caster_hp=15)
        with pytest.raises(CommandValidationError):
            _run(ctx, manager, "[Cost3Skill/적군 1]")
        caster = ctx.characters[CASTER]
        assert caster.status.curr_hp == 15
        assert caster.status.remaining_cost == 7
        assert ctx.find_character_position(CASTER) == BattlefieldColumnIndex(0)

    def test_keyword_boost_price_counts_toward_the_check(self):
        ctx, manager = _battle(caster_hp=35, revival_count=3)
        with pytest.raises(CommandValidationError):
            _run(ctx, manager, "[Cost3Skill+/적군 1]")
        assert ctx.characters[CASTER].status.curr_hp == 35

    def test_no_cost_when_target_is_in_the_same_column(self):
        ctx, manager = _battle(caster_col=3)
        _run(ctx, manager, "[Cost3Skill/적군 1]")
        assert ctx.characters[CASTER].status.curr_hp == 90

    def test_released_buff_also_boosts_the_path_splash(self):
        """횟수 1회 버프가 첫 effect에서 소진돼도 같은 파트의 경로 광역까지는
        배율이 남아야 한다."""
        ctx, manager = _battle()
        ctx.buff_container.add(BuffAddData(CASTER, CASTER, RELEASED))
        _run(ctx, manager, "[Cost3Skill/적군 1]")
        assert _damage_taken(ctx, TARGET) == 576  # 320 × 1.8
        assert _damage_taken(ctx, PATH) == 90  # 50 × 1.8
        assert not _holds(ctx, RELEASED)


class TestLostHpPassive:
    @pytest.mark.parametrize(
        ("caster_hp", "expected"),
        [
            (90, 170),  # 잃은 체력 없음
            (45, 212),  # 50% 잃음 → +25%
            (9, 221),  # 90% 잃음 → 상한 30%
        ],
    )
    def test_bonus_follows_lost_hp(self, caster_hp, expected):
        ctx, manager = _battle(caster_hp=caster_hp)
        ctx.buff_container.add(BuffAddData(CASTER, CASTER, PASSIVE))
        _run(ctx, manager, "[Cost2Skill/적군 1]")
        assert _damage_taken(ctx, TARGET) == expected

    def test_dash_counts_its_own_hp_cost(self):
        ctx, manager = _battle(caster_hp=60)
        ctx.buff_container.add(BuffAddData(CASTER, CASTER, PASSIVE))
        _run(ctx, manager, "[Cost3Skill/적군 1]")
        # 60 → 45, 잃은 체력 50% → +25%
        assert _damage_taken(ctx, TARGET) == 400

    def test_not_applied_against_allies(self):
        ctx, manager = _battle(caster_hp=45)
        ctx.add_character(
            get_test_preset("아군 1", max_hp=10000),
            FactionType.ALLY,
            BattlefieldColumnIndex(1),
        )
        ctx.buff_container.add(BuffAddData(CASTER, CASTER, PASSIVE))
        _run(ctx, manager, "[공격/아군 1]")
        assert ctx.characters[CharacterId("아군 1")].status.curr_hp == 10000 - 100

    def test_passive_sheet_path_also_boosts_the_path_splash(self):
        """ "버프_패시브"로 가져온 수정자도 파트의 뒤 effect에 배율이 붙어야 한다."""
        passive = PassiveSkillData(
            id="PassiveSkill",
            trigger=PassiveSkillTrigger.ON_ACTION,
            target_type=PassiveSkillTargetType.SELF,
            effects=[],
            description="",
            buff_mod_event=GivenDamageByLostHpModEvent(
                condition=None,
                percent_at_full_loss=50,
                cap_percent=30,
                label=PASSIVE,
            ),
        )
        ctx, manager = _battle(caster_hp=60, passive=passive)
        _run(ctx, manager, "[Cost3Skill/적군 1]")
        assert _damage_taken(ctx, TARGET) == 400  # 320 × 1.25
        assert _damage_taken(ctx, PATH) == 62  # 50 × 1.25
