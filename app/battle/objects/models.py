import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

from utils.dice import DiceRollResult, nd6

from battle.objects.define import (
    BattlefieldColumnIndex,
    CombatStatType,
    FactionType,
    ValueSourceType,
)

if TYPE_CHECKING:
    from battle.core.command_calculator import CommandPartCalculator


@dataclass(frozen=True)
class CharacterId:
    name: str

    def __str__(self):
        return self.name

    def __hash__(self):
        return hash(self.name)


@dataclass(frozen=True)
class BuffUid:
    given_by: CharacterId
    applied_to: CharacterId
    buff_name: str

    def __hash__(self):
        return hash((self.given_by, self.applied_to, self.buff_name))


@dataclass(frozen=True)
class ValueModifierBase:
    source_name: str
    # True면 FIXED 값에도 적용된다 — 부활 페널티·희생 방어 경감처럼 버프가
    # 아닌 게임 메커니즘용이고, 버프 유래 modifier는 기본값 False를 그대로
    # 쓴다. 마법 저항은 게임 메커니즘이지만 여기 들지 않는다(CombatStats.m_res
    # 참고).
    # kw_only는 서브클래스가 추가하는 필수 필드 value가 기본값 있는 필드
    # 뒤에 오게 되는 dataclass 순서 제약을 피하기 위함이다.
    applies_to_fixed: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class IntValueModifier(ValueModifierBase):
    value: int


@dataclass(frozen=True)
class FloatValueModifier(ValueModifierBase):
    value: float
    # "× (a × b)"처럼 배율을 분해해 보여주고 싶을 때만 채우는 (라벨, 퍼센트)
    # 쌍. value가 이미 곱셈 결과라 계산에는 영향이 없고 표시만 바뀐다.
    display_factors: Optional[tuple[tuple[str, float], ...]] = None


