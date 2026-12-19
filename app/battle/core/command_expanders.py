from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Optional, cast

from battle.core.battlefield_context import BattlefieldContext
from battle.core.joint_skill import joint_partner_of
from battle.core.commands.admin import (
    ADMIN_ID,
    AdminCommand,
    ChangePhaseCommand,
    ForceAddBuffByIdCommand,
    ForceDamageCommand,
    ForceHealCommand,
    ForceMoveCommand,
    ForceRemoveBuffByIdCommand,
)
from battle.core.commands.models import (
    CharacterCommand,
    CommandPart,
    CommandPartData,
    CommandPartDataPerEffect,
    DamageData,
    MoveData,
)
from battle.exceptions import (
    CommandValidationError,
    error_invalid_command_format,
    error_skill_not_registered,
)
from battle.objects.buff.buff_base import BuffAddData
from battle.objects.define import (
    ActionType,
    BattlefieldColumnIndex,
    KeywordBoostMode,
    ValueSourceType,
)
from battle.objects.models import BaseValueIndicator, BuffUid, CharacterId, HealData
from battle.objects.skill.target_functions import (
    SkillTargetRule,
    SkillTargetRuleAllyColumn,
    SkillTargetRuleColumn,
    SkillTargetRuleColumnRange,
)

if TYPE_CHECKING:
    from battle.objects.skill.models import Skill, SkillData, SkillEffectBase


def _mark_ignores_taunt_if_column_target(
    target_rule: SkillTargetRule, damage_list: list[DamageData]
) -> list[DamageData]:
    """열 광역 target rule(SkillTargetRuleColumn/AllyColumn/ColumnRange)로
    생성된 대미지는 도발 리다이렉트를 적용하지 않는다 — 열에 있는 각 대상이
    "이동해서 벗어날지, 맞고 버틸지"를 개별적으로 판단해야 하는 설계라,
    도발이 적용되면 열 전체 대미지가 도발자 한 명에게 몰려 그 설계가
    무너진다."""
    if not isinstance(
        target_rule,
        (SkillTargetRuleColumn, SkillTargetRuleAllyColumn, SkillTargetRuleColumnRange),
    ):
        return damage_list
    return [replace(damage, ignores_taunt=True) for damage in damage_list]


def _apply_keyword_buff_boost(
    skill_data: "SkillData",
    data_per_effect_list: list[CommandPartDataPerEffect],
    context: BattlefieldContext,
) -> None:
    """키워드 보정("+")의 버프 강화 모드를 부여 예정인 버프에 반영한다.

    대미지/회복 보정(굴림 보정·수치 강화)과 달리 버프는 계산 단계에 수치가
    없으므로, 부여 데이터를 만드는 이 시점에 얹어야 한다. 설정 오류(모드에
    맞지 않는 효과 등)는 전투 개시 시점 검증(keyword_config_error)이 admin에게
    미리 알리므로, 여기서는 조용히 원래 버프를 그대로 둔다.
    """
    mode = skill_data.keyword_mode
    if mode not in (
        KeywordBoostMode.BUFF_VALUE_BOOST,
        KeywordBoostMode.BUFF_STACK_BOOST,
    ):
        return
    index = skill_data.keyword_effect_index
    if not (0 <= index < len(data_per_effect_list)):
        return

    bonus = skill_data.keyword_boost_value
    buff_add_list = data_per_effect_list[index].buff_add_list
    for i, buff_add in enumerate(buff_add_list):
        if mode is KeywordBoostMode.BUFF_STACK_BOOST:
            buff_add_list[i] = replace(
                buff_add, stack_value=buff_add.stack_value + bonus
            )
            continue
        # 다른 효과가 이미 스냅샷해 둔 수치가 있으면 그쪽을 기준으로 삼는다.
        base_value = (
            buff_add.value_override
            if buff_add.value_override is not None
            else context.get_buff_data_by_id(buff_add.buff_id).value
        )
        buff_add_list[i] = replace(buff_add, value_override=base_value + bonus)


