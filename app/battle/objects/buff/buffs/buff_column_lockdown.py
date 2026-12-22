from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Optional

from battle.core.commands.models import BattleLogEntry, BattleLogEntryKind
from battle.objects.buff.buff_base import BuffAddData, BuffBase
from battle.objects.buff.buff_events import BuffEvent, BuffEventCalculatePriority
from battle.objects.buff.damage_factory import make_coefficient_damage_calc
from battle.objects.define import (
    BattlefieldColumnIndex,
    BuffApplyTiming,
    ValueSourceType,
)
from battle.objects.models import CharacterId

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.core.command_calculator import CommandPartCalculator
    from battle.objects.buff.models import BuffData

# 버프 수치 하나에 열과 추가 계수를 함께 싣는다(열은 0~6이라 한 자리).
# 버프는 수치를 하나만 스냅샷할 수 있고, 추가 계수는 부여하는 순간의 열
# 배치로 정해져 만료 시점에는 다시 판정할 수 없다.
_COLUMN_BASE = 10


def encode_lockdown_value(column: int, bonus_coefficient: int) -> int:
    return bonus_coefficient * _COLUMN_BASE + column


def decode_lockdown_value(value: int) -> tuple[int, int]:
    """(열, 추가 계수 %p)."""
    return value % _COLUMN_BASE, value // _COLUMN_BASE


def stack_coefficient_per_stack(
    context: "BattlefieldContext", stack_buff_id: str
) -> int:
    """적층 버프 1스택이 더하는 계수(%p). 그 버프 행의 value_1에 둔다 —
    구역 만료와 스택 소모 스킬이 같은 값을 읽어야 설명과 어긋나지 않는다."""
    return context.get_buff_data_by_id(stack_buff_id).value_2


def consume_all_stacks(
    context: "BattlefieldContext",
    owner: CharacterId,
    stack_buff_id: str,
    log_entries: list[BattleLogEntry],
) -> int:
    """owner가 스스로 쌓은 stack_buff_id를 전부 걷고 걷은 스택 수를 돌려준다."""
    stack_buff = context.get_buff_instance(owner, stack_buff_id, given_by=owner)
    if stack_buff is None or stack_buff.stack_count <= 0:
        return 0
    consumed = stack_buff.stack_count
    context.buff_container.remove(stack_buff.uid)
    log_entries.append(
        BattleLogEntry(
            target_name=owner.name,
            kind=BattleLogEntryKind.BUFF_REMOVE,
            result=f"[{stack_buff_id}]×{consumed} 소모 → 최종 0",
            buff_id=stack_buff_id,
            stack_delta=consumed,
        )
    )
    return consumed


