import abc
import importlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal, Optional, Type, cast

from battle.core.commands.define import RoundPhaseType
from battle.objects.buff.buff_base import BuffAddData, BuffRemoveData
from battle.objects.define import (
    MAX_EFFECT_COUNT,
    MAX_JOINT_MEMBER_COUNT,
    BattlefieldColumnIndex,
    KeywordBoostMode,
    SkillTargetOverrideType,
    ValueSourceType,
)
from battle.objects.models import CharacterId, DamageData, HealData, MoveData
from battle.objects.skill.define import SkillValueType
from battle.objects.skill.target_functions import SkillTargetRule
from utils.game_config import current as game_config
from utils.spreadsheet_bool import parse_spreadsheet_bool
from utils.spreadsheet_row import SpreadsheetRow

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.objects.buff.conditions import Condition
    from battle.objects.character.combat_stats import CombatStats
    from battle.objects.field_effect.models import FieldEffectOp
    from battle.objects.models import SummonData


def landing_column(
    context: "BattlefieldContext",
    target: CharacterId,
    raw_targets: "tuple[CharacterId | BattlefieldColumnIndex, ...]",
) -> BattlefieldColumnIndex:
    """lands_on_target_column 효과가 착지할 열. 커맨드에 열을 덧붙였으면 그
    열이고, 없으면 대상의 기준 위치(가장 왼쪽 열)다. 열이 대상의 점유 열인지는
    사전 검증이 본다 — POST 재전개는 그 사이 대상이 움직였어도 선언한 열을
    그대로 쓴다. 같은 커맨드의 앞 파트가 대상을 옮겼다면 그 목적지가 기준
    위치다(projected_position())."""
    for raw_target in raw_targets:
        if isinstance(raw_target, BattlefieldColumnIndex):
            return raw_target
    return context.projected_position(target)


def departure_column(
    context: "BattlefieldContext", holder: CharacterId
) -> BattlefieldColumnIndex:
    """경로 광역 효과가 출발 열로 볼 시전자의 위치. 커맨드 전개 중이면 그
    커맨드의 앞 파트 이동까지 반영한 위치(expansion_departures)이고, 아니면
    현재 위치다. 전개 시점엔 이번 파트의 이동이 아직 적용되지 않았다."""
    departure = context.expansion_departures.get(holder)
    if departure is not None:
        return departure
    return context.find_character_position(holder)