@dataclass(frozen=True)
class BaseValueIndicator:
    value_source: ValueSourceType
    value: Optional[int | DiceRollResult] = None
    coefficient: Optional[FloatValueModifier] = None
    # CONSUMED_BUFF_STACK/REFERENCED_BUFF_STACK 전용. 계산식에서 수치를
    # "{값}[{buff_id}]"로 라벨링해 어느 버프에서 왔는지 보여주는 데 쓴다.
    consumed_buff_id: Optional[str] = None
    # True면 FIXED 값과 똑같이 주는/받는 대미지 버프의 영향을 받지 않는다
    # (부활 페널티처럼 applies_to_fixed=True인 게임 메커니즘은 그대로
    # 적용된다). value_source를 FIXED로 바꾸는 것과 다른 점은 스킬 계수가
    # 살아 있다는 것 — "런타임에 정해지는 수치 × 계수"를 고정 대미지로
    # 내야 할 때 쓴다(예: 소모한 스택 수 × 스택당 고정 대미지).
    ignores_value_modifiers: bool = False
    # JOINT_ATK_ROLL_SUM 전용. 시전자 외에 굴림을 보태는 짝. 전개 시점에
    # 합동 스킬이 채운다.
    joint_partner_ids: tuple[CharacterId, ...] = ()

    @property
    def takes_keyword_roll_bonus(self) -> bool:
        """키워드 보정의 굴림 보정(+N)을 받는 값인지.

        굴림 보정은 계수를 곱하기 전에 더해지므로, 스택 수·위치처럼 큰 계수를
        곱하는 "개수"에 더하면 그 계수만큼 불어난다(스택 × 500%면 +50).
        체력이나 앞서 준 대미지에 비례하는 값에는 더할 의미가 없다.
        """
        return self.value_source in (
            ValueSourceType.STAT_ATK_ROLL,
            ValueSourceType.STAT_ATK,
            ValueSourceType.FIXED,
        )

    def get_value(
        self,
        user_id: CharacterId,
        target_id: CharacterId,
        calculator: Optional["CommandPartCalculator"],
        effect_seq_number: int,
    ) -> int | DiceRollResult:
        # 굴림 값을 미리 고정해 둔 경우(분담 대미지 등)는 그대로 반환한다.
        # value_source를 FIXED로 바꿔 캐싱하면 base_coefficient가 적용되지
        # 않으므로, 원래 value_source를 유지한 채 value만 채워 둔다.
        if self.value is not None:
            return self.value

        # calculator가 None인 경우는 AdminCommand 한정. AdminCommand는 고정 대미지만 사용한다.
        assert calculator is not None

        if self.value_source == ValueSourceType.STAT_ATK_ROLL:
            result = nd6(
                calculator.context.milestone_n,
                [
                    *calculator.buffed_stats_by_character[user_id][CombatStatType.ATK],
                    *calculator.scoped_atk_bonuses.get((user_id, target_id), []),
                ],
                always_max=user_id in calculator.max_roll_characters
                or (user_id, target_id) in calculator.max_roll_pairs,
            )
            return result

        elif self.value_source == ValueSourceType.JOINT_ATK_ROLL_SUM:
            result = nd6(
                calculator.context.milestone_n,
                calculator.buffed_stats_by_character[user_id][CombatStatType.ATK],
            )
            # 짝의 공격력은 하나로 묶어 이름을 붙여야 계산식에서 누구 몫인지
            # 보인다. 공격력 버프는 행동하는 시전자에게만 얹히므로 짝 몫에는
            # 기본 공격력과 필드 효과·부적의 증감까지만 들어간다.
            for partner_id in self.joint_partner_ids:
                partner_roll = nd6(calculator.context.milestone_n, [])
                result.bonus_list.append(
                    IntValueModifier(
                        partner_id.name,
                        calculator.buffed_stats_by_character[partner_id].total(
                            CombatStatType.ATK
                        ),
                    )
                )
                result.rolls.extend(partner_roll.rolls)
            return result

        elif self.value_source == ValueSourceType.STAT_ATK:
            return calculator.buffed_stats_by_character[user_id].total(
                CombatStatType.ATK
            ) + sum(
                bonus.value
                for bonus in calculator.scoped_atk_bonuses.get((user_id, target_id), [])
            )
        elif self.value_source == ValueSourceType.STAT_RANGE:
            return calculator.context.characters[user_id].status[CombatStatType.RANGE]
        elif self.value_source == ValueSourceType.STAT_MAX_HP:
            return calculator.context.characters[user_id].status[CombatStatType.MAX_HP]
        elif self.value_source == ValueSourceType.STAT_COST_PER_TURN:
            return calculator.context.characters[user_id].status[
                CombatStatType.COST_PER_TURN
            ]
        elif self.value_source == ValueSourceType.SELF_CURR_HP:
            return calculator.context.characters[user_id].status.curr_hp
        elif self.value_source == ValueSourceType.SELF_CURR_POSITION:
            return calculator.context.find_character_position(user_id).value
        elif self.value_source == ValueSourceType.TARGET_CURR_HP:
            return calculator.context.characters[target_id].status.curr_hp
        elif self.value_source == ValueSourceType.TARGET_MAX_HP:
            return calculator.context.characters[target_id].status[
                CombatStatType.MAX_HP
            ]
        elif self.value_source == ValueSourceType.TARGET_CURR_POSITION:
            return calculator.context.find_character_position(target_id).value

        elif self.value_source == ValueSourceType.GIVEN_DAMAGE:
            # 현재 effect까지의 합산. 계수는 계산식에 드러나도록 여기서
            # 곱하지 않고 base_coefficient에 맡긴다.
            return sum(
                data.result_value
                for effect in calculator.data_by_effect[: effect_seq_number + 1]
                for data in effect.damage_data_list
                if data.result_value is not None
            )

        elif self.value_source == ValueSourceType.GIVEN_HEAL:
            # GIVEN_DAMAGE와 동일한 방식.
            return sum(
                data.result_value
                for effect in calculator.data_by_effect[: effect_seq_number + 1]
                for data in effect.heal_data_list
                if data.result_value is not None
            )

        elif self.value_source == ValueSourceType.CONSUMED_BUFF_STACK:
            # GIVEN_DAMAGE와 동일한 방식.
            return sum(
                data.result_value
                for effect in calculator.data_by_effect[: effect_seq_number + 1]
                for data in effect.buff_remove_data_list
                if data.result_value is not None
            )

        elif self.value_source == ValueSourceType.REFERENCED_BUFF_STACK:
            assert self.consumed_buff_id is not None
            return calculator.context.get_buff_stack(target_id, self.consumed_buff_id)

        else:
            raise ValueError(self.value_source)


