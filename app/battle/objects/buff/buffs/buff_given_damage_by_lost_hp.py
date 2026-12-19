from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from battle.objects.buff.buff_base import BuffBase
from battle.objects.buff.buff_events import BuffEvent, BuffEventCalculatePriority
from battle.objects.define import BuffApplyTiming, CombatStatType, ValueType
from battle.objects.models import CharacterId, FloatValueModifier

if TYPE_CHECKING:
    from battle.core.command_calculator import CommandPartCalculator


@dataclass(frozen=True)
class GivenDamageByLostHpModEvent(BuffEvent):
    """보유자가 잃은 체력 비율만큼 적에게 주는 대미지를 올린다. 체력은 대미지를
    계산하는 그 시점에 읽는다 — 같은 파트에서 앞서 치른 체력 대가가 그 일격에
    반영된다."""

    is_pure_damage_modifier: ClassVar[bool] = True
    supports_target_scope: ClassVar[bool] = True

    # 체력을 전부 잃었을 때의 증가율(%). 잃은 체력 비율에 비례한다.
    percent_at_full_loss: int
    cap_percent: int
    label: str

    @property
    def priority(self) -> BuffEventCalculatePriority:
        return BuffEventCalculatePriority.NORMAL

    def bonus_percent(self, curr_hp: int, max_hp: int) -> int:
        if max_hp <= 0:
            return 0
        lost = min(max_hp, max(0, max_hp - curr_hp))
        return min(self.cap_percent, lost * self.percent_at_full_loss // max_hp)

    def apply(
        self,
        holder: CharacterId,
        attacker_or_target: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        characters = calculator.context.characters
        holder_character = characters.get(holder)
        if holder_character is None:
            return
        status = holder_character.status
        bonus = self.bonus_percent(status.curr_hp, status[CombatStatType.MAX_HP])
        if bonus <= 0:
            return
        for damage_data in calculator.data_by_effect[
            effect_seq_number
        ].damage_data_list:
            if damage_data.base.attacker_id != holder:
                continue
            if not calculator.in_event_scope(damage_data.base.target_id):
                continue
            target = characters.get(damage_data.base.target_id)
            if target is None or target.faction != holder_character.foe_faction:
                continue
            damage_data.given_modifiers.append(
                FloatValueModifier(source_name=self.label, value=bonus)
            )


class BuffGivenDamageByLostHp(BuffBase):
    """잃은 체력 비율 × value%만큼 적에게 주는 대미지가 증가한다(최대 value_2%).
    "잃은 체력 1%당 0.5%"는 value 50이다. 1% 미만은 버린다."""

    @property
    def timing(self) -> BuffApplyTiming:
        return BuffApplyTiming.ON_ACTION

    def create_event(self) -> GivenDamageByLostHpModEvent:
        if self.value_type != ValueType.PERCENT:
            raise ValueError(self.value_type)
        return GivenDamageByLostHpModEvent(
            condition=self.condition,
            percent_at_full_loss=self.value,
            cap_percent=self.value_2,
            label=self.id,
        )
