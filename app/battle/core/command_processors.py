from datetime import date
from dataclasses import replace
from typing import TYPE_CHECKING, Optional

from utils.battle_helpers import columns_for_span, is_reachable_between

from battle.core.battlefield_context import BattlefieldContext
from battle.core.command_calculator import CommandPartCalculator, build_log_entries
from battle.core.command_expanders import (
    expand_character_command,
    project_holder_positions,
)
from battle.core.commands.define import RoundPhaseType
from battle.core.commands.models import (
    BattleLogEntry,
    BattleLogEntryKind,
    CharacterCommand,
    CommandPart,
    CommandPartData,
    CommandPartProcessResult,
    CommandProcessResult,
)
from battle.core.joint_skill import (
    check_joint_range,
    PendingJointSkill,
    joint_fired_entry,
    joint_partner_of,
    joint_waiting_entry,
    settle_joint_failure,
    validate_joint_part,
)
from battle.core.taunt_redirect import assign_taunt_redirects
from battle.exceptions import (
    CommandValidationError,
    JointSkillFailedError,
    error_attack_position_too_far,
    error_character_already_on_field,
    error_character_is_defeated,
    error_column_not_occupied_by_target,
    error_invalid_command_format,
    error_invalid_move_destination,
    error_keyword_already_used,
    error_keyword_not_available_here,
    error_keyword_not_enough_hp,
    error_keyword_only_once_per_command,
    error_keyword_requires_revival,
    error_keyword_skill_without_damage,
    error_keyword_unsupported_command,
    error_move_hp_cost_not_enough_hp,
    error_item_does_not_exist,
    error_item_has_no_effect,
    error_item_not_usable_here,
    error_item_not_usable_in_battle,
    error_no_item_in_inventory,
    error_no_remaining_cost,
    error_skill_not_registered,
    error_span_out_of_board,
    error_target_does_not_exist,
    error_too_many_characters,
    error_too_many_targets,
)
from battle.objects.define import (
    KEYWORD_BOOST_REQUIRED_REVIVAL_COUNT,
    ActionType,
    BattlefieldColumnIndex,
    CombatStatType,
    KeywordBoostMode,
    ItemType,
)
from battle.objects.extensions import get_total_cost
from battle.objects.models import CharacterId, ValueWithModifiers
from battle.objects.skill.models import Skill, landing_column
from utils.game_config import current as game_config

if TYPE_CHECKING:
    from battle.core.round_manager import RoundManager
    from battle.objects.character.combat_character import CombatCharacter
    from battle.objects.skill.models import SkillData


def process_admin_command(
    round_manager: "RoundManager", expanded_command: CommandPartData
) -> None:
    if expanded_command.admin_target_phase:
        round_manager.to_phase(expanded_command.admin_target_phase)
        return

    for i in range(len(expanded_command.data_per_effect)):
        data = expanded_command.data_per_effect[i]
        if data is None:
            continue
        for move_data in data.move_list:
            round_manager._context.move_character_to(
                move_data.character_id, move_data.to_position
            )
        for damage_data in data.damage_list:
            round_manager._context.apply_damage(
                damage_data.attacker_id,
                damage_data.target_id,
                ValueWithModifiers(damage_data.value, [], []),
                None,
                i,
            )
        for heal_data in data.heal_list:
            round_manager._context.apply_heal(
                heal_data.healer_id,
                heal_data.target_id,
                ValueWithModifiers(heal_data.value, [], []),
                None,
                i,
            )

        for buff_add_event in data.buff_add_list:
            round_manager._context.buff_container.add(buff_add_event)

    for buff_to_remove in expanded_command.admin_buff_remove_list:
        round_manager._context.buff_container.remove(buff_to_remove)