@dataclass(frozen=True)
class SkillEffectBase(abc.ABC):
    value_source: Optional[ValueSourceType]
    value: Optional[int]
    value_type: Optional[SkillValueType]
    buff_id: Optional[str]
    buff_add_timing: Optional[
        Literal[RoundPhaseType.ENEMY_PRE_ACTION, RoundPhaseType.ENEMY_POST_ACTION]
    ]
    target_override: Optional[SkillTargetOverrideType] = None
    # 에너미 스킬 전용. None이면 페이즈별 기본값을 쓰는 아군 스킬 동작.
    apply_timing: Optional[
        Literal[RoundPhaseType.ENEMY_PRE_ACTION, RoundPhaseType.ENEMY_POST_ACTION]
    ] = None
    # 적층형 버프 부여/제거 시 한 번에 적용할 스택 상한
    buff_stack_cap: Optional[int] = None
    # 즉시 평가 가능한 Condition만 여기 남는다 — ConsumedBuffStackCountCondition은
    # 파싱 시점에 아래 gate_value_source/gate_value로 변환된다.
    condition_class_name: Optional[str] = None
    condition_value: Optional[int] = None
    # 커맨드 처리 중간값(지금까지 소모된 스택 합 등)에 의존해 expand() 시점엔
    # 평가할 수 없는 조건을 위한 지연 게이트.
    gate_value_source: Optional[ValueSourceType] = None
    gate_value: Optional[int] = None
    # 다른 버프의 스택 수를 새 버프의 수치로 스냅샷하는 등, 다른 버프 id를
    # 참조하는 효과 전용.
    reference_buff_id: Optional[str] = None
    # 대상이 이미 보유하고 있어야 하는 버프 id(선행 디버프 존재를 요구하는
    # 콤보용 게이트). buff_id(이 효과가 부여/조회하는 버프)와는 별개다.
    required_target_buff_id: Optional[str] = None
    # 이 효과가 전장에 올리거나 걷는 필드 효과의 id("스킬_패시브" 시트).
    field_effect_id: Optional[str] = None
    # 열 광역 target_rule은 command_expanders.py가 따로 True를 강제하므로,
    # 이 필드는 개체 지정 효과에서 도발을 무시해야 할 때만 켠다(둘은 OR).
    ignores_taunt: bool = False
    # 자멸형 자기 대미지가 시전자 본인의 방어 패시브에 막히지 않게 하는 용도.
    # DamageData.triggers_holder_action_buffs로 전달된다.
    ignores_defensive_buffs: bool = False

    # 대상마다 따로 평가하는 조건. `condition`이 효과 전체를 켜고 끄는 것과
    # 달리, 이쪽은 이미 정해진 대상 목록에서 조건을 만족하지 않는 대상을
    # 걸러낸다("체력 50% 이하인 아군에게만" 등). 조건 클래스는 그대로
    # 재사용하며, holder 자리에 각 대상을 넣어 평가한다.
    target_condition_class_name: Optional[str] = None
    target_condition_value: Optional[int] = None

    # 조건이 아니라 효과 본체가 damaged_this_round 같은 데이터를 직접 읽을 때
    # 켠다 — PassiveSkillWrapperBuff가 평가 시점을 고르는 데 쓴다.
    requires_round_resolved: ClassVar[bool] = False

    # False면 시전자가 전장에 없어도 동작한다 — 필드 효과에 쓸 수 있다는 뜻이다.
    # 기본값 True는 안전한 쪽이다: 시전자의 스탯·위치·진영을 읽는 효과를 필드
    # 효과에 걸면 KeyError가 나거나(대미지 계열) 항목이 조용히 버려진다(회복
    # 계열 — 처리부가 시전자가 전장에 있는지로 유효성을 가린다).
    requires_holder_character: ClassVar[bool] = True

    # True면 expand()가 target_condition으로 대상을 거르지 않고 전체 목록을
    # 그대로 넘긴다. 조건을 만족하지 못한 대상에게도 할 일이 있는 효과
    # (조건에서 벗어나면 버프를 회수하는 등) 전용이다.
    applies_target_condition_itself: ClassVar[bool] = False

    # True면 트리거에 반응해 전개되는 효과가 아니라, 걸려 있는 동안 대상의
    # CombatStats에 유지되는 상태다(apply_standing_state()). 필드 효과와
    # 부적이 대상에 들고 날 때 직접 얹고 걷는다.
    is_standing_state: ClassVar[bool] = False

    # True면 expand()가 value로 수치를 미리 계산해 FIXED로 내보낸다. 계산
    # 단계에서는 계수가 남아 있지 않으므로, 키워드 보정의 '수치 강화'는 계산
    # 단계가 아니라 value를 올린 사본으로 전개해 반영한다.
    precomputes_value: ClassVar[bool] = False

    @property
    def lands_on_target_column(self) -> bool:
        """시전자가 주대상의 열로 들어가는 효과인지(돌진, 경로 광역).

        이런 효과가 하나라도 있는 스킬은 주대상 뒤에 그 대상이 차지한 열 하나를
        덧붙일 수 있고, 사거리는 주대상 대신 그 착지 열로 본다
        (command_processors._validate_landing_column()). 다열 에너미의 기준
        위치(가장 왼쪽 열)로만 들어가면 사거리 안의 다른 점유 열을 두고도
        먼 쪽으로 뛰게 되기 때문이다."""
        return False

    def dash_destination(
        self, raw_targets: "tuple[CharacterId | BattlefieldColumnIndex, ...]"
    ) -> Optional[BattlefieldColumnIndex]:
        """시전자가 입력한 열로 돌진하는 효과만 오버라이드한다. 사전 검증이
        출발 위치에서 이 열까지를 사거리로 본다
        (command_processors.try_expansion_if_valid())."""
        return None

    def preview_moves(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: "tuple[CharacterId | BattlefieldColumnIndex, ...]" = (),
    ) -> list[MoveData]:
        """이 효과가 일으킬 이동(시전자·다른 캐릭터 모두). 기본은 이동 없음.

        코스트는 전개 전에 계산해야 하므로(expand()가 디버프 제거 같은
        부수효과를 즉시 일으킨다) 이동만 부수효과 없이 미리 읽는 경로다
        (command_expanders.project_holder_positions()). 캐릭터를 옮기는
        효과는 반드시 오버라이드한다 — 빠뜨리면 그 스킬 뒤에 붙은 이동의
        코스트가 이동 전 위치에서 계산된다."""
        return []

    @property
    def condition(self) -> Optional["Condition"]:
        if not self.condition_class_name:
            return None
        condition_module = importlib.import_module("battle.objects.buff.conditions")
        condition_class: Type["Condition"] = getattr(
            condition_module, self.condition_class_name
        )
        return condition_class(value=self.condition_value)

    @property
    def target_condition(self) -> Optional["Condition"]:
        if not self.target_condition_class_name:
            return None
        condition_module = importlib.import_module("battle.objects.buff.conditions")
        condition_class: Type["Condition"] = getattr(
            condition_module, self.target_condition_class_name
        )
        return condition_class(value=self.target_condition_value)

    def passes_target_condition(
        self, context: "BattlefieldContext", target: CharacterId
    ) -> bool:
        """대상별 조건을 그 대상 기준으로 평가한다. 조건이 없으면 항상 True."""
        condition = self.target_condition
        if condition is None:
            return True
        return condition.is_applied(context, target, None)

    @abc.abstractmethod
    def _expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: "tuple[CharacterId | BattlefieldColumnIndex, ...]" = (),
    ) -> tuple[
        list[MoveData],
        list[DamageData],
        list[HealData],
        list[BuffAddData],
        list[BuffRemoveData],
    ]:
        pass

    def expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: "tuple[CharacterId | BattlefieldColumnIndex, ...]" = (),
    ) -> tuple[
        list[MoveData],
        list[DamageData],
        list[HealData],
        list[BuffAddData],
        list[BuffRemoveData],
    ]:
        if self.target_override is None:
            effective_targets = list(targets)
        elif self.target_override == SkillTargetOverrideType.SELF:
            effective_targets = [holder]
        else:
            raise ValueError(self.target_override)

        if not self.applies_target_condition_itself:
            effective_targets = [
                target
                for target in effective_targets
                if self.passes_target_condition(context, target)
            ]

        return self._expand(context, holder, effective_targets, raw_targets)

    def apply_standing_state(
        self, stats: "CombatStats", *, revert: bool, source: str = ""
    ) -> None:
        """is_standing_state인 효과만 오버라이드한다. revert=True면 앞서 얹은
        것을 정확히 같은 양만큼 되돌린다. source는 이 상태를 건 필드 효과·부적의
        이름으로, 계산식에 출처를 보여 주는 효과가 쓴다(되돌릴 때도 같은 값)."""

    def get_field_effect_ops(
        self, context: "BattlefieldContext", holder: CharacterId
    ) -> list["FieldEffectOp"]:
        """필드 효과를 올리거나 걷는 효과만 오버라이드한다.

        expand()의 5-튜플에는 필드 효과가 들어갈 자리가 없어, 디버프 일괄
        제거(get_debuff_clear_targets)와 같이 expand() 옆에서 따로 불리는
        훅으로 둔다 — 튜플을 넓히면 기존 효과 구현체가 전부 바뀐다.
        """
        return []

    def get_summon_list(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        raw_targets: "tuple[CharacterId | BattlefieldColumnIndex, ...]",
    ) -> list["SummonData"]:
        """필드에 캐릭터를 새로 들이는 효과(SkillEffectSummon)만 오버라이드한다.
        get_field_effect_ops()와 같은 이유로 expand() 옆의 훅으로 둔다."""
        return []

    def get_debuff_clear_targets(
        self,
        context: "BattlefieldContext",
        targets: list[CharacterId],
    ) -> list[CharacterId]:
        """디버프를 일괄 제거하는 효과(SkillEffectRemoveDebuffs)만 오버라이드한다.

        expand() 호출 **전에** 불러야 한다 — expand()가 즉시 디버프를 지우므로,
        "무엇이 지워질지"는 지우기 전에 확정해야 답글에 정확히 표시할 수 있다.
        기본 구현은 대부분의 효과에 해당 사항이 없으므로 빈 리스트를 반환한다.
        """
        return []


