from typing import TYPE_CHECKING

from battle.objects.buff.buff_base import BuffAddData, BuffRemoveData
from battle.objects.models import CharacterId, DamageData, HealData, MoveData
from battle.objects.skill.effects.effect_damage import SkillEffectDamage

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext

# 한 스킬에 둘을 함께 걸어 "버프가 없으면 쌓고, 있으면 터뜨린다"를 만든다.
# 둘 다 파트를 전개하기 전의 보유 여부를 보므로 같은 파트에서 둘이 함께
# 발동하지 않는다. 같은 커맨드의 앞 파트가 건 버프는 projected_has_buff()가
# 반영한다 — `[스킬 - 스킬]`의 두 번째가 터뜨리는 쪽으로 간다.

_Expanded = tuple[
    list[MoveData],
    list[DamageData],
    list[HealData],
    list[BuffAddData],
    list[BuffRemoveData],
]


class SkillEffectDamageAndAddHolderBuff(SkillEffectDamage):
    """시전자에게 buff_id가 없을 때만 대미지를 입히고 시전자에게 buff_id를 건다."""

    def _expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: tuple = (),
    ) -> _Expanded:
        assert self.buff_id is not None
        if context.projected_has_buff(holder, self.buff_id):
            return [], [], [], [], []
        _, damages, _, _, _ = super()._expand(context, holder, targets, raw_targets)
        buff_add = BuffAddData(
            given_by=holder,
            applied_to=holder,
            buff_id=self.buff_id,
            add_timing=self.buff_add_timing,
        )
        return [], damages, [], [buff_add], []


class SkillEffectDamageAndConsumeHolderBuff(SkillEffectDamage):
    """시전자에게 buff_id가 있을 때만 그 버프를 걷고 대미지를 입힌다."""

    def _expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: tuple = (),
    ) -> _Expanded:
        assert self.buff_id is not None
        if not context.projected_has_buff(holder, self.buff_id):
            return [], [], [], [], []
        _, damages, _, _, _ = super()._expand(context, holder, targets, raw_targets)
        buff_remove = BuffRemoveData(
            applied_to=holder, buff_id=self.buff_id, requested_amount=1
        )
        return [], damages, [], [], [buff_remove]
