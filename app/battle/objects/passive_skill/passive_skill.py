from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Optional

from utils.battle_helpers import is_reachable_between

from battle.core.commands.models import DamageCalculateData, HealCalculateData
from battle.objects.buff.buff_base import BuffBase
from battle.objects.buff.buff_events import BuffEvent, BuffEventCalculatePriority
from battle.objects.define import BuffApplyTiming, ValueSourceType
from battle.objects.models import BuffUid, CharacterId
from battle.objects.passive_skill.models import (
    FIELD_SCOPE_FACTIONS,
    FIELD_SCOPE_TARGET_TYPES,
    PassiveSkillData,
    PassiveSkillTargetType,
    PassiveSkillTrigger,
)
from battle.objects.skill.models import SkillEffectBase

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.core.command_calculator import CommandPartCalculator


def resolve_passive_targets(
    context: "BattlefieldContext",
    holder: CharacterId,
    attacker_or_target: Optional[CharacterId],
    target_type: PassiveSkillTargetType,
) -> list[CharacterId]:
    if target_type == PassiveSkillTargetType.SELF:
        return [holder]

    if target_type == PassiveSkillTargetType.ATTACKER_OR_TARGET:
        return [attacker_or_target] if attacker_or_target else []

    # 필드 범위는 홀더를 보지 않는다 — 필드 효과의 홀더는 전장에 없는
    # 센티넬이라 아래 characters.get(holder)에서 걸러지기 때문에, 홀더
    # 조회보다 먼저 처리해야 한다.
    if target_type == PassiveSkillTargetType.FIELD_SUBJECT:
        return [attacker_or_target] if attacker_or_target else []

    if target_type in FIELD_SCOPE_TARGET_TYPES:
        wanted = FIELD_SCOPE_FACTIONS[target_type]
        return [
            char_id
            for char_id, char in context.characters.items()
            if wanted is None or char.faction == wanted
        ]

    holder_char = context.characters.get(holder)
    if holder_char is None:
        return []

    if target_type == PassiveSkillTargetType.SAME_COLUMN_ALLIES:
        return [
            char_id
            for char_id, char in context.characters.items()
            if char_id != holder
            and char.faction == holder_char.faction
            and context.shares_column(holder, char_id)
        ]

    if target_type == PassiveSkillTargetType.SELF_AND_SAME_COLUMN_ALLIES:
        return [
            char_id
            for char_id, char in context.characters.items()
            if char.faction == holder_char.faction
            and context.shares_column(holder, char_id)
        ]

    if target_type == PassiveSkillTargetType.SELF_AND_ADJACENT_COLUMN_ALLIES:
        # "인접"도 사거리 1과 같은 기준으로 본다 — 다열 캐릭터는 점유 열
        # 어느 쪽에 붙어 있어도 인접이다.
        holder_columns = context.find_character_columns(holder)
        return [
            char_id
            for char_id, char in context.characters.items()
            if char.faction == holder_char.faction
            and is_reachable_between(
                holder_columns, context.find_character_columns(char_id), 1
            )
        ]

    if target_type == PassiveSkillTargetType.ALL_ALLIES:
        return [
            char_id
            for char_id, char in context.characters.items()
            if char.faction == holder_char.faction
        ]

    if target_type == PassiveSkillTargetType.LOWEST_HP_ALLY:
        allies = [
            char_id
            for char_id, char in context.characters.items()
            if char.faction == holder_char.faction
        ]
        if not allies:
            return []
        return [min(allies, key=lambda cid: context.characters[cid].status.curr_hp)]

    return []


def passives_suppressed(context: "BattlefieldContext", holder: CharacterId) -> bool:
    """holder의 패시브 스킬이 무효화된 상태인지(SkillEffectSuppressPassives).
    필드 효과의 센티넬 홀더처럼 전장에 없는 홀더는 무효화되지 않는다."""
    character = context.characters.get(holder)
    return character is not None and character.status.passives_suppressed


PassiveSkillWrapperRole = Literal["buff_mod", "effects", "effects_resolved"]


def _needs_round_resolved(effect: SkillEffectBase) -> bool:
    """이 효과가 "이번 라운드의 피격이 모두 확정된 뒤"에만 올바른 값을 내는지.
    효과 본체가 damaged_this_round를 직접 읽거나(requires_round_resolved),
    그런 조건(RoundResolvedCondition)을 달고 있으면 True."""
    if effect.requires_round_resolved:
        return True
    condition = effect.condition
    return condition is not None and condition.requires_round_resolved