_EnemyPhase = Literal[RoundPhaseType.ENEMY_PRE_ACTION, RoundPhaseType.ENEMY_POST_ACTION]


def parse_skill_effect(data: SpreadsheetRow, index: int) -> Optional[SkillEffectBase]:
    """스프레드시트 행에서 index번째 효과(effect_{index} 등)를 파싱한다.

    스킬(effect_0~2)과 아이템(effect_0) 양쪽에서 재사용된다.
    effect_{index} 컬럼이 비어 있으면 None을 반환한다.
    """
    effect_name = data.get(f"effect_{index}")
    if not effect_name:
        return None

    skill_effect_module = importlib.import_module("battle.objects.skill.effects")
    effect: Type[SkillEffectBase] = getattr(skill_effect_module, str(effect_name))

    value_source = (
        ValueSourceType(data[f"value_source_{index}"])
        if data.get(f"value_source_{index}")
        else None
    )
    value_raw = data.get(f"value_{index}") or None
    value = int(value_raw) if value_raw is not None else None
    value_type = (
        SkillValueType(data[f"value_type_{index}"])
        if data.get(f"value_type_{index}")
        else None
    )
    # 스킬_캐릭터/스킬_패시브는 buff_id_{index}, 스킬_에너미는 buff_name_{index}를 쓴다.
    buff_id_raw = data.get(f"buff_id_{index}") or data.get(f"buff_name_{index}") or None
    buff_id = str(buff_id_raw) if buff_id_raw is not None else None
    buff_add_timing = (
        cast(_EnemyPhase, RoundPhaseType(data[f"buff_add_timing_{index}"]))
        if data.get(f"buff_add_timing_{index}")
        else None
    )
    target_override = (
        SkillTargetOverrideType(data[f"target_override_{index}"])
        if data.get(f"target_override_{index}")
        else None
    )
    target_condition_raw = data.get(f"target_condition_{index}") or None
    target_condition_class_name = (
        str(target_condition_raw) if target_condition_raw is not None else None
    )
    field_effect_id_raw = data.get(f"field_effect_id_{index}") or None
    field_effect_id = (
        str(field_effect_id_raw) if field_effect_id_raw is not None else None
    )
    target_condition_value_raw = data.get(f"target_condition_value_{index}") or None
    target_condition_value = (
        int(target_condition_value_raw)
        if target_condition_value_raw is not None
        else None
    )
    apply_timing_raw = data.get(f"effect_apply_timing_{index}")
    apply_timing = (
        cast(_EnemyPhase, RoundPhaseType(apply_timing_raw))
        if apply_timing_raw
        else None
    )
    buff_stack_cap = (
        int(data[f"buff_stack_cap_{index}"])
        if data.get(f"buff_stack_cap_{index}")
        else None
    )

    condition_class_name_raw = data.get(f"condition_{index}") or None
    condition_class_name = (
        str(condition_class_name_raw) if condition_class_name_raw is not None else None
    )
    condition_value = (
        int(data[f"condition_value_{index}"])
        if data.get(f"condition_value_{index}")
        else None
    )
    gate_value_source: Optional[ValueSourceType] = None
    gate_value: Optional[int] = None
    if condition_class_name == "ConsumedBuffStackCountCondition":
        # 커맨드 처리 중간값에만 의존하므로 일반 Condition이 아니라
        # 게이트 파이프라인으로 넘긴다.
        gate_value_source = ValueSourceType.CONSUMED_BUFF_STACK
        gate_value = condition_value
        condition_class_name = None
        condition_value = None

    reference_buff_id_raw = data.get(f"reference_buff_id_{index}") or None
    reference_buff_id = (
        str(reference_buff_id_raw) if reference_buff_id_raw is not None else None
    )
    required_target_buff_id_raw = data.get(f"required_target_buff_id_{index}") or None
    required_target_buff_id = (
        str(required_target_buff_id_raw)
        if required_target_buff_id_raw is not None
        else None
    )
    ignores_taunt = parse_spreadsheet_bool(data.get(f"ignores_taunt_{index}", False))
    ignores_defensive_buffs = parse_spreadsheet_bool(
        data.get(f"ignores_defensive_buffs_{index}", False)
    )

    return effect(
        value_source=value_source,
        value=value,
        value_type=value_type,
        buff_id=buff_id,
        buff_add_timing=buff_add_timing,
        target_override=target_override,
        apply_timing=apply_timing,
        buff_stack_cap=buff_stack_cap,
        condition_class_name=condition_class_name,
        condition_value=condition_value,
        target_condition_class_name=target_condition_class_name,
        target_condition_value=target_condition_value,
        gate_value_source=gate_value_source,
        gate_value=gate_value,
        reference_buff_id=reference_buff_id,
        required_target_buff_id=required_target_buff_id,
        field_effect_id=field_effect_id,
        ignores_defensive_buffs=ignores_defensive_buffs,
        ignores_taunt=ignores_taunt,
    )