def _keyword_boosted_effect(
    skill_data: "SkillData", effect_index: int, effect: "SkillEffectBase"
) -> "SkillEffectBase":
    """수치를 전개 시점에 확정하는 효과(precomputes_value)에 '수치 강화'를 얹는다."""
    if (
        skill_data.keyword_mode is not KeywordBoostMode.VALUE_BOOST
        or skill_data.keyword_effect_index != effect_index
        or not effect.precomputes_value
        or effect.value is None
    ):
        return effect
    return replace(effect, value=effect.value + skill_data.keyword_boost_value)


def expand_admin_command(
    command: AdminCommand, context: BattlefieldContext
) -> CommandPartData:
    if isinstance(command, ChangePhaseCommand):
        return CommandPartData(
            original_part=command,
            admin_target_phase=command.target_phase,
        )
    elif isinstance(command, ForceMoveCommand):
        # Force* 커맨드의 targets는 항상 캐릭터 이름뿐이다(열은 to_position 담당).
        move_targets = cast(list[CharacterId], command.targets)
        return CommandPartData(
            original_part=command,
            data_per_effect=(
                CommandPartDataPerEffect(
                    move_list=[
                        MoveData(
                            character_id=target,
                            to_position=command.to_position,
                            is_forced=True,
                        )
                        for target in move_targets
                    ]
                ),
            ),
        )
    elif isinstance(command, ForceDamageCommand):
        damage_targets = cast(list[CharacterId], command.targets)
        return CommandPartData(
            original_part=command,
            data_per_effect=(
                CommandPartDataPerEffect(
                    damage_list=[
                        DamageData(
                            attacker_id=ADMIN_ID,
                            target_id=target,
                            value=BaseValueIndicator(
                                value_source=ValueSourceType.FIXED,
                                value=command.damage_value,
                            ),
                        )
                        for target in damage_targets
                    ]
                ),
            ),
        )
    elif isinstance(command, ForceHealCommand):
        heal_targets = cast(list[CharacterId], command.targets)
        return CommandPartData(
            original_part=command,
            data_per_effect=(
                CommandPartDataPerEffect(
                    heal_list=[
                        HealData(
                            healer_id=ADMIN_ID,
                            target_id=target,
                            value=BaseValueIndicator(
                                value_source=ValueSourceType.FIXED,
                                value=command.heal_value,
                            ),
                        )
                        for target in heal_targets
                    ]
                ),
            ),
        )
    elif isinstance(command, ForceAddBuffByIdCommand):
        buff_add_targets = cast(list[CharacterId], command.targets)
        buff_class = context.get_buff_data_by_id(command.buff_id).get_buff_class()
        return CommandPartData(
            original_part=command,
            data_per_effect=(
                CommandPartDataPerEffect(
                    buff_add_list=[
                        BuffAddData(
                            given_by=command.given_by or ADMIN_ID,
                            applied_to=target,
                            buff_id=command.buff_id,
                            value_override=buff_class.snapshot_value_on_add(
                                context, target
                            ),
                        )
                        for target in buff_add_targets
                    ]
                ),
            ),
        )
    elif isinstance(command, ForceRemoveBuffByIdCommand):
        buff_remove_list: list[BuffUid] = []
        for target in cast(list[CharacterId], command.targets):
            target_buff_list = context.buff_container.get_buffs_by(target, None)
            buff_remove_list.extend(
                buff.uid
                for buff in target_buff_list
                if buff.id == command.buff_id
                and (command.given_by is None or buff.given_by == command.given_by)
            )
        return CommandPartData(
            original_part=command,
            admin_buff_remove_list=buff_remove_list,
        )
    else:
        raise TypeError(command)


def expand_character_command(
    command: CharacterCommand,
    context: BattlefieldContext,
) -> list[CommandPartData]:
    # 도발/희생 방어 치환은 CommandPartCalculator가 일괄 처리한다 —
    # 여기서는 원래 지정 대상 그대로 전개한다.
    user_id = command.user_id
    departure = command.departure_position
    if departure is None and user_id in context.characters:
        departure = context.find_character_position(user_id)
    with _expansion_scope(context, user_id, command.is_resolution_reexpansion):
        return _expand_character_parts(command, context, departure)