def process_ally_command(
    context: BattlefieldContext, command: CharacterCommand
) -> CommandProcessResult:
    try:
        maybe_expanded_parts, needed_cost = try_expansion_if_valid(context, command)
    except JointSkillFailedError as error:
        settle_joint_failure(context, error)
        raise
    if not maybe_expanded_parts:
        return CommandProcessResult(original_command=command, part_results=[])

    for part_data in maybe_expanded_parts:
        assert (
            isinstance(part_data, CommandPartData)
            and part_data.original_part is not None
        )

    calculators = [
        CommandPartCalculator(part_data, context) for part_data in maybe_expanded_parts
    ]
    assign_taunt_redirects(
        context, command.user_id, calculators, RoundPhaseType.ALLY_ACTION
    )

    results_per_part: list[CommandPartProcessResult] = []
    for part_data, calculator in zip(maybe_expanded_parts, calculators):
        calculator.process(RoundPhaseType.ALLY_ACTION)
        results_per_part.append(
            CommandPartProcessResult(
                expanded_part=part_data,
                log_entries=build_log_entries(calculator),
                redirect_map=calculator.redirect_map,
            )
        )

    # 코스트·체력·아이템은 검증과 실제 처리를 모두 통과한 뒤에만 소모한다.
    user = context.characters[command.user_id]
    user.status.remaining_cost -= needed_cost
    _commit_joint_declarations(context, command, results_per_part)
    _apply_keyword_boost_cost(context, user, command, results_per_part)
    for part in command.parts:
        if part.type_ == ActionType.USE_ITEM and part.item_id is not None:
            context.inventory.consume(command.user_id.name, part.item_id)

    return CommandProcessResult(original_command=command, part_results=results_per_part)


def _commit_joint_declarations(
    context: BattlefieldContext,
    command: CharacterCommand,
    results_per_part: list[CommandPartProcessResult],
) -> None:
    """합동 스킬 선언을 대기로 등록하거나, 짝의 대기에 합류했으면 사용 처리한다.
    전개는 검증 중에도 돌므로 상태는 처리가 끝난 여기서만 바꾼다."""
    user = context.characters[command.user_id]
    for part in command.parts:
        if part.type_ != ActionType.SKILL:
            continue
        skill = _find_skill(user, part)
        if skill is None or not skill.data.is_joint:
            continue
        skill_id = skill.data.id
        pending = joint_partner_of(context, skill_id, command.user_id)
        if pending is not None:
            del context.joint_pending[skill_id]
            context.joint_used.add(skill_id)
            entry = joint_fired_entry(skill_id, command.user_id, pending)
        else:
            context.joint_pending[skill_id] = PendingJointSkill(
                skill_id,
                command.user_id,
                tuple(part.targets),
                source_post_id=command.source_post_id,
            )
            entry = joint_waiting_entry(skill_id, command.user_id)
        for result in results_per_part:
            if result.expanded_part.original_part is part:
                result.log_entries.insert(0, entry)


def _find_skill(user: "CombatCharacter", part: CommandPart) -> Optional[Skill]:
    return next((s for s in user.skills if s.data.id == part.skill_id), None)


def process_enemy_command_on_pre_action(
    context: BattlefieldContext,
    command: CharacterCommand,
    remaining_commands_dict: dict[CharacterId, list[CharacterCommand]],
) -> CommandProcessResult:
    departure = (
        context.find_character_position(command.user_id)
        if command.user_id in context.characters
        else None
    )
    maybe_expanded_parts, needed_cost = try_expansion_if_valid(context, command)
    if not maybe_expanded_parts:
        return CommandProcessResult(original_command=command, part_results=[])

    for part_data in maybe_expanded_parts:
        assert (
            isinstance(part_data, CommandPartData)
            and part_data.original_part is not None
        )

    calculators = [
        CommandPartCalculator(part_data, context) for part_data in maybe_expanded_parts
    ]
    assign_taunt_redirects(
        context, command.user_id, calculators, RoundPhaseType.ENEMY_PRE_ACTION
    )

    results_per_part: list[CommandPartProcessResult] = []
    for part_data, calculator in zip(maybe_expanded_parts, calculators):
        calculator.process(RoundPhaseType.ENEMY_PRE_ACTION)
        results_per_part.append(
            CommandPartProcessResult(
                expanded_part=part_data,
                log_entries=build_log_entries(calculator),
                redirect_map=calculator.redirect_map,
            )
        )

    # 원본 커맨드를 저장 — POST 페이즈에서 도발 등 버프를 반영해 재전개.
    # 이동은 이미 끝났으므로 경로 광역이 볼 출발 열을 선언 직전 위치로 남긴다.
    remaining_commands_dict.setdefault(command.user_id, []).append(
        replace(command, departure_position=departure)
    )

    # 적군은 아직 처리하지 않은 parts가 남아 있어도 선언 시점에 코스트 전부 차감
    user = context.characters[command.user_id]
    user.status.remaining_cost -= needed_cost

    # 키워드 보정 대가도 코스트와 같이 선언 시점에 소모한다 — POST에서 소모하면
    # 재전개마다 중복 소모되거나 아예 누락된다.
    _apply_keyword_boost_cost(context, user, command, results_per_part)

    return CommandProcessResult(original_command=command, part_results=results_per_part)