@dataclass(frozen=True)
class Skill:
    target_rule: SkillTargetRule
    data: "SkillData"


@dataclass(frozen=True)
class SkillData:
    id: str
    target_rule: str
    target_count: int
    cost: int
    effects: list[SkillEffectBase]
    description: str
    # False면 답글에서 설명을 블라인드 처리한다. 컬럼이 없는 시트
    # ("스킬_캐릭터" 등)는 항상 True(공개).
    revealed: bool = True
    # 예고 줄은 원래 에너미 전용이지만, True인 스킬은 아군이 선언해도 붙는다.
    reveal_effect: bool = False
    # True면 본문의 "▹ 대상 | 결과" 줄을 생략하고 헤더만 남긴다. 아군 전체를
    # 대상으로 하는 스킬처럼 줄 수가 불어나 본문이 통째로 잘려 나가는 경우에
    # 쓴다 — 수치는 계산식 쪽에 그대로 남는다.
    hide_result_lines: bool = False
    # 키워드 보정("+")이 이 스킬에 무엇을 더해주는지. None이면 대미지 스킬은
    # 굴림 보정, 비대미지 스킬은 거부라는 기본 동작을 쓴다.
    keyword_mode: Optional[KeywordBoostMode] = None
    # 모드별 보정치. 단위는 모드가 정한다 — VALUE_BOOST는 대상 효과의
    # value_type(퍼센트면 계수 %p), BUFF_*는 버프 수치/스택, EXTRA_TARGET은
    # 추가 대상 수. ROLL_BONUS에서만 생략 가능하다.
    keyword_value: Optional[int] = None
    # VALUE_BOOST/BUFF_* 모드가 어느 효과(effect_N)를 강화하는지. 비우면 0.
    keyword_effect_index: int = 0
    # 합동 스킬의 짝("캐릭터" 시트 이름). 비어 있으면 일반 스킬이다. 합동
    # 스킬은 캐릭터의 스킬 슬롯이 아니라 이 칸으로 사용 자격이 정해진다.
    paired_characters: tuple[str, ...] = ()
    # 합동 스킬은 조건부로 해금된다. GM이 해금하기 전에는 짝이 적혀 있어도
    # 쓸 수 없다.
    joint_unlocked: bool = False

    @property
    def lands_on_target_column(self) -> bool:
        """주대상의 열로 들어가는 효과가 있어 착지 열을 덧붙일 수 있는 스킬."""
        return any(effect.lands_on_target_column for effect in self.effects)

    @property
    def is_joint(self) -> bool:
        return bool(self.paired_characters)

    @classmethod
    def from_dict(cls, data: SpreadsheetRow) -> "SkillData":
        skill_effects: list[SkillEffectBase] = []

        for i in range(MAX_EFFECT_COUNT):
            if (effect := parse_skill_effect(data, i)) is not None:
                skill_effects.append(effect)

        return SkillData(
            id=str(data["id"]),
            target_rule=str(data["target_rule"]),
            target_count=int(data["target_count"]),
            cost=int(data["cost"]),
            effects=skill_effects,
            description=str(data["description"]),
            revealed=parse_spreadsheet_bool(data.get("is_revealed", True)),
            reveal_effect=parse_spreadsheet_bool(data.get("reveal_effect", False)),
            hide_result_lines=parse_spreadsheet_bool(
                data.get("hide_result_lines", False)
            ),
            # 컬럼이 없는 "스킬_에너미"는 기본값으로 남는다 — 에너미는
            # 부활 횟수가 0이라 애초에 키워드 보정을 쓸 수 없다.
            keyword_mode=(
                KeywordBoostMode(str(data["keyword_mode"]).strip())
                if str(data.get("keyword_mode", "") or "").strip()
                else None
            ),
            keyword_value=(
                int(data["keyword_value"])
                if str(data.get("keyword_value", "") or "").strip()
                else None
            ),
            keyword_effect_index=(
                int(data["keyword_effect_index"])
                if str(data.get("keyword_effect_index", "") or "").strip()
                else 0
            ),
            paired_characters=tuple(
                name
                for i in range(MAX_JOINT_MEMBER_COUNT)
                if (name := str(data.get(f"paired_character_{i}", "") or "").strip())
            ),
            joint_unlocked=parse_spreadsheet_bool(data.get("is_joint_unlocked", False)),
        )

    def to_skill_instance(
        self, context: "BattlefieldContext", holder: CharacterId
    ) -> Skill:
        target_rule_module = importlib.import_module(
            "battle.objects.skill.target_functions"
        )
        rule: Type[SkillTargetRule] = getattr(target_rule_module, self.target_rule)
        return Skill(
            target_rule=rule(context, holder, target_count=self.target_count),
            data=self,
        )

    @property
    def keyword_effect(self) -> Optional[SkillEffectBase]:
        """keyword_effect_index가 가리키는 효과. 범위를 벗어나면 None."""
        if 0 <= self.keyword_effect_index < len(self.effects):
            return self.effects[self.keyword_effect_index]
        return None

    @property
    def keyword_boost_value(self) -> int:
        """모드별 보정치. ROLL_BONUS에서만 생략을 허용하고 기본값으로 채운다."""
        if self.keyword_value is not None:
            return self.keyword_value
        return game_config().keyword_boost_skill_bonus