@contextmanager
def _expansion_scope(
    context: BattlefieldContext, user_id: CharacterId, resolution: bool = False
):
    """전개 동안만 쓰는 위치 보정(expansion_departures/expansion_positions)과
    재전개 표시(expansion_is_resolution)를 끝나면 원래대로 돌린다."""
    previous_departure = context.expansion_departures.get(user_id)
    previous_positions = dict(context.expansion_positions)
    previous_resolution = context.expansion_is_resolution
    previous_buffs = dict(context.expansion_buffs)
    context.expansion_positions.clear()
    context.expansion_buffs.clear()
    context.expansion_is_resolution = resolution
    try:
        yield
    finally:
        context.expansion_is_resolution = previous_resolution
        if previous_departure is None:
            context.expansion_departures.pop(user_id, None)
        else:
            context.expansion_departures[user_id] = previous_departure
        context.expansion_positions.clear()
        context.expansion_positions.update(previous_positions)
        context.expansion_buffs.clear()
        context.expansion_buffs.update(previous_buffs)


def _track_moves(
    context: BattlefieldContext,
    command: CharacterCommand,
    moves: "Iterable[MoveData]",
    departure: Optional[BattlefieldColumnIndex],
) -> Optional[BattlefieldColumnIndex]:
    """앞 파트의 이동을 뒤 파트가 보도록 남기고, 시전자의 새 출발 열을 돌려준다.

    다른 캐릭터의 목적지(expansion_positions)는 선언 시점 전개에서만 남긴다.
    에너미의 POST 재전개(is_resolution_reexpansion)는 PRE에서 이미 옮겨진 전장
    위치에서 다시 펼치므로, 남기면 밀어내기가 두 번 반영된 위치를 보게 된다."""
    for move_data in moves:
        if move_data.character_id == command.user_id:
            departure = move_data.to_position
        elif not command.is_resolution_reexpansion:
            context.expansion_positions[move_data.character_id] = move_data.to_position
    return departure


def _track_buffs(
    context: BattlefieldContext, part_data_list: "Iterable[CommandPartData]"
) -> None:
    """앞 파트가 건/걷은 비적층 버프를 뒤 파트가 보도록 남긴다. 적층형은
    스택 일부만 걷힐 수 있어 보유 여부를 미리 정할 수 없으므로 남기지 않는다."""
    for part_data in part_data_list:
        for sub_data in part_data.data_per_effect:
            if sub_data is None:
                continue
            for add in sub_data.buff_add_list:
                if _is_stacking(context, add.buff_id):
                    continue
                context.expansion_buffs[(add.applied_to, add.buff_id)] = True
            for remove in sub_data.buff_remove_list:
                if _is_stacking(context, remove.buff_id):
                    continue
                context.expansion_buffs[(remove.applied_to, remove.buff_id)] = False


def _is_stacking(context: BattlefieldContext, buff_id: str) -> bool:
    data = context.get_buff_data_by_id_or_none(buff_id)
    return data is None or data.max_stack is not None


def _skill_rule_targets(skill: "Skill", part: CommandPart) -> list[CharacterId]:
    # 착지 열은 효과가 raw_targets에서 읽는다 — 개체 지정 규칙은 열
    # 입력을 거부하므로 넘기지 않는다(검증은 _validate_landing_column()).
    rule_targets: list[CharacterId | BattlefieldColumnIndex] = (
        [t for t in part.targets if not isinstance(t, BattlefieldColumnIndex)]
        if skill.data.lands_on_target_column
        else part.targets
    )
    return skill.target_rule.get_targets(rule_targets)


def project_holder_positions(
    command: CharacterCommand, context: BattlefieldContext
) -> list[Optional[BattlefieldColumnIndex]]:
    """파트마다 그 파트를 마친 뒤 시전자가 설 열을 돌려준다(시전자를 옮기지
    않는 파트는 None).

    코스트는 전개 전에 계산해야 하므로(expand()가 디버프 제거 같은 부수효과를
    즉시 일으킨다) 이동만 부수효과 없이 미리 읽는다
    (SkillEffectBase.preview_moves()). 이동 커맨드뿐 아니라 돌진·자신을 지정한
    강제 이동도 뒤따르는 파트의 출발 위치가 되며, 각 파트는 전개와 같이 앞
    파트까지 반영한 위치(expansion_departures/expansion_positions)를 본다."""
    user_id = command.user_id
    departure = command.departure_position
    if departure is None:
        departure = context.find_character_position(user_id)
    positions: list[Optional[BattlefieldColumnIndex]] = []
    with _expansion_scope(context, user_id, command.is_resolution_reexpansion):
        for part in command.parts:
            context.expansion_departures[user_id] = departure
            moved_to = _track_moves(
                context, command, _preview_part_moves(context, user_id, part), None
            )
            positions.append(moved_to)
            if moved_to is not None:
                departure = moved_to
    return positions