# 재전개 시점의 버프 상태가 반영되므로, PRE 선언 이후 걸린 도발도 정상 적용된다.
def try_process_enemy_command_on_post_action(
    context: BattlefieldContext,
    user_id: CharacterId,
    remaining_commands: list[CharacterCommand],
) -> list[CommandPartProcessResult]:
    # 실제 제거는 라운드 종료 시점에 한 번에 일어나므로, ALLY_ACTION 중
    # 체력이 0이 된 적은 아직 characters에 남아 있다 — 필드 잔류 여부가
    # 아니라 체력을 직접 봐야 죽은 적의 PRE 선언이 POST에 적용되지 않는다.
    if user_id not in context.characters:
        return []
    if context.characters[user_id].status.curr_hp <= 0:
        return []

    post_parts: list[CommandPartData] = []
    for command in remaining_commands:
        expanded_parts = expand_character_command(command, context)
        for part_data in expanded_parts:
            post_parts.append(part_data.create_new_except_move())

    calculators = [
        CommandPartCalculator(post_part, context) for post_part in post_parts
    ]
    # 정산 때 이동하는 effect가 있으면 뒤 파트는 그 목적지에서 사거리를 잰다 —
    # PRE 검증도 파트를 차례로 따라가며 위치를 갱신했다.
    user_pos = context.find_character_position(user_id)
    for calculator, post_part in zip(calculators, post_parts):
        user_pos = _drop_targets_out_of_range(
            context, user_id, post_part, calculator, user_pos
        )
    assign_taunt_redirects(
        context, user_id, calculators, RoundPhaseType.ENEMY_POST_ACTION
    )

    results: list[CommandPartProcessResult] = []
    for post_part, calculator in zip(post_parts, calculators):
        calculator.process(RoundPhaseType.ENEMY_POST_ACTION)
        results.append(
            CommandPartProcessResult(
                expanded_part=post_part,
                log_entries=build_log_entries(calculator),
                redirect_map=calculator.redirect_map,
            )
        )
    return results


def _drop_targets_out_of_range(
    context: BattlefieldContext,
    user_id: CharacterId,
    part_data: CommandPartData,
    calculator: CommandPartCalculator,
    user_pos: BattlefieldColumnIndex,
) -> BattlefieldColumnIndex:
    """PRE 선언 뒤 아군 행동으로 사거리 밖에 놓인 대상을 POST 대미지에서 뺀다.

    사거리는 선언 시점에만 검증되므로, 여기서 다시 보지 않으면 밀려나거나
    스스로 물러난 대상도 그대로 맞는다. 그 대상에게 걸릴 부가 효과(디버프
    부여·스택 소모)도 같은 공격의 일부라 함께 뺀다. 도발 리다이렉트보다 먼저
    걸러, 빗나간 공격을 도발자가 끌어오지 않게 한다.

    POST 타이밍 effect의 이동은 계산 중에 일어나므로, PRE 검증과 같이
    시전자의 이동 목적지를 이어받아 판정하고, 다음 파트가 이어받도록
    이 파트를 마친 위치를 돌려준다.
    """
    user = context.characters[user_id]
    attack_range = _effective_attack_range(context, user, part_data.original_part)
    # 열 범위 광역은 PRE 검증과 같이 지정한 열 하나로만 본다 — 그 열이
    # 사거리 안이면 범위 전체가 맞고, 밖이면 전부 빗나간다.
    area_center = _area_center_column(user, part_data.original_part)

    for mutable in calculator.data_by_effect:
        if not calculator._damage_processed_in_phase(
            mutable.apply_timing, RoundPhaseType.ENEMY_POST_ACTION
        ):
            continue
        for move_data in mutable.move_list:
            if move_data.character_id == user_id:
                user_pos = move_data.to_position
        out_of_range: list[CharacterId] = []
        for damage_calc in mutable.damage_data_list:
            target_id = damage_calc.base.target_id
            if target_id in out_of_range or target_id not in context.characters:
                continue
            if area_center is not None:
                if not is_reachable_between(
                    columns_for_span(user_pos, user.span), (area_center,), attack_range
                ):
                    out_of_range.append(target_id)
                continue
            # 시전자는 선언한 이동 목적지 기준이라 위치에서 점유 열을 다시
            # 만들고, 대상은 전장에 있는 그대로의 점유 열을 쓴다.
            if not is_reachable_between(
                columns_for_span(user_pos, user.span),
                context.find_character_columns(target_id),
                attack_range,
            ):
                out_of_range.append(target_id)
        if not out_of_range:
            continue

        mutable.damage_data_list = [
            d for d in mutable.damage_data_list if d.base.target_id not in out_of_range
        ]
        mutable.buff_add_data_list = [
            d for d in mutable.buff_add_data_list if d.applied_to not in out_of_range
        ]
        mutable.buff_remove_data_list = [
            d
            for d in mutable.buff_remove_data_list
            if d.base.applied_to not in out_of_range
        ]
        mutable.nullified_effect_list.extend(
            (target_id, "사거리 밖, 대미지 없음") for target_id in out_of_range
        )
    return user_pos


