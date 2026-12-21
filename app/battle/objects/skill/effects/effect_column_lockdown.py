from itertools import combinations
from typing import TYPE_CHECKING

from battle.objects.buff.buff_base import BuffAddData, BuffRemoveData
from battle.objects.buff.buffs.buff_column_lockdown import (
    encode_lockdown_value,
    stack_coefficient_per_stack,
)
from battle.objects.define import BattlefieldColumnIndex, ValueSourceType
from battle.objects.models import (
    BaseValueIndicator,
    CharacterId,
    DamageData,
    FloatValueModifier,
    HealData,
    MoveData,
)
from battle.objects.skill.models import SkillEffectBase

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext


class SkillEffectAddColumnLockdown(SkillEffectBase):
    """지정한 열마다 buff_id 구역 디버프(BuffColumnLockdown)를 적 진영 전원에게
    건다. 지정한 열이 서로 하나도 붙어 있지 않으면 구역의 만료 계수가
    value%p 오른다.

    대상은 그 열에 있는 캐릭터가 아니라 적 전원이다 — 구역은 "그 열에 서
    있으면 맞는다"는 뜻이라, 나중에 그 열로 들어온 적에게도 걸려 있어야 한다."""

    def _expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: tuple = (),
    ) -> tuple[
        list[MoveData],
        list[DamageData],
        list[HealData],
        list[BuffAddData],
        list[BuffRemoveData],
    ]:
        assert self.buff_id is not None
        columns = [
            t.value for t in raw_targets if isinstance(t, BattlefieldColumnIndex)
        ]
        spread = len(columns) > 1 and all(
            abs(a - b) > 1 for a, b in combinations(columns, 2)
        )
        bonus = (self.value or 0) if spread else 0
        foe_faction = context.characters[holder].foe_faction
        foes = [
            char_id
            for char_id, character in context.characters.items()
            if character.faction == foe_faction
        ]
        return (
            [],
            [],
            [],
            [
                BuffAddData(
                    given_by=holder,
                    applied_to=foe,
                    buff_id=self.buff_id,
                    add_timing=self.buff_add_timing,
                    value_override=encode_lockdown_value(column, bonus),
                )
                for column in columns
                for foe in foes
            ],
            [],
        )


class SkillEffectDamageConsumingHolderStack(SkillEffectBase):
    """시전자의 buff_id 적층 버프를 전부 소모하고, 대상에게 공격 굴림 ×
    (value + 소모한 스택 × 스택당 계수)%를 준다. 스택당 계수는 그 버프 행의
    value_1이다(stack_coefficient_per_stack()).

    스택 수를 전개 시점에 읽는다. 굴림 한 번에 기본 계수와 스택 계수를 함께
    곱해야 해서, 차감 시점에야 정해지는 소모량(CONSUMED_BUFF_STACK)을 쓸 수
    없다."""

    def _expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: tuple = (),
    ) -> tuple[
        list[MoveData],
        list[DamageData],
        list[HealData],
        list[BuffAddData],
        list[BuffRemoveData],
    ]:
        assert self.buff_id is not None and self.value is not None
        stack = context.get_buff_stack(holder, self.buff_id)
        per_stack = stack_coefficient_per_stack(context, self.buff_id)
        coefficient = FloatValueModifier(
            source_name="계수", value=self.value + per_stack * stack
        )
        is_magic_attack = context.characters[holder].status.is_magic_attacker
        damage_list = [
            DamageData(
                attacker_id=holder,
                target_id=target,
                value=BaseValueIndicator(
                    value_source=ValueSourceType.STAT_ATK_ROLL,
                    coefficient=coefficient,
                ),
                is_magic_attack=is_magic_attack,
                ignores_taunt=self.ignores_taunt,
            )
            for target in targets
        ]
        remove_list = (
            [
                BuffRemoveData(
                    applied_to=holder,
                    buff_id=self.buff_id,
                    requested_amount=stack,
                    after_damage=True,
                )
            ]
            if stack
            else []
        )
        return [], damage_list, [], [], remove_list
