import abc
import itertools
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal, Optional, Self

from battle.core.commands.define import RoundPhaseType
from battle.objects.buff.buff_events import BuffEvent
from battle.objects.buff.conditions import Condition
from battle.objects.buff.models import BuffData
from battle.objects.define import (
    BuffApplyTiming,
    BuffType,
    BuffCountDeductCondition,
    ValueSourceType,
    ValueType,
)
from battle.objects.models import BuffUid, CharacterId

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.core.commands.models import BattleLogEntry


_instance_serial = itertools.count()


@dataclass(frozen=True, eq=True)
class BuffAddData:
    given_by: CharacterId
    applied_to: CharacterId
    buff_id: str

    # 에너미 커맨드는 나눠서 처리하기 때문에 선행 버프와 후행 버프가 있음
    add_timing: Optional[
        Literal[RoundPhaseType.ENEMY_PRE_ACTION, RoundPhaseType.ENEMY_POST_ACTION]
    ] = None

    # 적층형 버프에 한 번에 더할 스택 수 (max_stack이 없는 버프에는 영향 없음)
    stack_value: int = 1

    # 조건부 부여 게이트: gate_value_source가 설정돼 있으면 처리 시점에
    # (CONSUMED_BUFF_STACK 등으로 계산한) 값이 gate_value 미만일 때 부여를 건너뛴다.
    gate_value_source: Optional[ValueSourceType] = None
    gate_value: Optional[int] = None

    # 부여 시점에 계산한 수치를 버프 수치로 스냅샷해야 하는 경우 전용
    # (예: 다른 버프의 현재 스택 수 × 계수). None이면 시트의 value를 쓴다.
    value_override: Optional[int] = None


@dataclass(frozen=True, eq=True)
class BuffRemoveData:
    """적층형 버프의 스택을 일부 제거 요청한다. 즉시 mutate하지 않고 선언적으로
    보관되며, 실제 제거는 CommandPartCalculator.process() 시점에 이뤄진다."""

    applied_to: CharacterId
    buff_id: str
    requested_amount: int
    # True면 같은 effect의 대미지를 적용한 **뒤에** 차감한다. 소모하는 그
    # 일격 자신은 아직 그 버프가 걸린 상태를 보고 계산해야 하는 마무리기용
    # (예: 스택을 전부 터뜨리는 대미지가 "그 디버프가 걸린 적" 조건 패시브의
    # 보정을 받아야 하는 경우).
    # ValueSourceType.CONSUMED_BUFF_STACK으로 소모량을 읽어 대미지를 만드는
    # 효과와는 함께 쓸 수 없다 — 그쪽은 대미지 계산 시점에 차감이 이미
    # 끝나 있어야 한다.
    after_damage: bool = False


class BuffDurationCounter:
    def __init__(
        self,
        duration_turn_value: Optional[int],
        duration_count_value: Optional[int],
        count_deduct_condition: Optional[BuffCountDeductCondition],
    ):
        self.remaining_turns = duration_turn_value
        self.remaining_count = duration_count_value
        self.count_deduct_condition = count_deduct_condition

    @property
    def is_passive(self) -> bool:
        return self.remaining_turns is None and self.remaining_count is None

    def deduct_turn(self):
        if self.remaining_turns is not None:
            self.remaining_turns -= 1

    def deduct_count(self, condition: BuffCountDeductCondition):
        if (
            self.remaining_count is not None
            and condition == self.count_deduct_condition
        ):
            self.remaining_count -= 1

    @property
    def finished(self) -> bool:
        if self.is_passive:
            return False
        elif self.remaining_turns is not None and self.remaining_count is not None:
            return self.remaining_turns == 0 or self.remaining_count == 0
        elif self.remaining_turns is not None:
            return self.remaining_turns == 0
        elif self.remaining_count is not None:
            return self.remaining_count == 0
        return True

    def display_text(self, stack_count: Optional[int] = None) -> str:
        """ "(N턴/M회)" 또는 "(N턴/M스택)" 형식의 표시 텍스트.

        stack_count는 적층형 버프(max_stack이 있는 버프)에 한해 호출측이
        넘긴다. 구조상 적층형 버프는 duration_count_value(횟수)를 쓰지
        않으므로 M회/M스택이 함께 나타나는 경우는 없다. 아무 것도 표시할
        내용이 없으면(패시브 + 비적층) 빈 문자열."""
        parts = []
        if self.remaining_turns is not None:
            parts.append(f"{self.remaining_turns}턴")
        if self.remaining_count is not None:
            parts.append(f"{self.remaining_count}회")
        if stack_count is not None:
            parts.append(f"{stack_count}스택")
        return f" ({'/'.join(parts)})" if parts else ""