def _effective_attack_range(
    context: BattlefieldContext,
    user: "CombatCharacter",
    original_part: Optional[CommandPart],
) -> int:
    if (
        original_part is not None
        and original_part.type_ == ActionType.USE_ITEM
        and original_part.item_id is not None
    ):
        return context.get_item_data_by_id(original_part.item_id).attack_range
    return user.status[CombatStatType.RANGE]


def try_expansion_if_valid(
    context: BattlefieldContext, command: CharacterCommand
) -> tuple[list[CommandPartData], int]:
    """
    커맨드 실행 전 사전 검증. 문제가 있으면 CommandValidationError를 raise한다.
    검증 항목:
      1. 커맨드 사용자가 전장에 존재하는지
      2. 커맨드 사용자의 체력이 0보다 큰지 (행동 주체 기준. 진영 무관)
      3. 코스트가 충분한지
      4. 이동 목적지에 자리가 남아있는지 (이동 후 user_pos 갱신)
      5. 공격/스킬 대상이 전장에 존재하고 사거리 내인지 (갱신된 위치 기준)
      6. 키워드 보정("+")을 붙였다면 그 사용 조건을 만족하는지
    """

    if command.user_id not in context.characters:
        raise CommandValidationError(error_target_does_not_exist(command.user_id))

    user = context.characters[command.user_id]

    # 아군은 체력이 0이어도 부활 여지 때문에 필드에 남으므로, 행동 주체만
    # 여기서 막는다 — 대상으로 지정되는 것은 여전히 허용된다.
    if user.status.curr_hp <= 0:
        raise CommandValidationError(error_character_is_defeated())

    user_pos = context.find_character_position(command.user_id)

    # 입력한 공백이 등록된 표기와 달라도("스킬_1" vs "스킬 _1") 등록된 표기로
    # 치환해, 이후 검증·전개가 정확한 값을 보게 한다.
    command.parts[:] = [
        replace(
            part,
            skill_id=(
                context.resolve_skill_id(command.user_id, part.skill_id)
                if part.type_ == ActionType.SKILL and part.skill_id is not None
                else part.skill_id
            ),
            item_id=(
                context.resolve_item_id(part.item_id)
                if part.type_ == ActionType.USE_ITEM and part.item_id is not None
                else part.item_id
            ),
            targets=[_resolve_target(context, t) for t in part.targets],
        )
        for part in command.parts
    ]

    command.parts[:] = [
        validate_joint_part(context, command.user_id, part, skill.data)
        if part.type_ == ActionType.SKILL
        and (skill := _find_skill(user, part)) is not None
        and skill.data.is_joint
        else part
        for part in command.parts
    ]

    keyword_part = _validate_keyword_boost(context, user, command)

    for part in command.parts:
        if part.type_ == ActionType.SKILL and part.skill_id is not None:
            skill = next((s for s in user.skills if s.data.id == part.skill_id), None)
            if skill is None:
                raise CommandValidationError(error_skill_not_registered(part.skill_id))
            # "대상 추가" 모드는 "+"를 붙였을 때만 대상을 더 지정할 수 있게 한다.
            if skill.target_rule.target_count_is_area:
                allowed_target_count = 1
            else:
                allowed_target_count = skill.data.target_count + (
                    skill.data.keyword_boost_value
                    if part is keyword_part
                    and skill.data.keyword_mode is KeywordBoostMode.EXTRA_TARGET
                    else 0
                )
            if skill.data.lands_on_target_column and _validate_landing_column(
                context, part
            ):
                allowed_target_count += 1
            if len(part.targets) > allowed_target_count:
                raise CommandValidationError(
                    error_too_many_targets(
                        part.skill_id, allowed_target_count, len(part.targets)
                    )
                )

        elif part.type_ == ActionType.USE_ITEM and part.item_id is not None:
            if not context.allow_item_usage:
                raise CommandValidationError(error_item_not_usable_here())
            if not context.has_item(part.item_id):
                raise CommandValidationError(error_item_does_not_exist(part.item_id))
            item_type = context.get_item_data_by_id(part.item_id).item_type
            if item_type not in (ItemType.CONSUMABLE, ItemType.BATTLE_CONSUMABLE):
                raise CommandValidationError(error_item_not_usable_in_battle())
            if context.inventory.get_count(command.user_id.name, part.item_id) <= 0:
                raise CommandValidationError(error_no_item_in_inventory(part.item_id))
            if context.get_item_data_by_id(part.item_id).effect is None:
                raise CommandValidationError(error_item_has_no_effect())

    # 되는 데까지 처리해주지 않고, 전체 코스트가 부족하면 아예 미처리한다.
    needed_cost = get_total_cost(
        command.parts,
        command.user_id,
        context,
        positions_after=project_holder_positions(command, context),
    )
    if user.status.remaining_cost < needed_cost:
        raise CommandValidationError(
            error_no_remaining_cost(needed_cost, user.status.remaining_cost)
        )

    expanded_command_data_list = expand_character_command(command, context)
    summoned_names: set[CharacterId] = set()
    # 앞 파트가 강제로 옮긴 캐릭터(밀어내기·끌어오기·아군 이동 스킬)는 뒤 파트가
    # 처리될 때 이미 목적지에 있으므로, 사거리도 그 목적지에서 잰다. 시전자
    # 자신은 user_pos가 따로 따라간다. 같은 파트 안에서는 반영하지 않는다 —
    # "대미지를 입히고 옮긴다" 스킬의 사거리는 선언한 대상의 현재 위치 기준이다.
    moved_positions: dict[CharacterId, BattlefieldColumnIndex] = {}

    def target_columns(target_id: CharacterId) -> tuple[BattlefieldColumnIndex, ...]:
        moved_to = moved_positions.get(target_id)
        if moved_to is None:
            return context.find_character_columns(target_id)
        return columns_for_span(moved_to, context.characters[target_id].span)

    for command_data in expanded_command_data_list:
        effective_range = _effective_attack_range(
            context, user, command_data.original_part
        )

        original_part = command_data.original_part
        # 합동 스킬은 사거리를 두 사람 모두 기준으로 짝이 합류할 때만 본다.
        # 먼저 하는 선언과 아래 시전자 한 명 기준의 검증은 건너뛴다.
        joint_part = isinstance(original_part, CommandPart) and _is_joint_part(
            user, original_part
        )
        if joint_part:
            assert isinstance(original_part, CommandPart)
            assert original_part.skill_id is not None
            pending = joint_partner_of(context, original_part.skill_id, command.user_id)
            if pending is not None:
                check_joint_range(
                    context,
                    pending,
                    command.user_id,
                    columns_for_span(user_pos, user.span),
                    target_columns,
                    get_total_cost([original_part], command.user_id, context),
                )

        # 돌진 거리는 이동 전 위치에서 착지 열까지로 본다. 아래 대미지 검증은
        # 이동을 반영한 뒤라 주대상과 같은 열에서 재므로 언제나 통과한다.
        if (
            not joint_part
            and isinstance(original_part, CommandPart)
            and original_part.type_ == ActionType.SKILL
            and _skill_data_of(user, original_part).lands_on_target_column
        ):
            for target_id in original_part.targets:
                if not isinstance(target_id, CharacterId):
                    continue
                if target_id not in context.characters:
                    raise CommandValidationError(error_target_does_not_exist(target_id))
                # 앞 파트가 대상을 옮겼다면 착지 열도 그 목적지다(전개와 같다).
                to_pos = landing_column(
                    context, target_id, tuple(original_part.targets)
                )
                if not any(
                    isinstance(t, BattlefieldColumnIndex) for t in original_part.targets
                ):
                    to_pos = moved_positions.get(target_id, to_pos)
                if not is_reachable_between(
                    columns_for_span(user_pos, user.span), (to_pos,), effective_range
                ):
                    raise CommandValidationError(error_attack_position_too_far(to_pos))

        # 열로 돌진하는 효과도 같은 이유로 이동 전 위치에서 도착 열까지를 본다.
        # 제자리 돌진은 이동 없는 열 광역기가 되므로 거부한다.
        if (
            not joint_part
            and isinstance(original_part, CommandPart)
            and original_part.type_ == ActionType.SKILL
        ):
            for effect in _skill_data_of(user, original_part).effects:
                destination = effect.dash_destination(tuple(original_part.targets))
                if destination is None:
                    continue
                if destination == user_pos:
                    raise CommandValidationError(
                        error_invalid_move_destination(destination)
                    )
                if not is_reachable_between(
                    columns_for_span(user_pos, user.span),
                    (destination,),
                    effective_range,
                ):
                    raise CommandValidationError(
                        error_attack_position_too_far(destination)
                    )

        # 아군 열 광역·빈 열에도 효과를 거는 열 지정은 아래 대미지 검증에 걸리지
        # 않는 열이 있다. 지정한 열마다 사거리를 본다.
        for column in (
            [] if joint_part else _range_checked_column_inputs(user, original_part)
        ):
            if not is_reachable_between(
                columns_for_span(user_pos, user.span), (column,), effective_range
            ):
                raise CommandValidationError(error_attack_position_too_far(column))

        # 열 범위 광역(SkillTargetRuleColumnRange)은 지정한 열만 사거리 안이면
        # 된다. 범위로 넓어진 나머지 열의 대상까지 사거리로 거르면 "중심 열을
        # 사거리 안에 두고 넓게 친다"는 설계가 사거리 큰 시전자 전용이 된다.
        area_center = None if joint_part else _area_center_column(user, original_part)
        moved_in_part: dict[CharacterId, BattlefieldColumnIndex] = {}

        for sub_data in command_data.data_per_effect:
            if sub_data is None:
                continue

            # 소환은 전장에 아직 없는 캐릭터를 다루므로 대상 검증과 따로 본다.
            # 사거리는 보지 않는다 — 열 광역 규칙과 같이 입력한 열 자체에는
            # 사거리 제한이 없다.
            for summon in sub_data.summon_list:
                if summon.character_id in summoned_names:
                    raise CommandValidationError(
                        error_character_already_on_field(summon.character_id)
                    )
                context.check_summon(summon)
                summoned_names.add(summon.character_id)

            # 이동은 damage 검증보다 먼저 처리해 user_pos를 갱신한다. 슬롯 점유는
            # 시전자가 아니라 실제로 이동하는 캐릭터의 진영으로 봐야 한다 —
            # 다른 진영을 밀고 당기는 스킬이 엉뚱한 열을 검사하게 된다.
            for move_data in sub_data.move_list:
                to_pos = move_data.to_position
                mover_id = move_data.character_id
                if mover_id not in context.characters:
                    raise CommandValidationError(error_target_does_not_exist(mover_id))
                mover = context.characters[mover_id]
                if len(columns_for_span(to_pos, mover.span)) < mover.span:
                    raise CommandValidationError(
                        error_span_out_of_board(to_pos, mover.span)
                    )
                if (
                    context.try_find_empty_slot(
                        mover.faction, to_pos, span=mover.span, ignore=mover_id
                    )
                    is None
                ):
                    raise CommandValidationError(error_too_many_characters(to_pos))
                if mover_id == command.user_id:
                    user_pos = to_pos
                else:
                    moved_in_part[mover_id] = to_pos

            for damage_data in sub_data.damage_list:
                target_id = damage_data.target_id
                if target_id not in context.characters:
                    raise CommandValidationError(error_target_does_not_exist(target_id))
                if joint_part:
                    continue

                if area_center is not None:
                    # 이동을 반영한 시전자 위치에서 지정한 열 하나만 본다.
                    if not is_reachable_between(
                        columns_for_span(user_pos, user.span),
                        (area_center,),
                        effective_range,
                    ):
                        raise CommandValidationError(
                            error_attack_position_too_far(area_center)
                        )
                    continue
                if not is_reachable_between(
                    columns_for_span(user_pos, user.span),
                    target_columns(target_id),
                    effective_range,
                ):
                    raise CommandValidationError(
                        error_attack_position_too_far(target_columns(target_id)[0])
                    )

            for heal_data in sub_data.heal_list:
                target_id = heal_data.target_id
                if target_id not in context.characters:
                    raise CommandValidationError(error_target_does_not_exist(target_id))

        moved_positions.update(moved_in_part)

    # keyword_mode가 없는 스킬은 굴림 보정을 받을 대미지가 있는 스킬에만 키워드
    # 보정을 허용한다. 대미지가 실제로 나오는지는 효과 구현체마다 달라 전개해 봐야
    # 알 수 있다.
    if (
        keyword_part is not None
        and keyword_part.type_ == ActionType.SKILL
        and _skill_data_of(user, keyword_part).keyword_mode is None
    ):
        assert keyword_part.skill_id is not None
        has_damage = any(
            damage.value.takes_keyword_roll_bonus
            for command_data in expanded_command_data_list
            if command_data.original_part is keyword_part
            for sub_data in command_data.data_per_effect
            if sub_data is not None
            for damage in sub_data.damage_list
        )
        if not has_damage:
            raise CommandValidationError(
                error_keyword_skill_without_damage(keyword_part.skill_id)
            )

    _validate_move_hp_cost(
        context, user, expanded_command_data_list, keyword_part is not None
    )

    return expanded_command_data_list, needed_cost