def _bucket_modifiers(
    modifiers: list[ValueModifierBase], ignores_modifiers: bool
) -> tuple[list[IntValueModifier], list[FloatValueModifier]]:
    """0이 아닌 modifier를 int/float로 나눈다. ignores_modifiers면
    applies_to_fixed=False인 (버프 유래) modifier는 걸러낸다."""
    int_modifiers: list[IntValueModifier] = []
    float_modifiers: list[FloatValueModifier] = []
    for modifier in modifiers:
        if ignores_modifiers and not modifier.applies_to_fixed:
            continue
        if isinstance(modifier, IntValueModifier):
            if modifier.value != 0:
                int_modifiers.append(modifier)
        elif isinstance(modifier, FloatValueModifier):
            if modifier.value != 0:
                float_modifiers.append(modifier)
    return int_modifiers, float_modifiers


@dataclass
class ValueWithModifiers:
    # int는 실제 파이프라인에서는 쓰이지 않고, calculator 없이 계산만
    # 검증하는 테스트가 raw 값을 바로 넘기는 용도다.
    base_value: int | BaseValueIndicator
    given_int_modifiers: list[IntValueModifier]
    given_float_modifiers: list[FloatValueModifier]
    received_int_modifiers: list[IntValueModifier]
    received_float_modifiers: list[FloatValueModifier]
    roll_result: Optional[DiceRollResult] = None
    base_display_value: Optional[int] = None

    base_coefficient: Optional[FloatValueModifier] = None

    def __init__(
        self,
        base_value: int | BaseValueIndicator,
        given_modifiers: list[ValueModifierBase],
        received_modifiers: list[ValueModifierBase],
    ):
        self.base_value = base_value
        self.roll_result = None
        self.base_display_value = None

        is_fixed_source = (
            isinstance(self.base_value, BaseValueIndicator)
            and self.base_value.value_source == ValueSourceType.FIXED
        )
        # 계수는 살리되 버프 배율만 떼는 경우(ignores_value_modifiers)가 있어
        # "계수를 적용할지"와 "버프 배율을 받을지"를 따로 판단한다.
        ignores_modifiers = is_fixed_source or (
            isinstance(self.base_value, BaseValueIndicator)
            and self.base_value.ignores_value_modifiers
        )

        # 스킬 자체의 계수(백분율, 230 → ×2.3). 버프성 배율과 동일 취급이라
        # FIXED 값에는 적용하지 않는다. 모든 값 소스의 계수를 여기 한곳에서
        # 적용해야 계산식에 드러난다.
        self.base_coefficient = None
        if (
            not is_fixed_source
            and isinstance(self.base_value, BaseValueIndicator)
            and self.base_value.coefficient is not None
        ):
            self.base_coefficient = self.base_value.coefficient

        self.given_int_modifiers, self.given_float_modifiers = _bucket_modifiers(
            given_modifiers, ignores_modifiers
        )
        self.received_int_modifiers, self.received_float_modifiers = _bucket_modifiers(
            received_modifiers, ignores_modifiers
        )

    def get_value(
        self,
        calculator: Optional["CommandPartCalculator"],
        user: CharacterId,
        target: CharacterId,
        effect_seq_number: int,
    ) -> int:
        base_value: int | DiceRollResult
        if isinstance(self.base_value, int):
            base_value = self.base_value
        elif isinstance(self.base_value, BaseValueIndicator):
            base_value = self.base_value.get_value(
                user, target, calculator, effect_seq_number
            )
        else:
            raise TypeError(type(self.base_value))

        if isinstance(base_value, int):
            value = base_value
            self.base_display_value = base_value
        elif isinstance(base_value, DiceRollResult):
            self.roll_result = base_value
            value = base_value.result
        else:
            raise TypeError(type(base_value))

        total_int_modifier_value = sum(
            modifier.value
            for modifier in (*self.given_int_modifiers, *self.received_int_modifiers)
        )
        value += total_int_modifier_value

        if self.base_coefficient is not None:
            value = math.floor(value * self.base_coefficient.value / 100)

        # 그룹 내부는 합연산, 그룹끼리는 곱연산.
        given_factor = max(
            0.0, 1 + sum(m.value for m in self.given_float_modifiers) / 100
        )
        received_factor = max(
            0.0, 1 + sum(m.value for m in self.received_float_modifiers) / 100
        )
        value = math.floor(value * given_factor * received_factor)

        return value

    def format_calculation(self) -> Optional[str]:
        """계산식 표시 문자열. 다이스도 안 굴리고 modifier/계수도 전혀 없으면
        (전형적으로 modifier가 없는 FIXED 값) 보여줄 게 없다는 뜻으로 None을
        반환한다."""
        has_content = (
            self.roll_result is not None
            or self.base_coefficient is not None
            or self.given_int_modifiers
            or self.given_float_modifiers
            or self.received_int_modifiers
            or self.received_float_modifiers
        )
        if not has_content:
            return None

        # CONSUMED_BUFF_STACK은 숫자에 이미 버프 이름을 라벨링하므로("5[잔여 대가]"),
        # 배율에 다시 "[계수]"를 붙이면 중복이라 생략한다.
        consumed_buff_id = (
            self.base_value.consumed_buff_id
            if isinstance(self.base_value, BaseValueIndicator)
            else None
        )

        if self.roll_result is not None:
            result_str = str(self.roll_result)
        elif self.base_display_value is not None:
            if consumed_buff_id is not None:
                result_str = f"{self.base_display_value}[{consumed_buff_id}]"
            else:
                result_str = str(self.base_display_value)
        else:
            result_str = str(self.base_value)

        int_modifiers = [*self.given_int_modifiers, *self.received_int_modifiers]
        if int_modifiers:
            result_str += " + ("
            for modifier in int_modifiers:
                result_str += f"{'' if modifier.value < 0 else '+'}{modifier.value}[{modifier.source_name}]"
            result_str += ")"
            # get_value()는 정수 보정을 더한 뒤에 계수와 배율을 곱한다. 뒤에
            # 곱셈이 붙는데 합을 묶지 않으면 "A + B × C"로 읽혀 표시된 식이
            # 실제 값보다 작게 계산된다(키워드 보정 + 계수 스킬이 대표적).
            if (
                self.base_coefficient is not None
                or self.given_float_modifiers
                or self.received_float_modifiers
            ):
                result_str = f"({result_str})"

        if self.base_coefficient is not None:
            if self.base_coefficient.display_factors is not None:
                factors_str = " × ".join(
                    f"{factor_value / 100:g}[{factor_label}]"
                    for factor_label, factor_value in self.base_coefficient.display_factors
                )
                result_str += f" × ({factors_str})"
            elif consumed_buff_id is not None:
                result_str += f" × {self.base_coefficient.value / 100:g}"
            else:
                result_str += (
                    f" × {self.base_coefficient.value / 100:g}"
                    f"[{self.base_coefficient.source_name}]"
                )

        for float_modifiers in (
            self.given_float_modifiers,
            self.received_float_modifiers,
        ):
            if not float_modifiers:
                continue
            group_str = "1"
            for float_modifier in float_modifiers:
                sign = "-" if float_modifier.value < 0 else "+"
                group_str += (
                    f" {sign} {abs(float_modifier.value) / 100:g}"
                    f"[{float_modifier.source_name}]"
                )
            result_str += f" × ({group_str})"

        return result_str