def _indexed_effects_for_role(
    passive_data: PassiveSkillData, role: PassiveSkillWrapperRole
) -> list[tuple[int, SkillEffectBase]]:
    """effects를 평가 시점별로 나눈다. 인덱스는 원본 effects 기준을 유지한다 —
    apply()가 _fired_given_value_passives 키로 쓰기 때문에 역할별로 다시
    매기면 서로 다른 효과가 같은 키를 공유하게 된다."""
    want_resolved = role == "effects_resolved"
    return [
        (i, effect)
        for i, effect in enumerate(passive_data.effects)
        if _needs_round_resolved(effect) == want_resolved
    ]


@dataclass(frozen=True)
class PassiveSkillWrapperEvent(BuffEvent):
    passive_data: PassiveSkillData
    # buff_mod_event와 effects는 필요한 BuffApplyTiming이 서로 달라 버프
    # 인스턴스를 역할별로 나눠 등록한다. effects도 라운드 확정 전/후로
    # 평가 시점이 갈려 effects/effects_resolved로 한 번 더 나뉜다.
    role: PassiveSkillWrapperRole

    @property
    def priority(self) -> BuffEventCalculatePriority:
        return BuffEventCalculatePriority.NORMAL

    @property
    def supports_target_scope(self) -> bool:  # type: ignore[override]
        # "버프_패시브"로 가져온 수정자는 그 이벤트가 대상별 판정을 지원하면
        # 그대로 따른다. 효과(effects) 경로는 대상을 따로 해석하므로 제외한다.
        return (
            self.role == "buff_mod"
            and self.passive_data.buff_mod_event is not None
            and self.passive_data.buff_mod_event.supports_target_scope
        )

    @property
    def is_pure_damage_modifier(self) -> bool:  # type: ignore[override]
        # 따르지 않으면 "버프_패시브" 수정자가 파트의 첫 대미지 effect에만 붙고
        # 경로 광역 같은 뒤 effect와 반격 항목에서는 빠진다.
        return (
            self.role == "buff_mod"
            and self.passive_data.buff_mod_event is not None
            and self.passive_data.buff_mod_event.is_pure_damage_modifier
        )

    def is_applied(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        attacker_or_target: Optional[CharacterId],
    ) -> bool:
        # 패시브의 모든 발동 경로(라운드 트리거·ON_ACTION·반응형·수치 수정자
        # 재적용)가 이 판정을 거치므로, 무효화는 여기 한 곳에서 막는다.
        if passives_suppressed(context, holder):
            return False
        return super().is_applied(context, holder, attacker_or_target)

    def apply(
        self,
        holder: CharacterId,
        attacker_or_target: Optional[CharacterId],
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        if self.role == "buff_mod":
            assert self.passive_data.buff_mod_event is not None
            # buff_mod은 상대가 있는 타이밍으로만 등록된다.
            assert attacker_or_target is not None
            self.passive_data.buff_mod_event.apply(
                holder, attacker_or_target, calculator, effect_seq_number
            )
            return

        from battle.core.command_calculator import build_buff_add_log_entry

        effect_data = calculator.data_by_effect[effect_seq_number]
        # ON_ACTION은 피격·피회복 쪽에서도 호출되지만, 패시브의 "행동 시"는
        # 보유자가 공격하거나 스킬을 쓸 때만이다. 반격·지속 대미지처럼 보유자의
        # 행동이 아닌 파생 대미지(triggers_given_damage_passives=False)는 뺀다.
        if self.passive_data.trigger is PassiveSkillTrigger.ON_ACTION and not (
            any(
                d.base.attacker_id == holder and d.base.triggers_given_damage_passives
                for d in effect_data.damage_data_list
            )
            or any(h.base.healer_id == holder for h in effect_data.heal_data_list)
        ):
            return
        for i, effect in _indexed_effects_for_role(self.passive_data, self.role):
            condition = effect.condition
            if condition is not None and not condition.is_applied(
                calculator.context, holder, attacker_or_target
            ):
                continue

            # holder가 같은 effect에서 공격자이자 대상이면(자기 포함 광역기 등)
            # _apply_buff_events가 이 이벤트를 두 번 부르므로 1회로 묶는다.
            if effect.value_source in (
                ValueSourceType.GIVEN_DAMAGE,
                ValueSourceType.GIVEN_HEAL,
            ):
                key = (effect_seq_number, holder, i)
                if key in calculator._fired_given_value_passives:
                    continue
                calculator._fired_given_value_passives.add(key)

            targets = resolve_passive_targets(
                calculator.context,
                holder,
                attacker_or_target,
                self.passive_data.target_type,
            )
            _, damage_list, heal_list, buff_add_list, _ = effect.expand(
                calculator.context, holder, targets
            )

            for buff_add in buff_add_list:
                if calculator._buff_add_gate_passes(buff_add, effect_seq_number):
                    calculator.context.buff_container.add(buff_add)
                    # 직접 add()한 부여는 일반 로그 경로(buff_add_data_list)를
                    # 거치지 않아 답글에서 빠진다.
                    effect_data.extra_log_entries.append(
                        build_buff_add_log_entry(calculator.context, buff_add)
                    )
            for damage in damage_list:
                effect_data.damage_data_list.append(DamageCalculateData(damage))
            for heal in heal_list:
                effect_data.heal_data_list.append(HealCalculateData(heal))


# buff_mod 역할이 ON_ACTION 대신 반응형 타이밍으로 등록돼야 하는 트리거들.
# 새 반응형 트리거를 추가하면 여기도 갱신해야 한다 — 빠지면 그 조합의
# 패시브가 ON_ACTION 조회에 걸리지 않아 조용히 발동하지 않는다.
_REACTIVE_TRIGGER_TIMING: dict[PassiveSkillTrigger, BuffApplyTiming] = {
    PassiveSkillTrigger.ON_ENEMY_MOVE: BuffApplyTiming.ON_ENEMY_MOVE,
    PassiveSkillTrigger.ALLY_DAMAGED: BuffApplyTiming.ALLY_DAMAGED,
    PassiveSkillTrigger.ALLY_IN_RANGE_DAMAGED: BuffApplyTiming.ALLY_IN_RANGE_DAMAGED,
}


class PassiveSkillWrapperBuff(BuffBase):
    """패시브 스킬을 BuffContainer 내에서 실행하기 위한 래퍼 버프.

    BuffData 없이 직접 생성된다. 플레이어에게는 일반 버프처럼 표시된다.

    buff_mod_event(버프 모디파이어 경로)와 effects는 실제로 적용되려면 서로
    다른 BuffApplyTiming이 필요하다: buff_mod_event(예: BuffReceivedDamage)는
    _apply_buff_events()가 실제 공격을 처리하는 시점(ON_ACTION)에 선택돼야만
    damage_data_list에 수정자를 주입할 수 있는 반면, effects는 trigger가
    선언한 타이밍(라운드 시작, 적 후행 시 등)에 반응해야 한다. 두 요구가
    충돌할 수 있으므로(예: trigger='적 후행 시'인데 buff_mod는 ON_ACTION이
    필요) 하나의 PassiveSkillData가 buff_mod_event와 effects를 모두 가지면
    `create()`가 역할별로 나뉜 버프 인스턴스 여러 개를 반환한다.

    effects끼리도 같은 이유로 한 번 더 갈린다: damaged_this_round를 읽는 효과는
    적의 공격이 모두 반영된 뒤(ON_ENEMY_POST_ACTION_RESOLVED)에 평가돼야 하지만,
    그 라운드의 피격을 실제로 경감해 줄 버프를 부여하는 효과는 그 전
    (ON_ENEMY_POST_ACTION)에 걸려야 한다. 그래서 effects/effects_resolved로
    나눠 각각 등록한다 — 한쪽에 맞추면 다른 쪽이 한 라운드씩 밀린다.
    """

    _passive_data: PassiveSkillData
    _role: PassiveSkillWrapperRole

    @classmethod
    def create(
        cls, holder: CharacterId, passive_data: PassiveSkillData
    ) -> list["PassiveSkillWrapperBuff"]:
        wrappers: list["PassiveSkillWrapperBuff"] = []
        if passive_data.buff_mod_event is not None:
            wrappers.append(cls._create_one(holder, passive_data, "buff_mod"))
        for role in ("effects", "effects_resolved"):
            if _indexed_effects_for_role(passive_data, role):
                wrappers.append(cls._create_one(holder, passive_data, role))
        return wrappers

    @classmethod
    def _create_one(
        cls,
        holder: CharacterId,
        passive_data: PassiveSkillData,
        role: PassiveSkillWrapperRole,
    ) -> "PassiveSkillWrapperBuff":
        # "effects" 역할은 각 effect의 condition이 게이팅하므로 비워 둔다.
        # "buff_mod"은 apply()가 조건을 다시 보지 않고 위임하므로, 여기에
        # 실어야 _apply_buff_events()의 게이팅이 동작한다.
        condition = (
            passive_data.buff_mod_event.condition
            if role == "buff_mod" and passive_data.buff_mod_event is not None
            else None
        )
        obj = cls._create_bare(
            id_=passive_data.id,
            uid=BuffUid(holder, holder, f"__passive__{passive_data.id}__{role}"),
            given_by=holder,
            applied_to=holder,
            condition=condition,
        )
        obj._passive_data = passive_data
        obj._role = role
        return obj

    @property
    def is_field_effect(self) -> bool:
        """이 래퍼가 캐릭터 패시브가 아니라 필드 효과를 감싸고 있는지."""
        return self._passive_data.is_field_effect

    @property
    def passive_target_type(self) -> PassiveSkillTargetType:
        return self._passive_data.target_type

    def get_description(self, context: "BattlefieldContext") -> str:
        """패시브 스킬은 "버프" 시트가 아니라 "스킬_패시브" 시트에서 온
        데이터라 context.get_buff_data_by_id(self.id)로 조회할 수 없다
        (KeyError) — 이미 들고 있는 PassiveSkillData의 설명을 그대로 쓴다."""
        return self._passive_data.description

    @property
    def timing(self) -> BuffApplyTiming:
        if self._role == "buff_mod":
            # 수치를 바꾸려면 실제 공격 처리 중이어야 해서 기본은 ON_ACTION이다.
            # 다만 제3자 반응형 트리거는 _apply_buff_events가 아예 호출되지
            # 않으므로 BuffContainer.on_*()가 조회하는 타이밍을 대신 쓴다.
            # 버프 클래스 자체가 반응형이면 trigger와 무관하게 그 타이밍이다.
            own_timing = self._passive_data.buff_mod_timing
            if (
                own_timing is not None
                and own_timing in _REACTIVE_TRIGGER_TIMING.values()
            ):
                return own_timing
            return _REACTIVE_TRIGGER_TIMING.get(
                self._passive_data.trigger, BuffApplyTiming.ON_ACTION
            )
        if self._passive_data.trigger == PassiveSkillTrigger.BATTLE_START:
            return BuffApplyTiming.ON_BATTLE_START
        if self._passive_data.trigger == PassiveSkillTrigger.ROUND_START:
            return BuffApplyTiming.ON_ROUND_START
        if self._passive_data.trigger == PassiveSkillTrigger.ROUND_END:
            return BuffApplyTiming.ON_ROUND_END
        if self._passive_data.trigger == PassiveSkillTrigger.ON_ENEMY_MOVE:
            return BuffApplyTiming.ON_ENEMY_MOVE
        if self._passive_data.trigger == PassiveSkillTrigger.ENEMY_POST_ACTION:
            # _indexed_effects_for_role이 이미 효과를 갈라 놨으므로 역할만 본다.
            if self._role == "effects_resolved":
                return BuffApplyTiming.ON_ENEMY_POST_ACTION_RESOLVED
            return BuffApplyTiming.ON_ENEMY_POST_ACTION
        if self._passive_data.trigger == PassiveSkillTrigger.ALLY_DAMAGED:
            return BuffApplyTiming.ALLY_DAMAGED
        return BuffApplyTiming.ON_ACTION

    def makes_holder_ignore_taunt(self) -> bool:
        # "버프_패시브" 경로로 가져온 BuffIgnoreTaunt는 래퍼 안의 이벤트로만
        # 남으므로, 이벤트 클래스의 표시를 대신 읽어 준다.
        if self._role != "buff_mod" or self._passive_data.buff_mod_event is None:
            return False
        return getattr(
            self._passive_data.buff_mod_event, "makes_holder_ignore_taunt", False
        )

    def create_event(self) -> PassiveSkillWrapperEvent:
        return PassiveSkillWrapperEvent(
            condition=self.condition,
            passive_data=self._passive_data,
            role=self._role,
        )