def _validate_move_hp_cost(
    context: BattlefieldContext,
    user: "CombatCharacter",
    expanded: list[CommandPartData],
    pays_keyword_cost: bool,
) -> None:
    """이동 체력 대가(MoveData.hp_cost)를 치르고도 체력이 남는지 본다.
    키워드 보정 대가가 같은 체력에서 나가면 그것까지 합쳐 본다 — 따로 보면
    둘 다 통과하고 합쳐서 쓰러진다."""
    hp_cost = sum(
        move.hp_cost
        for command_data in expanded
        for sub_data in command_data.data_per_effect
        if sub_data is not None
        for move in sub_data.move_list
        if move.character_id == user.id
    )
    if not hp_cost:
        return
    required = hp_cost
    if pays_keyword_cost and context.keyword_cost_uses_battle_hp:
        required += game_config().keyword_boost_hp_cost
    if user.status.curr_hp <= required:
        raise CommandValidationError(
            error_move_hp_cost_not_enough_hp(
                required, None if user.hide_hp else user.status.curr_hp
            )
        )


def _validate_landing_column(context: BattlefieldContext, part: CommandPart) -> bool:
    """주대상에 덧붙인 착지 열이 있으면 검증하고 True를 돌려준다.

    열은 하나, 주대상도 하나여야 하며, 그 열은 주대상이 실제로 차지한 열이어야
    한다. 대상이 전장에 없으면 이후 검증이 "찾을 수 없음"으로 돌려준다."""
    columns = [t for t in part.targets if isinstance(t, BattlefieldColumnIndex)]
    if not columns:
        return False
    characters = [t for t in part.targets if isinstance(t, CharacterId)]
    if len(columns) > 1 or len(characters) != 1:
        raise CommandValidationError(error_invalid_command_format())
    target_id = characters[0]
    if target_id in context.characters and columns[0] not in (
        context.find_character_columns(target_id)
    ):
        raise CommandValidationError(
            error_column_not_occupied_by_target(target_id, columns[0])
        )
    return True