@dataclass(frozen=True)
class MoveData:
    character_id: CharacterId
    to_position: BattlefieldColumnIndex
    # 남이 옮긴 이동(밀어내기·끌어오기·admin 강제 이동)이면 True. 자기 이동
    # 커맨드나 자기 자신을 옮기는 스킬(돌진 등)은 False로, "이동을 선언한"
    # 캐릭터 판정(`move_declared_this_round`)이 이 값을 본다.
    is_forced: bool = False
    # 이동하면서 시전자가 치르는 체력. 대미지 파이프라인을 타지 않고 이동을
    # 처리하는 자리에서 바로 깎는다 — 같은 파트의 대미지보다 먼저여야 잃은
    # 체력을 읽는 효과가 그 일격에 반영된다.
    hp_cost: int = 0


@dataclass(frozen=True)
class SummonData:
    """전장에 없는 캐릭터를 `column`에 새로 배치하라는 요청.

    `character_id`는 "에너미" 시트의 이름으로 이미 맞춰 둔 값이다. 찾지 못했으면
    입력 그대로 남아, 사전 검증이 "찾을 수 없음"으로 돌려준다.
    """

    character_id: CharacterId
    column: BattlefieldColumnIndex
    faction: FactionType


@dataclass(frozen=True)
class DamageData:
    attacker_id: CharacterId
    target_id: CharacterId
    value: BaseValueIndicator
    is_magic_attack: Optional[bool] = None
    # False면 "대미지를 줄 때" 트리거되는 패시브를 발동시키지 않는다 —
    # 파생 대미지가 원래 패시브를 재귀적으로 유발하지 않게 하는 용도.
    triggers_given_damage_passives: bool = True
    # False면 ALLY_DAMAGED 계열 반응형 버프를 발동시키지 않는다. DoT나
    # 반격/반사가 만든 파생 대미지에 쓴다 — 그러지 않으면 반응이 반응을
    # 낳는 연쇄가 생긴다.
    triggers_received_damage_passives: bool = True
    # True면 도발 리다이렉트를 적용하지 않는다. 열 광역기는 "열을 벗어날지
    # 맞고 버틸지"가 대상별 판단이어야 하는데, 도발을 적용하면 열 전체
    # 대미지가 도발자 하나에게 몰려 그 설계가 무너진다.
    ignores_taunt: bool = False
    # False면 대상 본인의 ON_ACTION 버프(방어/반격/반사류)를 이 대미지에
    # 한해 발동시키지 않는다. 자멸형 자기 대미지가 시전자 본인의 방어
    # 패시브에 막히는 것을 막는 용도. 같은 대상을 향한 다른 대미지 중
    # 하나라도 True면 정상 발동한다(OR로 합쳐짐).
    triggers_holder_action_buffs: bool = True
    # True면 적용 시점의 대상 남은 체력 비율(현재/최대)을 계수에 곱한다.
    # 전개가 아니라 적용 시점에 보는 이유는, 같은 커맨드의 앞선 타격으로 줄어든
    # 체력이 다음 타격에 반영돼야 하기 때문이다.
    scales_with_target_hp_ratio: bool = False
    # 반격/반사류처럼 실제로 대미지를 가한 쪽이 제3자(버프 보유자)일 때
    # 답글에 "[라벨]"로 밝히기 위한 문자열. None이면 본인의 직접 행동이다.
    source_label: Optional[str] = None


@dataclass(frozen=True)
class HealData:
    healer_id: CharacterId
    target_id: CharacterId
    value: BaseValueIndicator
