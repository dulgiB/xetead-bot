from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from battle.objects.buff.buff_base import BuffBase
from battle.objects.buff.buff_events import BuffEvent, BuffEventCalculatePriority
from battle.objects.define import BuffApplyTiming, ValueType
from battle.objects.models import (
    CharacterId,
    FloatValueModifier,
    IntValueModifier,
    ValueModifierBase,
)

if TYPE_CHECKING:
    from battle.core.command_calculator import CommandPartCalculator


@dataclass(frozen=True)
class ReceivedDamageModEvent(BuffEvent):
    is_pure_damage_modifier: ClassVar[bool] = True

    value: ValueModifierBase

    @property
    def priority(self) -> BuffEventCalculatePriority:
        return BuffEventCalculatePriority.NORMAL

    def apply(
        self,
        holder: CharacterId,
        attacker_or_target: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        for damage_data in calculator.data_by_effect[
            effect_seq_number
        ].damage_data_list:
            if damage_data.base.target_id == holder:
                damage_data.received_modifiers.append(self.value)


class BuffReceivedDamage(BuffBase):
    """받는 대미지 증가/감소"""

    @property
    def timing(self) -> BuffApplyTiming:
        return BuffApplyTiming.ON_ACTION

    def create_event(self) -> ReceivedDamageModEvent:
        if self.value_type == ValueType.INTEGER:
            return ReceivedDamageModEvent(
                condition=self.condition,
                value=IntValueModifier(source_name=self.id, value=self.value),
            )
        elif self.value_type == ValueType.PERCENT:
            return ReceivedDamageModEvent(
                condition=self.condition,
                value=FloatValueModifier(source_name=self.id, value=self.value),
            )
        else:
            raise ValueError(self.value_type)


class BuffReceivedDamageMark(BuffReceivedDamage):
    """BuffReceivedDamage와 동작은 완전히 동일하다 — BuffContainer가 버프를
    (given_by, applied_to, buff_class_name)으로 식별하기 때문에, 같은
    부여자가 같은 대상에게 BuffReceivedDamage 기반 디버프를 이미 걸어둔
    상태에서 또 다른 BuffReceivedDamage 기반 디버프를 추가로 걸면 서로
    같은 버프로 오인되어 값이 덮어써진다. 한 캐릭터가 이런 조합을 동시에
    쓰는 경우 이 클래스를 대신 등록해 별도 식별자로 분리한다."""


class BuffReceivedDamagePerStack(BuffReceivedDamage):
    """받는 대미지 증감 × 스택 수. 적층형(max_stack)으로 등록한다."""

    def create_event(self) -> ReceivedDamageModEvent:
        if self.value_type != ValueType.PERCENT:
            raise ValueError(self.value_type)
        return ReceivedDamageModEvent(
            condition=self.condition,
            value=FloatValueModifier(
                source_name=self.id, value=self.value * self.stack_count
            ),
        )