def _apply_keyword_boost_cost(
    context: BattlefieldContext,
    user: "CombatCharacter",
    command: CharacterCommand,
    results_per_part: list[CommandPartProcessResult],
) -> None:
    """키워드 보정을 쓴 커맨드라면 체력을 소모하고 "이번 진행에 사용함"을 표시한다.

    소모량은 대미지 계산 파이프라인을 타지 않는 순수 자원 소비다 — 반사/방어
    버프가 개입하거나 "피격" 반응형 버프가 발동해서는 안 되기 때문이다. 대신
    답글·시트 반영이 기존 경로를 그대로 타도록 대미지 로그 엔트리 형태로
    결과에 얹는다(로그 엔트리의 `result`를 보고 체력을 write-back하는
    `bot/log_sheets.py`의 write_back_changed_hp() 참고).

    어느 체력에서 빼는지는 전장이 정한다(`pay_keyword_cost_hp()`) — 결투는
    임시 체력이 아니라 시트의 실제 체력에서 뺀다.
    """
    if not any(part.keyword_boost for part in command.parts):
        return
    if not results_per_part:
        return

    hp_after, max_hp, hp_is_persistent = context.pay_keyword_cost_hp(user)
    user.keyword_date = date.today().isoformat()
    results_per_part[-1].log_entries.append(
        BattleLogEntry(
            target_name=user.id.name,
            kind=BattleLogEntryKind.DAMAGE,
            result=f"대미지 {game_config().keyword_boost_hp_cost}",
            value=game_config().keyword_boost_hp_cost,
            hp_after=hp_after,
            max_hp=max_hp,
            source_labels=("키워드 보정",),
            hp_is_persistent=hp_is_persistent,
        )
    )