class BuffBase(abc.ABC):
    # True면 uid에 value가 포함되어, 같은 부여자·대상이라도 값(예: 스냅샷한
    # 열 번호)이 다르면 별개 인스턴스로 동시에 유지된다. False면 값이 달라도
    # 하나로 병합돼 지속시간만 갱신되고 값은 덮어쓰인다.
    PARTITION_UID_BY_VALUE: ClassVar[bool] = False

    # True면 uid에 버프 id가 포함되어, 같은 부여자·대상이라도 "버프" 시트의
    # 행(id)이 다르면 별개 인스턴스로 동시에 유지된다. 조건만 다른 공격력
    # 증가 둘처럼 같은 클래스를 여러 행이 쓰는 버프용이다. False면 클래스가
    # 같으면 하나로 병합된다.
    PARTITION_UID_BY_ID: ClassVar[bool] = False

    # True면 다시 걸어도 기존 인스턴스를 갱신하지 않고 언제나 따로 하나 더
    # 붙는다. 만료 시점에 터지는 구역형 디버프용이다 — 갱신하면 매 라운드 같은
    # 열에 다시 걸 때마다 만료가 한 턴씩 밀려 영영 터지지 않는다.
    ALWAYS_NEW_INSTANCE: ClassVar[bool] = False

    # True면 부여자가 전장의 캐릭터여야 동작한다 — 공격을 부여자에게 끌어오거나
    # 부여자의 스탯으로 대미지를 굴리는 버프. admin이 부여자 없이("시스템")
    # 걸면 공격이 전장에 없는 대상으로 유도돼 사라지는 식으로 조용히 깨진다.
    REQUIRES_GIVER_CHARACTER: ClassVar[bool] = False

    def __init__(
        self,
        given_by: CharacterId,
        applied_to: CharacterId,
        data: BuffData,
        initial_stack: int = 1,
        value_override: Optional[int] = None,
    ):
        self.id = data.id
        self.given_by = given_by
        self.applied_to = applied_to
        # BuffContainer.add()가 일련번호로 덮어쓴다 — "가장 최근에 걸린 [도발]이
        # 우선" 같은 판정용. 기본값 0은 add()를 거치지 않는 경로(패시브 래퍼
        # 등)의 최하위 우선순위다.
        self.applied_at: int = 0

        # 값은 버프 생성 시점에 정해져서 이후 변동되지 않는다.
        self.value = value_override if value_override is not None else data.value
        self.value_type = data.value_type
        self.value_2 = data.value_2

        self.uid = self.build_uid(
            given_by, applied_to, data.buff_class_name, self.value, buff_id=data.id
        )

        self.duration = BuffDurationCounter(
            data.duration_turn_value,
            data.duration_count_value,
            data.duration_count_deduct_condition,
        )
        self.condition = data.condition
        self.buff_type = data.buff_type

        # None이면 적층 불가 버프.
        self.max_stack = data.max_stack
        self.stack_count = initial_stack

        # 다른 버프의 id를 참조하는 효과 전용.
        self.reference_buff_id = data.reference_buff_id

    @classmethod
    def build_uid(
        cls,
        given_by: CharacterId,
        applied_to: CharacterId,
        class_name: str,
        value: int,
        *,
        buff_id: str,
    ) -> BuffUid:
        """BuffContainer.add()의 중복/재부여 판정과 __init__이 공유하는 uid
        계산. 대부분의 버프는 value와 id를 무시하고 (given_by, applied_to,
        class_name) 기준으로 판정한다."""
        name = class_name
        if cls.PARTITION_UID_BY_ID:
            name = f"{name}@{buff_id}"
        if cls.PARTITION_UID_BY_VALUE:
            name = f"{name}:{value}"
        if cls.ALWAYS_NEW_INSTANCE:
            name = f"{name}#{next(_instance_serial)}"
        return BuffUid(given_by, applied_to, name)

    @classmethod
    def _create_bare(
        cls,
        *,
        id_: str,
        uid: BuffUid,
        given_by: CharacterId,
        applied_to: CharacterId,
        value: int = 0,
        value_type: Optional[ValueType] = None,
        value_2: int = 0,
        condition: Optional[Condition] = None,
        reference_buff_id: Optional[str] = None,
    ) -> Self:
        """ "버프" 시트의 BuffData 없이 필드를 직접 채워 인스턴스화한다
        (__init__은 BuffData를 요구하므로 우회 경로가 필요한 곳 전용 —
        패시브 스킬 래퍼, 패시브 버프 모디파이어 값 템플릿). BuffBase에
        필드가 추가되면 이 메서드 하나만 맞추면 된다."""
        obj = object.__new__(cls)
        obj.id = id_
        obj.uid = uid
        obj.given_by = given_by
        obj.applied_to = applied_to
        obj.applied_at = 0
        obj.value = value
        obj.value_2 = value_2
        obj.value_type = value_type
        obj.duration = BuffDurationCounter(None, None, None)
        obj.condition = condition
        # 패시브 래퍼/모디파이어 템플릿은 버프 목록에 노출되지도, 버프/디버프
        # 집계에 잡히지도 않아야 한다.
        obj.buff_type = BuffType.NEUTRAL
        obj.max_stack = None
        obj.stack_count = 1
        obj.reference_buff_id = reference_buff_id
        return obj

    def __hash__(self):
        return hash(self.uid)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, BuffBase):
            return NotImplemented
        return self.uid == other.uid

    def get_target_override(self) -> Optional[CharacterId]:
        return None

    def makes_holder_ignore_taunt(self) -> bool:
        """True면 보유자가 하는 모든 공격이 도발을 무시한다(BuffIgnoreTaunt).
        대상을 정하는 단계가 이 값을 읽는다 — taunt_redirect.holder_ignores_taunt()."""
        return False

    @classmethod
    def snapshot_value_on_add(
        cls, context: "BattlefieldContext", applied_to: CharacterId
    ) -> Optional[int]:
        """부여 시점의 대상 상태를 수치로 잡아 두는 버프가, 그 수치를 정해
        줄 스킬 효과 없이 부여될 때(admin 강제 부여) 쓸 값. None이면 시트의
        value_0을 그대로 쓴다."""
        return None

    def display_id_label(self) -> str:
        """버프 표시용 id 라벨. 기본은 id 그대로. 부여자에 따라 대상이
        달라지는 버프(도발 등)는 오버라이드해서 부여자 이름을 덧붙인다."""
        return self.id

    def get_description(self, context: "BattlefieldContext") -> str:
        """버프 설명 텍스트. 기본은 "버프" 시트에서 id로 조회. 시트에
        등록되지 않은 버프(패시브 스킬 래핑 등)는 오버라이드해야 한다."""
        return context.get_buff_data_by_id(self.id).description

    def get_sacrifice_override(self) -> Optional[CharacterId]:
        return None

    def round_start_conversion(self) -> Optional[str]:
        """라운드가 시작될 때 이 버프를 걷고 대신 걸 버프 id. None이면 그대로
        둔다(BuffContainer.on_round_start())."""
        return None

    def on_added(self, context: "BattlefieldContext") -> None:
        """BuffContainer에 새 인스턴스로 등록된 직후 호출된다(재부여로 기존
        인스턴스가 갱신될 때는 부르지 않는다). 걸려 있는 동안 CombatStats에
        상태를 얹어 두는 버프(부적 버프 등)가 오버라이드한다."""

    def on_removed(self, context: "BattlefieldContext") -> None:
        """BuffContainer에서 빠진 직후 호출된다 — 지속시간 만료, 명시적 제거,
        대상 퇴장 등 경로와 무관하게. on_added()로 얹은 상태를 되돌린다."""

    def on_battle_end(
        self, context: "BattlefieldContext"
    ) -> Optional["BattleLogEntry"]:
        """전투 종료 시점에 호출된다. 정산 결과(HP 변동 등)가 있으면
        전투 종료 답글에 표시할 BattleLogEntry를 반환한다. 기본은 아무
        동작도 하지 않는다."""
        return None

    @property
    @abc.abstractmethod
    def timing(self) -> BuffApplyTiming:
        pass

    @abc.abstractmethod
    def create_event(self) -> BuffEvent:
        pass