def keyword_config_error(data: SkillData) -> Optional[str]:
    """스킬의 키워드 보정 설정이 실제로 동작할 수 있는 조합인지 확인하고, 문제가
    있으면 사람이 읽을 설명을 반환한다(없으면 None).

    조용히 무시되는 시트 설정을 만들지 않기 위한 것으로, 전투 개시 시점에
    admin에게 미리 알리는 용도다 — 실제 커맨드 처리 중에 발견하면 그때는
    플레이어가 이미 "+"를 붙여 선언한 뒤라 되돌리기가 번거롭다. 그래서
    BattlefieldContext(전장)가 아직 없는 시점에도 부를 수 있도록 SkillData만
    받는다.
    """
    mode = data.keyword_mode
    if mode is None:
        return None

    if mode is not KeywordBoostMode.ROLL_BONUS and data.keyword_value is None:
        return f"'{data.id}': keyword_mode가 '{mode.value}'인데 keyword_value가 비어 있습니다."
    if data.keyword_value is not None and data.keyword_value <= 0:
        return f"'{data.id}': keyword_value는 1 이상이어야 합니다."

    if mode is KeywordBoostMode.EXTRA_TARGET:
        target_rule_module = importlib.import_module(
            "battle.objects.skill.target_functions"
        )
        rule: Type[SkillTargetRule] = getattr(target_rule_module, data.target_rule)
        if rule.ignores_input_targets:
            return (
                f"'{data.id}': target_rule({data.target_rule})은 대상을 입력받지 않아"
                " '대상 추가'를 적용할 수 없습니다."
            )
        if rule.target_count_is_area:
            return (
                f"'{data.id}': target_rule({data.target_rule})은 target_count를"
                " 범위로 쓰고 열을 하나만 입력받아 '대상 추가'를 적용할 수 없습니다."
            )
        return None

    if mode in (
        KeywordBoostMode.VALUE_BOOST,
        KeywordBoostMode.BUFF_VALUE_BOOST,
        KeywordBoostMode.BUFF_STACK_BOOST,
    ):
        effect = data.keyword_effect
        if effect is None:
            return (
                f"'{data.id}': keyword_effect_index({data.keyword_effect_index})에 해당하는"
                f" effect_{data.keyword_effect_index}가 비어 있습니다."
            )
        if (
            mode
            in (KeywordBoostMode.BUFF_VALUE_BOOST, KeywordBoostMode.BUFF_STACK_BOOST)
            and effect.buff_id is None
        ):
            return (
                f"'{data.id}': effect_{data.keyword_effect_index}가 버프를 부여하지 않아"
                f" '{mode.value}'를 적용할 수 없습니다."
            )
    return None