@dataclass(frozen=True)
class ColumnLockdownExpireEvent(BuffEvent):
    """만료되는 라운드 종료에 holder가 그 열에 있으면 부여자의 공격 굴림 ×
    (기본 + 추가 + 부여자의 적층 버프 스택 × 스택당 계수)%를 입히고, 부여자의
    스택을 전부 걷는다."""

    column: int
    bonus_coefficient: int
    base_coefficient: int
    stack_buff_id: str
    is_expiring_this_round: bool
    source_name: str
    buff_label: str

    @property
    def priority(self) -> BuffEventCalculatePriority:
        return BuffEventCalculatePriority.NORMAL

    def is_applied(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        attacker_or_target: Optional[CharacterId],
    ) -> bool:
        if not self.is_expiring_this_round:
            return False
        if not super().is_applied(context, holder, attacker_or_target):
            return False
        return self.column in {c.value for c in context.find_character_columns(holder)}

    def apply(
        self,
        holder: CharacterId,
        attacker_or_target: CharacterId,
        calculator: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        context = calculator.context
        if attacker_or_target not in context.characters:
            return
        effect_data = calculator.data_by_effect[effect_seq_number]
        stack = context.get_buff_stack(attacker_or_target, self.stack_buff_id)
        per_stack = stack_coefficient_per_stack(context, self.stack_buff_id)
        effect_data.damage_data_list.append(
            make_coefficient_damage_calc(
                attacker_id=attacker_or_target,
                target_id=holder,
                value_source=ValueSourceType.STAT_ATK_ROLL,
                source_name=self.source_name,
                coefficient_value=self.base_coefficient
                + self.bonus_coefficient
                + per_stack * stack,
                # 공격이 아니라 구역이 터지는 것이라, 부여자의 "공격할 때" 패시브가
                # 스택을 걷은 직후 다시 쌓지 않게 한다.
                triggers_given_damage_passives=False,
                triggers_received_damage_passives=False,
                source_label=f"{self.buff_label}: {attacker_or_target.name}",
            )
        )
        consume_all_stacks(
            context,
            attacker_or_target,
            self.stack_buff_id,
            effect_data.extra_log_entries,
        )


class BuffColumnLockdown(BuffBase):
    """[구역: N열]: 지정한 열을 수치로 들고 있는 디버프. 지속시간이 끝나는
    라운드 종료에 대상이 그 열에 있으면 부여자가 대미지를 준다(value_0 = 기본
    계수, reference_buff_id = 부여자의 적층 버프). 같은 열에 다시 걸어도
    따로 하나 더 붙는다.

    수치에는 열과 함께 부여 시점에 정한 추가 계수가 들어 있다
    (encode_lockdown_value())."""

    ALWAYS_NEW_INSTANCE: ClassVar[bool] = True
    REQUIRES_GIVER_CHARACTER: ClassVar[bool] = True

    def __init__(
        self,
        given_by: CharacterId,
        applied_to: CharacterId,
        data: "BuffData",
        initial_stack: int = 1,
        value_override: Optional[int] = None,
    ):
        super().__init__(given_by, applied_to, data, initial_stack, value_override)
        # 수치는 열이 덮어쓰므로 시트의 기본 계수를 따로 남긴다.
        self.base_coefficient = data.value

    @classmethod
    def snapshot_value_on_add(
        cls, context: "BattlefieldContext", applied_to: CharacterId
    ) -> Optional[int]:
        return encode_lockdown_value(
            context.find_character_position(applied_to).value, 0
        )

    @property
    def column(self) -> int:
        return decode_lockdown_value(self.value)[0]

    @property
    def timing(self) -> BuffApplyTiming:
        return BuffApplyTiming.ON_ROUND_END

    def create_event(self) -> ColumnLockdownExpireEvent:
        assert self.reference_buff_id is not None
        column, bonus = decode_lockdown_value(self.value)
        return ColumnLockdownExpireEvent(
            condition=self.condition,
            column=column,
            bonus_coefficient=bonus,
            base_coefficient=self.base_coefficient,
            stack_buff_id=self.reference_buff_id,
            is_expiring_this_round=self.duration.remaining_turns == 1,
            source_name=self.id,
            buff_label=self.display_id_label(),
        )

    def display_id_label(self) -> str:
        return f"{self.id}: {BattlefieldColumnIndex(self.column)}열"


def count_lockdown_exits(
    lockdown_columns: set[int], from_column: int, to_column: int
) -> int:
    """from → to로 한 칸씩 지나가며 구역 열에서 구역이 아닌 열로 넘어간 횟수."""
    exits = 0
    step = 1 if to_column > from_column else -1
    column = from_column
    while column != to_column:
        next_column = column + step
        if column in lockdown_columns and next_column not in lockdown_columns:
            exits += 1
        column = next_column
    return exits


@dataclass(frozen=True)
class LockdownExitStackEvent(BuffEvent):
    """이동한 적이 holder가 건 구역 열에서 구역이 아닌 열로 넘어갈 때마다
    holder가 stack_buff_id를 stack_per_exit스택 얻는다."""

    stack_buff_id: str
    stack_per_exit: int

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
        from battle.core.command_calculator import build_buff_add_log_entry

        context = calculator.context
        origin = context.last_move_origin.get(attacker_or_target)
        if origin is None or attacker_or_target not in context.characters:
            return
        lockdown_columns = {
            buff.column
            for buff in context.buff_container.get_buffs_by(attacker_or_target, None)
            if isinstance(buff, BuffColumnLockdown) and buff.given_by == holder
        }
        if not lockdown_columns:
            return
        exits = count_lockdown_exits(
            lockdown_columns,
            origin.value,
            context.find_character_position(attacker_or_target).value,
        )
        if exits <= 0:
            return
        buff_add = BuffAddData(
            given_by=holder,
            applied_to=holder,
            buff_id=self.stack_buff_id,
            stack_value=self.stack_per_exit * exits,
        )
        context.buff_container.add(buff_add)
        calculator.data_by_effect[effect_seq_number].extra_log_entries.append(
            build_buff_add_log_entry(context, buff_add)
        )


class BuffLockdownExitStack(BuffBase):
    """적이 자신이 건 [구역]을 빠져나갈 때마다 reference_buff_id를 value스택
    얻는 패시브 모디파이어. "버프_패시브" 시트 + 트리거 "적 이동 시" 전용이다."""

    @property
    def timing(self) -> BuffApplyTiming:
        return BuffApplyTiming.ON_ENEMY_MOVE

    def create_event(self) -> LockdownExitStackEvent:
        assert self.reference_buff_id is not None
        return LockdownExitStackEvent(
            condition=self.condition,
            stack_buff_id=self.reference_buff_id,
            stack_per_exit=self.value,
        )