def _area_center_column(
    user: "CombatCharacter", part: Optional[CommandPart]
) -> Optional[BattlefieldColumnIndex]:
    """열 범위 광역(target_count_is_area인 규칙) 스킬 파트면 지정한 중심 열,
    아니면 None. 사거리는 이 열 하나로 검증한다."""
    if not isinstance(part, CommandPart) or part.type_ != ActionType.SKILL:
        return None
    skill = next((s for s in user.skills if s.data.id == part.skill_id), None)
    if skill is None or not skill.target_rule.target_count_is_area:
        return None
    return next(
        (t for t in part.targets if isinstance(t, BattlefieldColumnIndex)), None
    )


def _range_checked_column_inputs(
    user: "CombatCharacter", part: Optional[CommandPart]
) -> list[BattlefieldColumnIndex]:
    """열마다 사거리를 보는 규칙(range_checked_per_column)의 스킬 파트면 지정한
    열 목록, 아니면 빈 목록."""
    if not isinstance(part, CommandPart) or part.type_ != ActionType.SKILL:
        return []
    skill = next((s for s in user.skills if s.data.id == part.skill_id), None)
    if skill is None or not skill.target_rule.range_checked_per_column:
        return []
    return [t for t in part.targets if isinstance(t, BattlefieldColumnIndex)]


