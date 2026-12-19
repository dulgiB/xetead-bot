from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Optional


from battle.core.command_calculator import CommandPartCalculator, build_log_entries
from battle.core.commands.models import BattleLogEntry

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.objects.buff.buff_base import BuffBase
    from battle.objects.buff.buff_events import BuffEvent
    from battle.objects.buff.models import BuffData

from battle.objects.buff.buff_base import BuffAddData, BuffDurationCounter
from battle.objects.define import BuffApplyTiming, CombatStatType, FactionType
from battle.objects.models import BuffUid, CharacterId
from battle.objects.passive_skill.models import (
    PassiveSkillTargetType,
    field_scope_includes,
)
from battle.objects.passive_skill.passive_skill import PassiveSkillWrapperBuff


def _field_scope_of(buff: "BuffBase") -> Optional[PassiveSkillTargetType]:
    """이 버프가 필드 효과의 래퍼면 그 필드 범위를, 아니면 None을 반환한다."""
    if not isinstance(buff, PassiveSkillWrapperBuff):
        return None
    target_type = buff.passive_target_type
    return target_type if buff.is_field_effect else None


class BuffContainer:
    def __init__(self, field: "BattlefieldContext"):
        self._context: "BattlefieldContext" = field
        self._buffs: set[BuffBase] = set()
        # 도발처럼 한 대상이 여러 인스턴스를 동시에 받는 버프에서 "가장 최근에
        # 걸린 것"을 가려내기 위한 일련번호. 재부여도 "다시 최근"으로 친다.
        self._apply_seq = 0

    def _next_apply_seq(self) -> int:
        self._apply_seq += 1
        return self._apply_seq

    def add(self, add_event: "BuffAddData"):
        buff_data = self._context.get_buff_data_by_id(add_event.buff_id)
        add_event = self._with_extra_stack(add_event, buff_data)
        buff_class = buff_data.get_buff_class()
        # PARTITION_UID_BY_VALUE인 버프는 값이 달라야 별개 인스턴스로 유지된다.
        uid_value = (
            add_event.value_override
            if add_event.value_override is not None
            else buff_data.value
        )
        target_uid = buff_class.build_uid(
            add_event.given_by,
            add_event.applied_to,
            buff_data.buff_class_name,
            uid_value,
            buff_id=buff_data.id,
        )
        existing = next((b for b in self._buffs if b.uid == target_uid), None)
        if existing is None and buff_data.merge_across_givers:
            existing = self.get_buff(add_event.applied_to, add_event.buff_id)

        if existing is not None:
            # 적층 불가 버프도 재부여 시 지속시간은 갱신(리셋)한다.
            existing.duration = BuffDurationCounter(
                buff_data.duration_turn_value,
                buff_data.duration_count_value,
                buff_data.duration_count_deduct_condition,
            )
            if buff_data.max_stack is not None:
                existing.stack_count = min(
                    buff_data.max_stack, existing.stack_count + add_event.stack_value
                )
            if add_event.value_override is not None:
                existing.value = add_event.value_override
            existing.applied_at = self._next_apply_seq()
            return

        # 처음 거는 경우도 상한으로 자른다 — 추가 스택 보정이나 "최대치까지
        # 채우는" 효과가 한 번에 max_stack보다 많이 부여할 수 있다.
        stack_value = add_event.stack_value
        if buff_data.max_stack is not None:
            stack_value = min(buff_data.max_stack, stack_value)
        new_buff = buff_data.to_buff_instance(
            add_event.given_by,
            add_event.applied_to,
            stack_value,
            value_override=add_event.value_override,
        )
        new_buff.applied_at = self._next_apply_seq()
        self._buffs.add(new_buff)
        new_buff.on_added(self._context)

    def _with_extra_stack(
        self, add_event: "BuffAddData", buff_data: "BuffData"
    ) -> "BuffAddData":
        """부여자에게 걸린 추가 스택 보정(SkillEffectExtraStackBonus)을 얹는다.
        스킬·패시브·아이템 어느 경로로 부여하든 여기를 지나므로 한 곳에서
        처리한다."""
        if buff_data.max_stack is None or add_event.stack_value <= 0:
            return add_event
        giver = self._context.characters.get(add_event.given_by)
        if giver is None or not giver.status.extra_stack_bonus:
            return add_event
        return replace(
            add_event,
            stack_value=add_event.stack_value + giver.status.extra_stack_bonus,
        )

    def restore(
        self,
        *,
        buff_id: str,
        given_by: CharacterId,
        applied_to: CharacterId,
        stack_count: int = 1,
        remaining_turns: Optional[int] = None,
        remaining_count: Optional[int] = None,
        value_override: Optional[int] = None,
        applied_at: Optional[int] = None,
    ) -> "BuffBase":
        """스냅샷의 버프 인스턴스를 그대로 되살린다(봇 재기동 복원 전용).

        add()로는 대신할 수 없다 — add()는 "지금 새로 부여한다"는 뜻이라
        지속시간을 시트 값으로 리셋하고 스택을 더하는데, 복원은 남은 턴/횟수와
        스택을 스냅샷 그대로 이어받아야 하기 때문이다.

        이미 같은 uid의 인스턴스가 있으면("전투 시작" 트리거가 복원보다 먼저
        걸어 둔 경우) 새로 만들지 않고 그 인스턴스를 스냅샷 값으로 맞춘다.
        """
        buff_data = self._context.get_buff_data_by_id(buff_id)
        uid_value = value_override if value_override is not None else buff_data.value
        target_uid = buff_data.get_buff_class().build_uid(
            given_by,
            applied_to,
            buff_data.buff_class_name,
            uid_value,
            buff_id=buff_data.id,
        )
        buff = next((b for b in self._buffs if b.uid == target_uid), None)
        if buff is None:
            buff = buff_data.to_buff_instance(
                given_by, applied_to, stack_count, value_override=value_override
            )
            self._buffs.add(buff)
            buff.on_added(self._context)
        buff.stack_count = stack_count
        buff.duration.remaining_turns = remaining_turns
        buff.duration.remaining_count = remaining_count
        if value_override is not None:
            buff.value = value_override
        # 일련번호도 스냅샷 값을 이어받되 컨테이너의 카운터를 함께 끌어올린다 —
        # 그러지 않으면 복원 이후 새로 걸린 도발이 복원된 도발보다 오래된
        # 것으로 잡혀 "가장 최근에 걸린 것이 우선"이 뒤집힌다.
        buff.applied_at = (
            applied_at if applied_at is not None else self._next_apply_seq()
        )
        self._apply_seq = max(self._apply_seq, buff.applied_at)
        return buff

    def add_passive_wrapper(self, buff: "BuffBase") -> None:
        """PassiveSkillWrapperBuff 등록 전용. BuffData 없이 직접 생성된 인스턴스를 추가한다."""
        self._buffs.add(buff)

    def add_unlisted(self, buff: "BuffBase") -> None:
        """ "버프" 시트를 거치지 않고 만든 인스턴스(부적 버프 등)를 새로
        부여한다. 같은 uid가 이미 있으면 그쪽을 빼고 갈아 끼운다."""
        self.remove(buff.uid)
        buff.applied_at = self._next_apply_seq()
        self._buffs.add(buff)
        buff.on_added(self._context)

    def remove(self, buff_uid: BuffUid) -> None:
        for buff in self._buffs:
            if buff.uid == buff_uid:
                self._buffs.remove(buff)
                buff.on_removed(self._context)
                return

    def remove_buffs_given_by(self, given_by: CharacterId) -> None:
        """given_by가 부여한 버프를 전부 제거한다(그 자신에게 등록된 패시브
        래퍼 포함). 필드 효과를 걷을 때 그 효과가 뿌려 둔 버프까지 함께
        회수하는 용도다 — 필드 효과의 홀더 센티넬은 효과마다 고유하므로
        given_by만으로 자기 것과 남의 것이 갈린다."""
        removed = {buff for buff in self._buffs if buff.given_by == given_by}
        self._buffs -= removed
        for buff in removed:
            buff.on_removed(self._context)

    def clear(self):
        removed, self._buffs = self._buffs, set()
        for buff in removed:
            buff.on_removed(self._context)

    def get_buffs_by(self, char_id: CharacterId, timing: Optional[BuffApplyTiming]):
        if timing is None:
            return [buff for buff in self._buffs if buff.applied_to == char_id]
        else:
            return [
                buff
                for buff in self._buffs
                if buff.applied_to == char_id and timing == buff.timing
            ]

    def get_buff(
        self,
        char_id: CharacterId,
        buff_id: str,
        given_by: Optional[CharacterId] = None,
    ) -> Optional["BuffBase"]:
        """(applied_to, id) 조합은 여러 부여자가 각자 별개 인스턴스로 동시에
        보유할 수 있다(도발 등 — 기본 build_uid()가 given_by를 포함하므로).
        given_by를 생략하면(None) 그중 아무 인스턴스나(내부 set 순서 의존,
        비결정적) 반환하므로, 특정 부여자의 인스턴스가 필요한 호출측은
        반드시 given_by를 넘겨야 한다."""
        return next(
            (
                buff
                for buff in self._buffs
                if buff.applied_to == char_id
                and buff.id == buff_id
                and (given_by is None or buff.given_by == given_by)
            ),
            None,
        )

    def _apply_round_events(self, timing: BuffApplyTiming) -> list[BattleLogEntry]:
        # 쓰러진 적은 라운드 종료까지 필드에 남아 있을 뿐이라, 그에게 걸린
        # 지속 대미지 등이 돌면 이미 0인 체력에 결과 줄만 붙는다.
        event_pairs = [
            (buff.create_event(), buff.given_by, buff.applied_to)
            for buff in self._buffs
            if buff.timing == timing
            and not self._context.is_eliminated(buff.applied_to)
        ]
        event_pairs.sort(key=lambda x: x[0].priority.value)

        buff_calculator = CommandPartCalculator.create_empty_for_buff(self._context)
        for event, given_by, applied_to in event_pairs:
            if event.is_applied(self._context, applied_to, given_by):
                event.apply(applied_to, given_by, buff_calculator, 0)
        buff_calculator.process(None)
        return build_log_entries(buff_calculator)

    def _collect_reactive_event_pairs(
        self,
        timing: BuffApplyTiming,
        required_faction: FactionType,
        in_scope: Callable[[CharacterId], bool],
        *,
        subject_faction: FactionType,
    ) -> list[tuple["BuffEvent", CharacterId]]:
        """timing이 일치하고, holder의 진영이 required_faction과 같으며,
        in_scope(holder_id)가 True인 버프들의 (event, holder_id) 목록을
        priority 순으로 정렬해 반환한다. "같은 열"/"사거리 내" 등 범위
        판정 방식만 다른 반응형 트리거들(on_character_damaged 등)이 공유한다.

        필드 효과는 이 판정을 탈 홀더가 없다(전장에 없는 센티넬이다). 대신
        효과의 필드 범위가 **사건 당사자**(subject_faction)의 진영을 포함하는지로
        가린다 — required_faction은 "반응하는 쪽"의 진영이라 훅마다 의미가
        달라(이동은 foe_faction, 피격은 당사자 진영) 필드 효과 기준으로는 쓸 수
        없다. 위치가 없으므로 in_scope도 적용하지 않는다.
        """
        event_pairs: list[tuple["BuffEvent", CharacterId]] = []
        for buff in self._buffs:
            if buff.timing != timing:
                continue

            field_scope = _field_scope_of(buff)
            if field_scope is not None:
                if field_scope_includes(field_scope, subject_faction):
                    event_pairs.append((buff.create_event(), buff.applied_to))
                continue

            holder_char = self._context.characters.get(buff.applied_to)
            if holder_char is None or holder_char.faction != required_faction:
                continue
            if not in_scope(buff.applied_to):
                continue
            event_pairs.append((buff.create_event(), buff.applied_to))

        event_pairs.sort(key=lambda x: x[0].priority.value)
        return event_pairs

    def _apply_reactive_events(
        self,
        event_pairs: list[tuple["BuffEvent", CharacterId]],
        attacker_or_target: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        for event, holder in event_pairs:
            if event.is_applied(self._context, holder, attacker_or_target):
                event.apply(holder, attacker_or_target, calculator, effect_seq_number)

    def _is_in_range_of(self, holder_id: CharacterId, target_id: CharacterId) -> bool:
        """홀더의 사거리 안에 target이 있는지."""
        holder_char = self._context.characters[holder_id]
        holder_range = holder_char.status[CombatStatType.RANGE]
        return self._context.can_reach(holder_id, target_id, holder_range)

    def on_enemy_move(
        self,
        moved_char_id: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        """이동 시(자발적/강제 모두) ON_ENEMY_MOVE 타이밍 패시브/버프를 발동한다.

        대미지 적용은 별도의 즉시-확정 계산기로 처리해 이동 종류
        (PRE 선언/강제 이동 등)에 관계없이 항상 그 자리에서 HP에 반영되게
        하되, 그 결과 로그는 이동을 유발한 calculator/effect_seq_number의
        extra_log_entries에 실어 build_log_entries()가 같은 CommandPart의
        로그로 함께 내보내게 한다(같은 calculator/effect를 그대로 재사용하지
        않는 이유는 command_calculator.py의 PRE/POST 분기 참고 — 적이 스스로
        선언한 이동은 PRE에서 _process_damage가 호출되지 않아 대미지가
        누락된다).
        """
        moved_char = self._context.characters.get(moved_char_id)
        if moved_char is None:
            return

        event_pairs = self._collect_reactive_event_pairs(
            BuffApplyTiming.ON_ENEMY_MOVE,
            moved_char.foe_faction,
            lambda _: True,
            subject_faction=moved_char.faction,
        )
        if not event_pairs:
            return

        buff_calculator = CommandPartCalculator.create_empty_for_buff(self._context)
        for event, holder in event_pairs:
            if event.is_applied(self._context, holder, moved_char_id):
                event.apply(holder, moved_char_id, buff_calculator, 0)
        buff_calculator.process(None)

        calculator.data_by_effect[effect_seq_number].extra_log_entries.extend(
            build_log_entries(buff_calculator)
        )

    def on_character_damaged(
        self,
        damaged_char_id: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        """damaged_char_id가 대미지를 받을 때, 같은 진영·같은 열(자신 포함)에
        있는 캐릭터가 보유한 ALLY_DAMAGED 타이밍 버프를 발동한다. 도구는 이미
        처리 중인 calculator/effect_seq_number를 그대로 재사용해, 반응으로
        추가되는 버프/대미지/힐이 같은 effect의 로그에 함께 기록되게 한다."""
        damaged_char = self._context.characters.get(damaged_char_id)
        if damaged_char is None:
            return
        self._context.damaged_this_round.add(damaged_char_id)

        event_pairs = self._collect_reactive_event_pairs(
            BuffApplyTiming.ALLY_DAMAGED,
            damaged_char.faction,
            lambda holder_id: self._context.shares_column(holder_id, damaged_char_id),
            subject_faction=damaged_char.faction,
        )
        self._apply_reactive_events(
            event_pairs, damaged_char_id, calculator, effect_seq_number
        )

    def on_ally_in_range_damaged(
        self,
        damaged_char_id: CharacterId,
        attacker_id: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        """damaged_char_id가 대미지를 받을 때, holder의 사거리 이내(자신 포함)·
        같은 진영인 캐릭터가 보유한 ALLY_IN_RANGE_DAMAGED 타이밍 버프를
        발동한다. on_character_damaged(ALLY_DAMAGED, 같은 열 기준)와 달리
        사거리를 기준으로 한다는 점만 다르다.

        이벤트의 attacker_or_target에는 공격자(attacker_id)를 전달한다 —
        반격 등 홀더가 공격자에게 무언가를 하는 반응을 표현하기 쉽도록.
        """
        damaged_char = self._context.characters.get(damaged_char_id)
        if damaged_char is None or attacker_id not in self._context.characters:
            return
        event_pairs = self._collect_reactive_event_pairs(
            BuffApplyTiming.ALLY_IN_RANGE_DAMAGED,
            damaged_char.faction,
            lambda holder_id: self._is_in_range_of(holder_id, damaged_char_id),
            subject_faction=damaged_char.faction,
        )
        self._apply_reactive_events(
            event_pairs, attacker_id, calculator, effect_seq_number
        )

    def on_ally_in_range_attacked(
        self,
        attacker_id: CharacterId,
        target_id: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        """attacker_id가 target_id를 공격할 때, holder의 사거리 이내·같은
        진영인 캐릭터(자신 포함)가 보유한 ALLY_IN_RANGE_ATTACKED 타이밍
        버프를 발동한다. holder 자신이 공격자가 아니어도 발동한다는 점에서
        일반 ON_ACTION(ON_ATTACK) 버프와 다르다.

        이벤트의 attacker_or_target에는 공격 대상(target_id)을 전달한다 —
        "그 대상에게도 대미지를 입힌다" 같은 반응을 표현하기 쉽도록.
        """
        attacker_char = self._context.characters.get(attacker_id)
        if attacker_char is None or target_id not in self._context.characters:
            return
        event_pairs = self._collect_reactive_event_pairs(
            BuffApplyTiming.ALLY_IN_RANGE_ATTACKED,
            attacker_char.faction,
            lambda holder_id: self._is_in_range_of(holder_id, attacker_id),
            subject_faction=attacker_char.faction,
        )
        self._apply_reactive_events(
            event_pairs, target_id, calculator, effect_seq_number
        )

    def on_battle_end(
        self, applied_to: Optional[CharacterId] = None
    ) -> list[BattleLogEntry]:
        """전투 종료 시점에 모든 버프의 on_battle_end() 훅을 호출하고,
        정산 결과가 있는 것들을 모아 반환한다.

        `applied_to`를 주면 그 캐릭터에게 걸린 버프만 처리한다 — 전투 도중
        자진 기권으로 먼저 빠지는 캐릭터의 전투 종료 처리를 그 자리에서
        치르기 위해서다(빠지면 버프가 함께 사라진다)."""
        entries = []
        for buff in list(self._buffs):
            if applied_to is not None and buff.applied_to != applied_to:
                continue
            entry = buff.on_battle_end(self._context)
            if entry is not None:
                entries.append(entry)
        return entries

    def on_enemy_post_action(self) -> None:
        self._apply_round_events(BuffApplyTiming.ON_ENEMY_POST_ACTION)

    def on_enemy_post_action_resolved(self) -> None:
        self._apply_round_events(BuffApplyTiming.ON_ENEMY_POST_ACTION_RESOLVED)

    def on_battle_start(self) -> None:
        self._apply_round_events(BuffApplyTiming.ON_BATTLE_START)

    def on_round_start(self):
        # 전환된 버프도 그 라운드의 "라운드 시작" 이벤트를 받도록 먼저 바꾼다.
        self._convert_on_round_start()
        self._apply_round_events(BuffApplyTiming.ON_ROUND_START)

    def _convert_on_round_start(self) -> None:
        conversions = [
            (buff, converted_id)
            for buff in self._buffs
            if (converted_id := buff.round_start_conversion()) is not None
        ]
        for buff, converted_id in conversions:
            self.remove(buff.uid)
            if buff.applied_to not in self._context.characters:
                continue
            self.add(BuffAddData(buff.given_by, buff.applied_to, converted_id))

    def on_round_end(self) -> tuple[list[BattleLogEntry], list[BuffUid]]:
        """라운드 종료 이벤트를 처리하고 지속시간을 1턴 차감한다.

        차감은 부여 시점과 무관하게 필드의 모든 버프에 똑같이 적용된다 —
        대련/결투/상시전투도 본 전투와 같은 규칙을 쓴다(`PracticeRoundManager`
        참고). 그래서 이 구조에서 라운드의 마지막 행동 차례에 걸린 1턴짜리
        효과는 상대에게 행동 기회를 주지 못한 채 사라지므로, 상대가 그 상태로
        행동하기를 기대하는 효과는 2턴 이상으로 적는다.
        """
        log_entries = self._apply_round_events(BuffApplyTiming.ON_ROUND_END)

        buffs_to_remove: list[BuffBase] = []
        for buff in self._buffs:
            buff.duration.deduct_turn()
            if buff.duration.finished:
                buffs_to_remove.append(buff)

        if buffs_to_remove:
            for buff in buffs_to_remove:
                self._buffs.remove(buff)
                buff.on_removed(self._context)
            return log_entries, [buff.uid for buff in buffs_to_remove]

        return log_entries, []
