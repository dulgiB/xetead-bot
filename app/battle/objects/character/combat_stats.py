from typing import Optional

from battle.objects.define import (
    REVIVAL_COUNT_FOR_EXTRA_COST,
    CombatStatType,
    MagicResistanceType,
)
from battle.objects.models import FloatValueModifier
from utils.game_config import current as game_config


class CombatStats:
    def __init__(
        self,
        attack: int,
        max_hp: int,
        attack_range: int,
        magic_resistance: MagicResistanceType,
        is_magic_attacker: bool,
        max_cost: int,
        curr_hp: Optional[int] = None,
        revival_count: int = 0,
    ):
        self._base_atk = attack
        self._base_attack_range = attack_range
        self._curr_hp = curr_hp if curr_hp is not None else max_hp
        self._max_hp = max_hp
        self._m_res = magic_resistance
        self._is_magic_attacker = is_magic_attacker
        self._revival_count = revival_count
        # "부활 N회 상태처럼 취급"하는 상시 효과(부적 등)가 얹는 (출처, 하한).
        # 같은 값이 여러 출처에서 겹칠 수 있어 하나씩 정확히 되돌리려면 목록이어야
        # 한다. 출처는 받는 대미지 계산식에 표시할 이름이다.
        self._revival_count_floors: list[tuple[str, int]] = []

        self._max_cost = max_cost

        # 필드 효과가 얹는 스탯 증감. 버프가 아니라 전장 상태이므로
        # BuffedStats(계산기 안에서만 사는 객체)가 아니라 여기에 둔다 —
        # 사거리는 사거리 검증·범위 조건·필드 시트 표시가 모두 이 값을
        # 직접 읽으므로, 여기 얹지 않으면 아무 데도 반영되지 않는다.
        self._stat_offsets: dict[CombatStatType, int] = {}

        # 필드 효과·부적이 얹는 적층형 사용 여부별 보정의 (출처, 값). 출처마다
        # 하나씩 되돌려야 하고 계산식에 출처 이름을 보여야 해서 목록으로 둔다.
        self._extra_stack_bonuses: list[tuple[str, int]] = []

        # 패시브 스킬 무효화(SkillEffectSuppressPassives)를 얹은 출처 수.
        # 같은 효과가 여러 출처에서 겹쳐도 하나씩 되돌릴 수 있게 개수로 센다.
        self._passive_suppressions = 0
        self._non_stacker_damage_bonuses: list[tuple[str, int]] = []

        self._curr_cost = self[CombatStatType.COST_PER_TURN]
        self._round_max_cost: Optional[int] = None

    def __getitem__(self, item: CombatStatType) -> int:
        return self._base_stat(item) + self._stat_offsets.get(item, 0)

    def _base_stat(self, item: CombatStatType) -> int:
        if item == CombatStatType.ATK:
            return self._base_atk
        elif item == CombatStatType.RANGE:
            return self._base_attack_range
        elif item == CombatStatType.COST_PER_TURN:
            # on_start_round()가 매 라운드 이 값으로 회복하므로, 부활 보너스는
            # 하한이 바뀌면 다음 라운드부터 반영된다.
            extra = (
                1 if self.effective_revival_count >= REVIVAL_COUNT_FOR_EXTRA_COST else 0
            )
            return self._max_cost + extra
        elif item == CombatStatType.MAX_HP:
            return self._max_hp
        else:
            raise ValueError(f"Unknown CombatStatType: {item}")

    def refresh_base(
        self,
        attack: int,
        max_hp: int,
        attack_range: int,
        magic_resistance: MagicResistanceType,
        is_magic_attacker: bool,
        max_cost: int,
        revival_count: int,
    ) -> None:
        """시트에서 다시 읽은 기본 스탯으로 바꾼다(admin `[스테이터스 갱신]` 전용).

        필드 효과·부적이 얹은 증감과 부활 하한, 이번 라운드의 남은 코스트는
        그대로 둔다 — 그것들은 시트가 아니라 전장이 들고 있는 상태라, 지우면
        걸려 있는 효과가 걷히지 않은 채 수치만 사라진다. 턴당 코스트 변경은
        다음 라운드 시작부터 반영된다. 현재 체력은 호출측이 정한다."""
        self._base_atk = attack
        self._max_hp = max_hp
        self._base_attack_range = attack_range
        self._m_res = magic_resistance
        self._is_magic_attacker = is_magic_attacker
        self._max_cost = max_cost
        self._revival_count = revival_count

    def add_stat_offset(self, stat_type: CombatStatType, delta: int) -> None:
        """스탯 증감을 얹는다. 같은 스탯에 여러 필드 효과가 걸리면 합산된다.

        결과가 음수가 되지 않도록 __getitem__에서 자르지는 않는다 — 자르면
        remove_stat_offset()이 원래 값으로 되돌리지 못한다. 음수가 곤란한
        지점(사거리 등)은 읽는 쪽이 판단한다.
        """
        self._stat_offsets[stat_type] = self._stat_offsets.get(stat_type, 0) + delta

    def remove_stat_offset(self, stat_type: CombatStatType, delta: int) -> None:
        """add_stat_offset()으로 얹은 증감을 정확히 같은 양만큼 되돌린다."""
        self.add_stat_offset(stat_type, -delta)

    @property
    def extra_stack_bonus(self) -> int:
        """적층형 버프/디버프를 부여할 때 더 쌓는 스택 수."""
        return sum(value for _, value in self._extra_stack_bonuses)

    @property
    def non_stacker_damage_bonus(self) -> int:
        """적층형을 쓰지 않는 캐릭터의 주는 대미지 증가(%)."""
        return sum(value for _, value in self._non_stacker_damage_bonuses)

    def non_stacker_damage_bonuses_by_source(self) -> dict[str, int]:
        """주는 대미지 증가(%)를 출처별로 합친 것. 계산식에 출처마다 한 항씩
        보여 주기 위해 쓴다."""
        by_source: dict[str, int] = {}
        for source, value in self._non_stacker_damage_bonuses:
            by_source[source] = by_source.get(source, 0) + value
        return by_source

    def set_extra_stack_bonus(
        self, value: int, *, revert: bool, source: str = ""
    ) -> None:
        if revert:
            self._extra_stack_bonuses.remove((source, value))
        else:
            self._extra_stack_bonuses.append((source, value))

    def set_non_stacker_damage_bonus(
        self, value: int, *, revert: bool, source: str = ""
    ) -> None:
        if revert:
            self._non_stacker_damage_bonuses.remove((source, value))
        else:
            self._non_stacker_damage_bonuses.append((source, value))

    @property
    def curr_hp(self):
        return self._curr_hp

    @curr_hp.setter
    def curr_hp(self, new_hp: int):
        self._curr_hp = new_hp

    def refill_cost_for_round(self) -> None:
        self._round_max_cost = self[CombatStatType.COST_PER_TURN]
        self._curr_cost = self._round_max_cost

    @property
    def round_max_cost(self) -> int:
        """이번 라운드 시작 때 채운 코스트. 표시용 상한이다.

        턴당 코스트는 필드 효과처럼 라운드 도중에 걸리고 걷히는 효과로
        바뀔 수 있지만, 실제로 쓸 수 있는 코스트는 라운드 시작 때만 채워진다.
        살아 있는 값을 상한으로 보여주면 [5/4]처럼 남은 코스트와 어긋나
        보인다. 라운드 시작을 거치지 않은 경우(재기동 복원, 도중 참전)는
        현재 값을 쓴다."""
        if self._round_max_cost is None:
            return self[CombatStatType.COST_PER_TURN]
        return self._round_max_cost

    @property
    def remaining_cost(self):
        return self._curr_cost

    @remaining_cost.setter
    def remaining_cost(self, new_cost: int):
        self._curr_cost = new_cost

    @property
    def m_res(self) -> FloatValueModifier:
        # 고정 대미지(FIXED)에는 적용되지 않는다 — "N만큼 고정 대미지"라고 적은
        # 스킬이 대상의 저항에 따라 다른 값을 내면 시트에 적은 수치와 실제가
        # 어긋나기 때문이다. 배율이 붙는 대미지에만 관여한다.
        # value는 퍼센트 포인트 단위다(15 → ±15%).
        if self._m_res == MagicResistanceType.WEAK:
            return FloatValueModifier(source_name="마법 저항", value=15)
        elif self._m_res == MagicResistanceType.NORMAL:
            return FloatValueModifier(source_name="마법 저항", value=0)
        elif self._m_res == MagicResistanceType.STRONG:
            return FloatValueModifier(source_name="마법 저항", value=-15)
        else:
            raise ValueError(f"Unknown MagicResistanceType: {self._m_res}")

    @property
    def magic_resistance_type(self) -> MagicResistanceType:
        return self._m_res

    @property
    def is_magic_attacker(self) -> bool:
        return self._is_magic_attacker

    @property
    def revival_count(self) -> int:
        """부활 횟수 ("캐릭터" 시트에서 GM이 직접 관리하는 값).

        이동 코스트 증가와 키워드 보정 사용 자격은 하한과 무관하게 이 값을
        본다 — 하한은 받는 대미지와 턴당 코스트에만 관여한다."""
        return self._revival_count

    @property
    def effective_revival_count(self) -> int:
        """하한을 반영한 부활 횟수. 받는 대미지와 턴당 코스트가 이 값을 쓴다."""
        return max(
            self._revival_count, *(floor for _, floor in self._revival_count_floors), 0
        )

    def _revival_count_source(self) -> str:
        """받는 대미지 계산식에 표시할 부활 페널티의 출처. 하한이 실제 부활
        횟수보다 커서 수치를 정하고 있으면 그 하한을 얹은 효과의 이름이다."""
        top = max(self._revival_count_floors, key=lambda item: item[1], default=None)
        if top is None or top[1] <= self._revival_count or not top[0]:
            return "부활"
        return top[0]

    def add_revival_count_floor(self, floor: int, source: str = "") -> None:
        self._revival_count_floors.append((source, floor))

    def remove_revival_count_floor(self, floor: int, source: str = "") -> None:
        """add_revival_count_floor()로 얹은 하한 하나를 되돌린다."""
        self._revival_count_floors.remove((source, floor))

    @property
    def passives_suppressed(self) -> bool:
        """패시브 스킬이 무효화된 상태인지(SkillEffectSuppressPassives)."""
        return self._passive_suppressions > 0

    def add_passive_suppression(self) -> None:
        self._passive_suppressions += 1

    def remove_passive_suppression(self) -> None:
        """add_passive_suppression()으로 얹은 무효화 하나를 되돌린다."""
        self._passive_suppressions = max(0, self._passive_suppressions - 1)

    @property
    def revival_penalty(self) -> Optional[FloatValueModifier]:
        """부활 횟수만큼 받는 대미지가 늘어나는 상시 페널티. 부활한 적이 없으면
        None을 반환한다.

        버프가 아니라 캐릭터에 상시로 붙는 게임 메커니즘이므로 FIXED 대미지에도
        적용된다(수치를 고정으로 적은 스킬에 대상의 저항을 얹지 않으려고
        FIXED에서 빠지는 m_res와는 다르다). value는 퍼센트 포인트 단위다
        (1회 → +10%).
        """
        revival_count = self.effective_revival_count
        if revival_count <= 0:
            return None
        return FloatValueModifier(
            source_name=self._revival_count_source(),
            value=revival_count * game_config().revival_received_damage_percent,
            applies_to_fixed=True,
        )