def _is_joint_part(user: "CombatCharacter", part: CommandPart) -> bool:
    if part.type_ != ActionType.SKILL:
        return False
    skill = _find_skill(user, part)
    return skill is not None and skill.data.is_joint


def _skill_data_of(user: "CombatCharacter", part: CommandPart) -> "SkillData":
    """스킬 파트의 SkillData. 스킬 등록 여부는 이 함수를 부르기 전에 이미
    검증돼 있다(error_skill_not_registered)."""
    skill = next((s for s in user.skills if s.data.id == part.skill_id), None)
    assert skill is not None
    return skill.data


def _validate_keyword_boost(
    context: BattlefieldContext, user: "CombatCharacter", command: CharacterCommand
) -> Optional[CommandPart]:
    """키워드 보정("+") 선언의 사전 조건을 검증하고, 대상 파트를 반환한다.

    "+"가 없으면 None을 반환한다. 대미지 스킬 여부는 커맨드를 전개해 봐야
    알 수 있어 여기서 확인하지 않는다 (try_expansion_if_valid 후반부 참고).
    """
    keyword_parts = [part for part in command.parts if part.keyword_boost]
    if not keyword_parts:
        return None

    if not context.allow_keyword_boost:
        raise CommandValidationError(error_keyword_not_available_here())
    # 1회 제한이 있는 자원이므로 한 커맨드에 두 번 붙이는 것 자체를 막는다.
    if len(keyword_parts) > 1:
        raise CommandValidationError(error_keyword_only_once_per_command())

    keyword_part = keyword_parts[0]
    if keyword_part.type_ not in (ActionType.ATTACK, ActionType.SKILL):
        raise CommandValidationError(error_keyword_unsupported_command())

    if user.status.revival_count < KEYWORD_BOOST_REQUIRED_REVIVAL_COUNT:
        raise CommandValidationError(
            error_keyword_requires_revival(KEYWORD_BOOST_REQUIRED_REVIVAL_COUNT)
        )
    if user.keyword_used:
        raise CommandValidationError(error_keyword_already_used())
    # 체력 소모가 곧 전투불능을 뜻하지 않도록 "초과"를 요구한다.
    available_hp = context.keyword_cost_hp(user)
    if available_hp <= game_config().keyword_boost_hp_cost:
        raise CommandValidationError(
            error_keyword_not_enough_hp(
                game_config().keyword_boost_hp_cost,
                None if user.hide_hp else available_hp,
            )
        )
    return keyword_part


def _resolve_target(
    context: BattlefieldContext, target: "CharacterId | BattlefieldColumnIndex"
) -> "CharacterId | BattlefieldColumnIndex":
    if not isinstance(target, CharacterId):
        return target
    return context.resolve_character_id(target)