def _preview_part_moves(
    context: BattlefieldContext, user_id: CharacterId, part: CommandPart
) -> list[MoveData]:
    if part.type_ == ActionType.MOVE and part.targets:
        return [MoveData(user_id, cast(BattlefieldColumnIndex, part.targets[0]))]

    if part.type_ == ActionType.SKILL and part.skill_id is not None:
        skill = next(
            (
                s
                for s in context.characters[user_id].skills
                if s.data.id == part.skill_id
            ),
            None,
        )
        if skill is None:
            return []  # 미등록 스킬은 사전 검증이 따로 거부한다.
        targets = _skill_rule_targets(skill, part)
        moves: list[MoveData] = []
        for effect in skill.data.effects:
            moves += effect.preview_moves(
                context, user_id, targets, tuple(part.targets)
            )
        return moves

    if part.type_ == ActionType.USE_ITEM and part.item_id is not None:
        item = context.get_item_data_by_id(part.item_id).to_item_instance(
            context, user_id
        )
        if item.data.effect is None:
            return []
        return item.data.effect.preview_moves(
            context,
            user_id,
            item.target_rule.get_targets(part.targets),
            tuple(part.targets),
        )

    return []


def _expand_character_parts(
    command: CharacterCommand,
    context: BattlefieldContext,
    departure: Optional[BattlefieldColumnIndex],
) -> list[CommandPartData]:
    """파트를 차례로 전개하며, 각 파트가 볼 출발 열을 앞 파트의 이동까지
    반영해 넘긴다(departure_column()). 파트는 처리 전에 한꺼번에 전개되므로
    전장 위치로는 앞 파트의 이동을 알 수 없다."""
    parts_list: list[CommandPartData] = []

    for part in command.parts:
        if departure is not None:
            context.expansion_departures[command.user_id] = departure
        parts_before = len(parts_list)
        if part.type_ == ActionType.MOVE and part.targets is not None:
            # parser.py가 이동 커맨드에는 항상 열 하나만 채워 넣는다.
            move_pos = cast(BattlefieldColumnIndex, part.targets[0])
            parts_list.append(
                CommandPartData(
                    part,
                    data_per_effect=(
                        CommandPartDataPerEffect(
                            move_list=[MoveData(command.user_id, move_pos)]
                        ),
                    ),
                )
            )

        elif part.type_ == ActionType.ATTACK and part.targets is not None:
            is_magic_attack = context.characters[
                command.user_id
            ].status.is_magic_attacker
            # parser.py가 공격 커맨드에는 항상 캐릭터 이름 하나만 채워 넣는다.
            attack_target = cast(CharacterId, part.targets[0])
            parts_list.append(
                CommandPartData(
                    part,
                    data_per_effect=(
                        CommandPartDataPerEffect(
                            damage_list=[
                                DamageData(
                                    command.user_id,
                                    attack_target,
                                    BaseValueIndicator(ValueSourceType.STAT_ATK_ROLL),
                                    is_magic_attack,
                                )
                            ]
                        ),
                    ),
                )
            )

        elif part.type_ == ActionType.SKILL:
            assert (
                part.skill_id is not None
            )  # ActionType.SKILL이면 parser.py가 항상 채움
            skill_used = None
            for skill in context.characters[command.user_id].skills:
                if skill.data.id == part.skill_id:
                    skill_used = skill
                    break

            if skill_used is None:
                raise CommandValidationError(error_skill_not_registered(part.skill_id))

            holder_id = command.user_id
            joint_partner_ids: tuple[CharacterId, ...] = ()
            if skill_used.data.is_joint:
                pending = joint_partner_of(context, skill_used.data.id, holder_id)
                if pending is None:
                    # 먼저 하는 선언은 코스트만 내고 효과는 짝이 선언할 때 낸다.
                    parts_list.append(
                        CommandPartData(original_part=part, data_per_effect=())
                    )
                    continue
                holder_id = pending.declarer
                skill_used = next(
                    s
                    for s in context.characters[holder_id].skills
                    if s.data.id == skill_used.data.id
                )
                members, _ = context.joint_skill_members(skill_used.data)
                joint_partner_ids = tuple(m for m in members if m != holder_id)

            target_characters = _skill_rule_targets(skill_used, part)
            raw_targets = tuple(part.targets)

            data_per_effect_list: list[CommandPartDataPerEffect] = []

            for effect_index, skill_effect in enumerate(skill_used.data.effects):
                if part.keyword_boost:
                    skill_effect = _keyword_boosted_effect(
                        skill_used.data, effect_index, skill_effect
                    )
                # expand()가 즉시 부수효과를 일으키므로 그 전에 확정해야 한다.
                debuff_clear_list = skill_effect.get_debuff_clear_targets(
                    context, target_characters
                )
                field_effect_ops = skill_effect.get_field_effect_ops(context, holder_id)
                summon_list = skill_effect.get_summon_list(
                    context, holder_id, raw_targets
                )
                move_list, damage_list, heal_list, buff_add_list, buff_remove_list = (
                    skill_effect.expand(
                        context, holder_id, target_characters, raw_targets
                    )
                )
                damage_list = _mark_ignores_taunt_if_column_target(
                    skill_used.target_rule, damage_list
                )
                if joint_partner_ids:
                    damage_list = [
                        replace(
                            damage,
                            value=replace(
                                damage.value, joint_partner_ids=joint_partner_ids
                            ),
                        )
                        if damage.value.value_source
                        is ValueSourceType.JOINT_ATK_ROLL_SUM
                        else damage
                        for damage in damage_list
                    ]
                data_per_effect_list.append(
                    CommandPartDataPerEffect(
                        move_list=move_list,
                        damage_list=damage_list,
                        heal_list=heal_list,
                        buff_add_list=buff_add_list,
                        buff_remove_list=buff_remove_list,
                        debuff_clear_list=debuff_clear_list,
                        field_effect_ops=field_effect_ops,
                        summon_list=summon_list,
                        apply_timing=skill_effect.apply_timing,
                    )
                )

            if part.keyword_boost:
                _apply_keyword_buff_boost(
                    skill_used.data, data_per_effect_list, context
                )

            parts_list.append(
                CommandPartData(
                    original_part=part, data_per_effect=tuple(data_per_effect_list)
                )
            )

        elif part.type_ == ActionType.USE_ITEM and part.item_id is not None:
            item_used = context.get_item_data_by_id(part.item_id).to_item_instance(
                context, command.user_id
            )

            target_characters = item_used.target_rule.get_targets(part.targets)

            # 효과 없는 아이템은 try_expansion_if_valid()가 이미 걸러냈다.
            assert item_used.data.effect is not None
            debuff_clear_list = item_used.data.effect.get_debuff_clear_targets(
                context, target_characters
            )
            field_effect_ops = item_used.data.effect.get_field_effect_ops(
                context, command.user_id
            )
            move_list, damage_list, heal_list, buff_add_list, buff_remove_list = (
                item_used.data.effect.expand(
                    context, command.user_id, target_characters
                )
            )
            damage_list = _mark_ignores_taunt_if_column_target(
                item_used.target_rule, damage_list
            )

            parts_list.append(
                CommandPartData(
                    original_part=part,
                    data_per_effect=(
                        CommandPartDataPerEffect(
                            move_list=move_list,
                            damage_list=damage_list,
                            heal_list=heal_list,
                            buff_add_list=buff_add_list,
                            buff_remove_list=buff_remove_list,
                            debuff_clear_list=debuff_clear_list,
                            field_effect_ops=field_effect_ops,
                            apply_timing=item_used.data.effect.apply_timing,
                        ),
                    ),
                )
            )

        else:
            raise CommandValidationError(error_invalid_command_format())

        departure = _track_moves(
            context,
            command,
            (
                move_data
                for part_data in parts_list[parts_before:]
                for sub_data in part_data.data_per_effect
                if sub_data is not None
                for move_data in sub_data.move_list
            ),
            departure,
        )
        _track_buffs(context, parts_list[parts_before:])

    return parts_list
