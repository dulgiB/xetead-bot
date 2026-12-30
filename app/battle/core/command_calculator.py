from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Optional, Sequence

from battle.core.commands.define import RoundPhaseType
from battle.core.commands.admin import ADMIN_ID
from battle.core.commands.models import (
    BattleLogEntry,
    BattleLogEntryKind,
    BuffRemoveCalculateData,
    CommandPart,
    CommandPartData,
    FIELD_EFFECT_ADDED_RESULT,
    FIELD_EFFECT_REMOVED_RESULT,
    DamageCalculateData,
    HealCalculateData,
)
from battle.exceptions import CommandValidationError
from battle.objects.buff.buff_base import BuffAddData, BuffBase, BuffRemoveData
from battle.objects.character.buffed_stats import BuffedStats
from battle.objects.field_effect.models import (
    FieldEffectOp,
    FieldEffectSource,
    format_field_effect_turns,
    is_field_effect_holder,
)
from battle.objects.define import (
    ActionType,
    BuffApplyTiming,
    BuffCountDeductCondition,
    BuffType,
    CombatStatType,
    KeywordBoostMode,
    ValueSourceType,
)
from battle.objects.models import (
    BaseValueIndicator,
    CharacterId,
    DamageData,
    FloatValueModifier,
    HealData,
    IntValueModifier,
    MoveData,
    SummonData,
    ValueModifierBase,
    ValueWithModifiers,
)
from battle.objects.skill.define import SkillValueType
from utils.game_config import current as game_config

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.objects.buff.buff_events import BuffEvent
    from battle.objects.character.combat_character import CombatCharacter


@dataclass
class CalculatorMutableData:
    def __init__(
        self,
        move_list: list[MoveData],
        damage_list: list[DamageData],
        heal_list: list[HealData],
        buff_add_list: list[BuffAddData],
        buff_remove_list: Optional[list[BuffRemoveData]] = None,
        apply_timing: Optional[RoundPhaseType] = None,
        debuff_clear_list: Optional[list[CharacterId]] = None,
        field_effect_ops: Optional[list[FieldEffectOp]] = None,
        summon_list: Optional[list[SummonData]] = None,
    ):
        self.move_list: list[MoveData] = move_list
        self.damage_data_list: list[DamageCalculateData] = [
            DamageCalculateData(damage_data) for damage_data in damage_list
        ]
        self.heal_data_list: list[HealCalculateData] = [
            HealCalculateData(heal_data) for heal_data in heal_list
        ]
        self.buff_add_data_list: list[BuffAddData] = buff_add_list
        self.buff_remove_data_list: list[BuffRemoveCalculateData] = [
            BuffRemoveCalculateData(remove_data, None)
            for remove_data in (buff_remove_list or [])
        ]
        self.apply_timing: Optional[RoundPhaseType] = apply_timing
        self.debuff_clear_list: list[CharacterId] = debuff_clear_list or []
        self.field_effect_ops: list[FieldEffectOp] = field_effect_ops or []
        self.summon_list: list[SummonData] = summon_list or []
        # 실제로 전장에 들어온 소환 요청. 답글 표시용.
        self.summoned_list: list[SummonData] = []
        # 실제로 반영된 필드 효과의 (표시 이름, 걷었는지). 답글 표시용이며,
        # 이미 걸려 있어 무시됐거나 걸려 있지 않아 걷을 게 없었던 요청은
        # 남기지 않는다.
        # (효과 id, 해제 여부, 부여된 남은 턴). 남은 턴은 상시 효과·해제면 None.
        self.field_effect_results: list[tuple[str, bool, Optional[int]]] = []
        # 무효화된 대미지·회복의 (대상, 표시 메시지). NoDataEvent/ReflectEvent가 채운다.
        self.nullified_effect_list: list[tuple[CharacterId, str]] = []
        # 별도 계산기에서 이미 확정된 반응(ON_ENEMY_MOVE 반격 등)의 로그만
        # 이 effect에 얹기 위한 목록. BuffContainer.on_enemy_move()가 채운다.
        self.extra_log_entries: list[BattleLogEntry] = []


_KEYWORD_BOOST_LABEL = "키워드 보정"
MOVE_HP_COST_LABEL = "체력 소모"
# 출처 이름 없이 얹힌 적층형 사용 여부별 보정의 계산식 표시(테스트 등).
_STACK_STYLE_BONUS_LABEL = "필드 효과"


def _apply_keyword_boost_modifier(
    original_part: Optional["CommandPart"],
    data_by_effect: list[CalculatorMutableData],
    context: "BattlefieldContext",
) -> None:
    """키워드 보정("+")으로 선언된 커맨드의 대미지/회복에 보정을 얹는다.

    보정을 굴림값에 더하는 정수로 넣는 이유: 고정 대미지(FIXED)와 달리 뒤이은
    주는/받는 대미지 배율의 영향을 함께 받아야 하므로, IntValueModifier로 넣어
    ValueWithModifiers가 배율을 곱하기 *전에* 더해지게 한다.
    `applies_to_fixed=True`는 대미지가 FIXED 값인 스킬에서도 보정이 조용히
    사라지지 않게 하기 위함이다.

    CommandPartCalculator 인스턴스 생성 시점의 목록에만 적용한다 — 이후
    반격/반사 등 버프 이벤트가 추가하는 파생 대미지는 시전자의 선언 행동이
    아니므로 보정 대상이 아니다.

    버프를 강화하는 모드(BUFF_*)와 대상을 늘리는 모드(EXTRA_TARGET)는 계산이
    아니라 전개/검증 단계에서 이미 반영되므로 여기서는 아무 것도 하지 않는다.
    """
    if original_part is None or not original_part.keyword_boost:
        return

    if original_part.type_ == ActionType.ATTACK:
        _add_flat_bonus(
            data_by_effect, game_config().keyword_boost_attack_bonus, roll_only=True
        )
        return
    if original_part.type_ != ActionType.SKILL:
        # 아이템 등은 try_expansion_if_valid()에서 이미 걸러진다.
        return

    assert original_part.skill_id is not None
    skill_data = context.get_skill_data_by_id(original_part.skill_id)
    mode = skill_data.keyword_mode

    if mode is None or mode is KeywordBoostMode.ROLL_BONUS:
        _add_flat_bonus(data_by_effect, skill_data.keyword_boost_value, roll_only=True)
        return

    if mode is not KeywordBoostMode.VALUE_BOOST:
        return

    index = skill_data.keyword_effect_index
    effect = skill_data.keyword_effect
    if effect is None or not (0 <= index < len(data_by_effect)):
        # 설정 오류는 keyword_config_error가 이미 admin에게 알렸다. 커맨드를 통째로
        # 실패시키면 플레이어만 손해이므로 보정 없이 원래 스킬대로 진행한다.
        return
    if effect.precomputes_value:
        return

    # SkillValueType과 ValueType은 값("퍼센트")이 같은 별개의 str Enum이라,
    # 둘 중 무엇이 들어와도 같은 의미로 받으려면 `is`가 아니라 `==`여야 한다.
    if effect.value_type == SkillValueType.PERCENT:
        _boost_coefficient(data_by_effect[index], skill_data.keyword_boost_value)
    else:
        _add_flat_bonus([data_by_effect[index]], skill_data.keyword_boost_value)


def _apply_non_stacker_damage_bonus(
    original_part: Optional["CommandPart"],
    data_by_effect: list[CalculatorMutableData],
    context: "BattlefieldContext",
) -> None:
    """적층형 버프/디버프를 쓰지 않는 캐릭터의 기본 공격·스킬 대미지에 필드
    효과 등이 얹은 증가율을 반영한다(SkillEffectNonStackerDamageBonus).

    적층형을 쓰는 캐릭터는 대신 SkillEffectExtraStackBonus로 스택을 더 얻으므로,
    판정은 행동 하나가 아니라 캐릭터 단위다. 계산기 생성 시점에 한 번만 얹어
    반격 등 파생 대미지는 대상이 아니다.
    """
    if original_part is None or original_part.type_ not in (
        ActionType.ATTACK,
        ActionType.SKILL,
    ):
        return
    for effect_data in data_by_effect:
        for calc in effect_data.damage_data_list:
            attacker = context.characters.get(calc.base.attacker_id)
            if attacker is None:
                continue
            bonuses = attacker.status.non_stacker_damage_bonuses_by_source()
            if not any(bonuses.values()) or context.uses_stacking_buffs(attacker.id):
                continue
            # 출처(필드 효과·부적 이름)마다 한 항씩 얹는다. 같은 계열의 주는
            # 대미지 증감은 합연산이라 나눠 얹어도 수치는 같다.
            for source, bonus in bonuses.items():
                if bonus:
                    calc.given_modifiers.append(
                        FloatValueModifier(
                            source_name=source or _STACK_STYLE_BONUS_LABEL,
                            value=bonus,
                        )
                    )


def _add_flat_bonus(
    data_by_effect: list[CalculatorMutableData], bonus: int, roll_only: bool = False
) -> None:
    """대미지·회복 굴림에 정수 보정을 더한다. roll_only면 굴림 보정을 받는
    항목(BaseValueIndicator.takes_keyword_roll_bonus)에만 더한다."""
    modifier = IntValueModifier(
        source_name=_KEYWORD_BOOST_LABEL, value=bonus, applies_to_fixed=True
    )
    for effect_data in data_by_effect:
        calc_list: list[DamageCalculateData | HealCalculateData] = [
            *effect_data.damage_data_list,
            *effect_data.heal_data_list,
        ]
        for calc in calc_list:
            if roll_only and not calc.base.value.takes_keyword_roll_bonus:
                continue
            calc.given_modifiers.append(modifier)


def _boost_coefficient(effect_data: CalculatorMutableData, bonus: int) -> None:
    """스킬 계수(백분율)에 퍼센트 포인트를 더한다 (예: 130% + 30 → 160%).

    배율을 하나 더 곱하는 것과는 다르다 — 곱하면 130%×130%가 되어 시트에 적은
    "+30%p"보다 강해진다. 계수 자체를 갈아끼우므로 계산식에도 바뀐 계수 하나만
    보이고, 라벨로 보정이 들어갔음을 드러낸다.
    """
    label = f"계수+{_KEYWORD_BOOST_LABEL}"
    calc_list: list[DamageCalculateData | HealCalculateData] = [
        *effect_data.damage_data_list,
        *effect_data.heal_data_list,
    ]
    for calc in calc_list:
        base = calc.base.value
        if not isinstance(base, BaseValueIndicator) or base.coefficient is None:
            # 계수가 없는 형태(FIXED 등)는 정수 가산으로 떨어뜨린다.
            calc.given_modifiers.append(
                IntValueModifier(
                    source_name=_KEYWORD_BOOST_LABEL, value=bonus, applies_to_fixed=True
                )
            )
            continue
        boosted = replace(
            base.coefficient, source_name=label, value=base.coefficient.value + bonus
        )
        calc.base = replace(calc.base, value=replace(base, coefficient=boosted))


def _scale_by_hp_ratio(
    value: BaseValueIndicator, target: "CombatCharacter"
) -> BaseValueIndicator:
    """대상의 남은 체력 비율을 계수에 곱한다. 계수가 없는 고정값은 값 자체에
    곱해 내린다. 비율을 계수에 합쳐 두므로 계산식에는 곱해진 계수 하나가
    라벨과 함께 보인다.

    비율은 소수점 아래 둘째 자리까지 남기고 버린다. 계산식에 보이는 비율과
    실제로 곱한 비율이 같아야 플레이어가 검산할 수 있다."""
    max_hp = target.status[CombatStatType.MAX_HP]
    ratio_percent = max(0, target.status.curr_hp) * 100 // max_hp if max_hp > 0 else 0
    label = f"계수×남은 체력 비율 {ratio_percent / 100:.2f}"
    if value.coefficient is not None:
        scaled = replace(
            value.coefficient,
            source_name=label,
            value=value.coefficient.value * ratio_percent / 100,
        )
        return replace(value, coefficient=scaled)
    if isinstance(value.value, int):
        return replace(value, value=value.value * ratio_percent // 100)
    return value


class CommandPartCalculator:
    def __init__(self, data: CommandPartData, context: "BattlefieldContext"):
        self.context = context
        # "대미지를 주었을 때" 트리거 패시브가 ActionType.USE_ITEM까지
        # 발동시키지 않도록 구분하는 용도.
        self.action_type: Optional[ActionType] = (
            data.original_part.type_ if data.original_part is not None else None
        )
        self.buffed_stats_by_character: dict[CharacterId, BuffedStats] = {
            char_id: BuffedStats(
                character.status, {stat: [] for stat in CombatStatType}
            )
            for char_id, character in context.characters.items()
        }

        self.data_by_effect: list[CalculatorMutableData] = [
            CalculatorMutableData(
                data_per_effect.move_list,
                data_per_effect.damage_list,
                data_per_effect.heal_list,
                data_per_effect.buff_add_list,
                data_per_effect.buff_remove_list,
                data_per_effect.apply_timing,
                data_per_effect.debuff_clear_list,
                data_per_effect.field_effect_ops,
                data_per_effect.summon_list,
            )
            for data_per_effect in data.data_per_effect
            if data_per_effect is not None
        ]
        # assign_taunt_redirects()가 process() 전에 사전 배치했다면 채워진다.
        # None이면 사전 배치 대상이 아니라는 뜻(create_empty_for_buff의 반응형
        # 계산기 등)이라 _resolve_redirect()가 즉석 조회 폴백을 탄다.
        self.precomputed_taunt_redirects: Optional[dict[CharacterId, CharacterId]] = (
            None
        )

        self.processed_phase: Optional[RoundPhaseType] = None

        # 대미지 리다이렉트(도발/희생 방어) 결과. {원래 대상: 치환 대상}
        # 같은 커맨드(스킬)의 buff_add 등 부가 효과도 이 매핑을 따라 함께 이동한다.
        self._redirect_map: dict[CharacterId, CharacterId] = {}

        # GIVEN_DAMAGE/GIVEN_HEAL 기반 패시브의 (effect_seq_number, holder,
        # 발동원) 1회 발동 기록. 발동원은 호출측이 고유하게 정하는 값이다.
        self._fired_given_value_passives: set[tuple[int, CharacterId, int | str]] = (
            set()
        )

        # 한 커맨드 파트가 effect를 여러 개 써서 같은 대상을 여러 번 때려도
        # 실제로는 "한 번의 타격"이라, ON_ATTACK/ON_HIT 버프는 인스턴스 생애
        # 동안 공격자/대상별로 한 번만 발동시킨다.
        self._on_attack_fired: set[CharacterId] = set()
        self._on_hit_fired: set[CharacterId] = set()

        # 수치만 바꾸는 이벤트(is_pure_damage_modifier)를 이미 얹어 둔
        # (effect_seq_number, 보유자) 조합. 위의 1회 제한은 부수효과가 있는
        # 이벤트(반격·반사·지속 횟수 차감 등)를 위한 것이라, 그 제한을 그대로
        # 수치 수정자에까지 적용하면 두 번째 이후 effect의 대미지만 조용히
        # 배율을 못 받는다 — 수정자는 effect마다 다시 얹되 중복은 여기서 막는다.
        self._pure_modifiers_applied: set[tuple[int, CharacterId]] = set()

        # 이번 파트에서 지속 횟수를 다 쓴 버프. 파트가 끝날 때 걷는다 — 바로
        # 걷으면 같은 타격을 이루는 뒤 effect(돌진의 경로 광역 등)가 그 버프의
        # 배율을 못 받는다.
        self._count_finished_buffs: list[BuffBase] = []

        # 제3자 반응형 훅(ALLY_DAMAGED / ALLY_IN_RANGE_DAMAGED /
        # ALLY_IN_RANGE_ATTACKED)을 이미 발동시킨 (공격자, 대상) 쌍.
        # ON_ATTACK/ON_HIT와 같은 "한 번의 타격" 기준이다.
        self._reactive_hooks_fired: set[tuple[CharacterId, CharacterId]] = set()

        # 이 계산기에서 공격 굴림의 주사위를 최대치로 고정할 캐릭터.
        # MaxAttackRollEvent가 ON_ATTACK 디스패치 때 채우고, 굴림은 그 뒤
        # apply_damage()가 값을 읽을 때 일어나므로 같은 타격에 반영된다.
        self.max_roll_characters: set[CharacterId] = set()

        # 공격 쪽 이벤트를 대상마다 따로 판정할 때(광역기), 지금 판정 중인
        # 대상. None이면 그 effect의 보유자 대미지 전체에 적용한다 —
        # supports_target_scope인 이벤트만 이 값을 읽는다(in_event_scope()).
        self.event_target_scope: Optional[CharacterId] = None
        # 대상별로 판정한 공격력 증감과 굴림 최대치. 보유자 전체에 얹는
        # buffed_stats_by_character/max_roll_characters와 같은 역할을
        # (공격자, 대상) 단위로 한다.
        self.scoped_atk_bonuses: dict[
            tuple[CharacterId, CharacterId], list[IntValueModifier]
        ] = {}
        self.max_roll_pairs: set[tuple[CharacterId, CharacterId]] = set()

        # 대미지를 적용한 뒤 버프를 모두 벗길 (공격자, 대상). StripBuffsOnHitEvent가
        # effect별로 채우고 _process_buff_strip()이 그 effect의 대미지 뒤에 비운다.
        self._buff_strip_requests: dict[int, set[tuple[CharacterId, CharacterId]]] = {}

        _apply_keyword_boost_modifier(data.original_part, self.data_by_effect, context)
        _apply_non_stacker_damage_bonus(
            data.original_part, self.data_by_effect, context
        )

    @classmethod
    def create_empty_for_buff(
        cls, context: "BattlefieldContext"
    ) -> "CommandPartCalculator":
        empty = cls(
            CommandPartData(
                original_part=None,
                data_per_effect=tuple(),
            ),
            context,
        )
        empty.data_by_effect.append(CalculatorMutableData([], [], [], []))
        return empty

    @property
    def redirect_map(self) -> dict[CharacterId, CharacterId]:
        """도발/희생 방어로 대미지 대상이 치환된 (원래 대상 → 실제 대상)
        매핑. process()가 끝난 뒤 CommandPartProcessResult에 실어 답글
        포매터가 헤더에 표시하는 데 쓴다."""
        return self._redirect_map

    def process(
        self,
        phase: Optional[RoundPhaseType],
    ):
        self.processed_phase = phase
        self._prepare_redirects(phase)

        # 필드 효과 부여/해제는 대상이 없어 페이즈별 분기가 따로 필요 없다.
        # 적용 시점만 대미지와 같은 규칙으로 맞춘다 — 에너미 커맨드가 PRE와
        # POST에서 두 번 처리되므로, 기준이 없으면 두 번 반영된다.
        for i, mutable in enumerate(self.data_by_effect):
            if self._damage_processed_in_phase(mutable.apply_timing, phase):
                self._process_field_effect_ops(i)

        if phase == RoundPhaseType.ENEMY_PRE_ACTION:
            for i in range(len(self.data_by_effect)):
                timing = self.data_by_effect[i].apply_timing
                if timing is None:  # 아군 스킬
                    self._process_summon(i)
                    self._process_move(i)
                    self._process_buff_add(i, phase)
                elif timing == RoundPhaseType.ENEMY_PRE_ACTION:
                    self._process_summon(i)
                    self._process_move(i)
                    self._consume_stacks_and_process_damage(i)
                    self._process_heal(i)
                    self._process_all_buff_add(i)

        elif phase == RoundPhaseType.ALLY_ACTION:
            for i in range(len(self.data_by_effect)):
                self._process_summon(i)
                self._process_move(i)
                self._consume_stacks_and_process_damage(i)
                self._process_heal(i)
                self._process_buff_add(i, phase)

        elif phase == RoundPhaseType.ENEMY_POST_ACTION:
            for i in range(len(self.data_by_effect)):
                timing = self.data_by_effect[i].apply_timing
                if timing is None:  # 아군 스킬 — 이동은 PRE에서 이미 처리했다
                    self._consume_stacks_and_process_damage(i)
                    self._process_heal(i)
                    self._process_buff_add(i, phase)
                elif timing == RoundPhaseType.ENEMY_POST_ACTION:
                    self._process_summon(i)
                    self._process_move(i)
                    self._consume_stacks_and_process_damage(i)
                    self._process_heal(i)
                    self._process_all_buff_add(i)

        elif phase == RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY:
            pass

        else:
            # phase가 없다면 BuffContainer에서 호출한 경우
            for i in range(len(self.data_by_effect)):
                self._process_move(i)
                self._consume_stacks_and_process_damage(i)
                self._process_heal(i)

        self._remove_count_finished_buffs()

    def _remove_count_finished_buffs(self: "CommandPartCalculator") -> None:
        container = self.context.buff_container
        for buff in self._count_finished_buffs:
            # 같은 파트에서 다시 걸려 지속시간이 갱신됐으면 남긴다.
            still_held = any(
                held is buff for held in container.get_buffs_by(buff.applied_to, None)
            )
            if still_held and buff.duration.finished:
                container.remove(buff.uid)
        self._count_finished_buffs.clear()

    def _process_field_effect_ops(
        self: "CommandPartCalculator", effect_seq_number: int
    ) -> None:
        mutable = self.data_by_effect[effect_seq_number]
        for op in mutable.field_effect_ops:
            if op.remove:
                removed = self.context.remove_field_effect(op.effect_id)
                if removed is not None:
                    mutable.field_effect_results.append((removed.id, True, None))
                continue

            added = self.context.add_field_effect(
                op.effect_id,
                FieldEffectSource.SKILL,
                op.source_detail,
                turns=op.turns,
            )
            if added is not None:
                mutable.field_effect_results.append(
                    (added.id, False, added.remaining_turns)
                )

    def _process_summon(self: "CommandPartCalculator", effect_seq_number: int) -> None:
        """소환한 캐릭터는 코스트를 가득 채운 채 들어와, 같은 라운드에 바로
        행동할 수 있다.

        사전 검증은 선언 시점의 전장을 본다. 적 공격 정산에 소환하도록 둔
        효과는 그 사이 열이 찼을 수 있어, 배치 실패를 커맨드 전체의 실패로
        만들지 않고 그 소환만 빼고 답글에 남긴다.
        """
        mutable = self.data_by_effect[effect_seq_number]
        for summon in mutable.summon_list:
            try:
                character = self.context.summon_character(summon)
            except CommandValidationError as e:
                mutable.nullified_effect_list.append(
                    (summon.character_id, f"소환 실패: {e}")
                )
                continue
            character.status.refill_cost_for_round()
            mutable.summoned_list.append(summon)

    def _is_declared_move(self: "CommandPartCalculator", move_data: MoveData) -> bool:
        """이 이동이 그 캐릭터가 스스로 선언한 이동인지.

        캐릭터 커맨드(이동·공격·스킬·아이템) 안에서 자기 자신을 옮긴 경우만
        센다. 패시브·버프가 만든 계산기(`action_type`이 None)와 admin 강제
        이동은 선언이 아니고, 밀어내기·끌어오기는 `is_forced`로 걸러진다."""
        if self.action_type is None or self.action_type == ActionType.ADMIN:
            return False
        return not move_data.is_forced

    def _process_move(self: "CommandPartCalculator", effect_seq_number: int) -> None:
        for move_data in self.data_by_effect[effect_seq_number].move_list:
            self.context.move_character_to(
                move_data.character_id,
                move_data.to_position,
                declared=self._is_declared_move(move_data),
            )
            self.context.buff_container.on_enemy_move(
                move_data.character_id, self, effect_seq_number
            )
            if move_data.hp_cost:
                self._pay_move_hp_cost(effect_seq_number, move_data)

    def _pay_move_hp_cost(
        self: "CommandPartCalculator", effect_seq_number: int, move_data: MoveData
    ) -> None:
        """반사·방어막·부활 페널티가 끼어들면 안 되는 순수 자원 소비라 대미지
        파이프라인을 타지 않는다. 답글과 시트 반영은 대미지 로그 엔트리로 같은
        경로를 탄다(키워드 보정 대가와 같다)."""
        character = self.context.characters.get(move_data.character_id)
        if character is None:
            return
        character.status.curr_hp -= move_data.hp_cost
        self.data_by_effect[effect_seq_number].extra_log_entries.append(
            BattleLogEntry(
                target_name=character.id.name,
                kind=BattleLogEntryKind.DAMAGE,
                result=f"대미지 {move_data.hp_cost}",
                value=move_data.hp_cost,
                hp_after=character.status.curr_hp,
                max_hp=character.status[CombatStatType.MAX_HP],
                source_labels=(MOVE_HP_COST_LABEL,),
            )
        )

    def _consume_stacks_and_process_damage(
        self: "CommandPartCalculator", effect_seq_number: int
    ) -> None:
        """스택 차감 → 대미지 → 유예된 스택 차감 순으로 처리한다.

        기본은 대미지보다 먼저 차감하는 것이다(CONSUMED_BUFF_STACK 값소스가
        차감량을 읽어야 하므로). `BuffRemoveData.after_damage`가 켜진 항목만
        대미지 뒤로 미뤄, 소모하는 일격 자신은 그 버프가 아직 걸린 상태를
        보고 계산되게 한다.
        """
        self._process_buff_remove(effect_seq_number, after_damage=False)
        self._process_damage(effect_seq_number)
        self._process_buff_remove(effect_seq_number, after_damage=True)
        self._process_buff_strip(effect_seq_number)

    def _process_buff_strip(
        self: "CommandPartCalculator", effect_seq_number: int
    ) -> None:
        """StripBuffsOnHitEvent가 요청한 대상의 버프(BuffType.BUFF, 패시브 제외)를
        이 effect의 대미지를 적용한 **뒤에** 전부 제거한다.

        뒤에 하는 이유: "공격당한 아군은 그 시점의 버프가 해제된다"이므로 그
        일격 자체는 방어막·반사·경감을 그대로 받는다. 앞에서 벗기면 그
        일격이 방어 버프를 무시하는 효과가 된다.

        대미지 항목이 방어막·반사로 리스트에서 빠졌어도 공격당한 것이므로
        벗긴다. 대상이 이미 쓰러져 전장에서 빠졌으면 건너뛴다."""
        requests = self._buff_strip_requests.pop(effect_seq_number, set())
        effect_data = self.data_by_effect[effect_seq_number]
        for _attacker, target in sorted(requests, key=lambda p: p[1].name):
            if target not in self.context.characters:
                continue
            strippable = [
                buff
                for buff in self.context.buff_container.get_buffs_by(target, None)
                if buff.buff_type == BuffType.BUFF and not buff.duration.is_passive
            ]
            if not strippable:
                continue
            labels = []
            for buff in sorted(strippable, key=lambda b: b.applied_at):
                labels.append(buff.display_id_label())
                self.context.buff_container.remove(buff.uid)
            effect_data.extra_log_entries.append(
                BattleLogEntry(
                    target_name=target.name,
                    kind=BattleLogEntryKind.BUFF_CLEAR,
                    result="모든 버프 해제 ("
                    + ", ".join(f"[{x}]" for x in labels)
                    + ")",
                )
            )

    def _process_buff_remove(
        self: "CommandPartCalculator",
        effect_seq_number: int,
        *,
        after_damage: bool,
    ) -> None:
        """적층형 버프의 스택을 실제로 차감하고, 실제 차감량을 result_value에
        기록한다(CONSUMED_BUFF_STACK 조회용). 스택이 부족해도 있는 만큼만 차감하고
        실패하지 않는다. `after_damage`가 같은 항목만 이번 호출에서 처리한다.

        스택이 0이 되면 버프 인스턴스를 그 자리에서 제거한다 — 남겨 두면
        수치가 0인데도 "그 버프를 보유 중"으로 잡혀(TargetHasDebuffCondition,
        reference_buff_id 조회 등) 남은 지속시간 동안 효과가 계속 붙고, 필드
        요약에도 `[버프] (N턴/0스택)`으로 표시된다. 로그에 찍을 "최종 스택"은
        제거 전에 remaining_stack으로 빼 둔다."""
        for remove_calc in self.data_by_effect[effect_seq_number].buff_remove_data_list:
            base = remove_calc.base
            if base.after_damage != after_damage:
                continue
            buff = self.context.get_buff_instance(base.applied_to, base.buff_id)
            current = buff.stack_count if buff is not None else 0
            removed = min(base.requested_amount, current)
            if buff is not None and removed:
                buff.stack_count -= removed
                if buff.stack_count <= 0:
                    self.context.buff_container.remove(buff.uid)
            remove_calc.result_value = removed
            remove_calc.remaining_stack = buff.stack_count if buff is not None else 0

    @staticmethod
    def _damage_processed_in_phase(
        apply_timing: Optional[RoundPhaseType], phase: Optional[RoundPhaseType]
    ) -> bool:
        """주어진 effect의 대미지가 해당 phase에서 실제로 적용되는지 여부.

        process()의 페이즈별 분기 로직과 일치해야 한다.
        """
        if phase == RoundPhaseType.ENEMY_PRE_ACTION:
            return apply_timing == RoundPhaseType.ENEMY_PRE_ACTION
        if phase == RoundPhaseType.ENEMY_POST_ACTION:
            return (
                apply_timing is None or apply_timing == RoundPhaseType.ENEMY_POST_ACTION
            )
        if phase == RoundPhaseType.ALLY_ACTION or phase is None:
            return True
        return False  # BUFF_UPDATE_AND_NEXT_ROUND_STANDBY 등

    def _prepare_redirects(
        self: "CommandPartCalculator", phase: Optional[RoundPhaseType]
    ) -> None:
        """도발/희생 방어 리다이렉트를 계산해 대미지 target을 치환하고 매핑을 기록한다.

        이 페이즈에서 실제로 대미지가 적용되는 effect만 대상으로 하므로, 희생 방어
        횟수 차감은 적군 커맨드의 PRE/POST 이중 처리에서도 한 번만 일어난다.
        기록된 매핑은 같은 커맨드의 buff_add(디버프 등) 부가 효과에도 적용된다.
        """
        self._redirect_map = {}
        for mutable in self.data_by_effect:
            if not self._damage_processed_in_phase(mutable.apply_timing, phase):
                continue
            for damage_calc in mutable.damage_data_list:
                original = damage_calc.base.target_id
                final, reduction, label = self._resolve_redirect(
                    damage_calc.base.attacker_id,
                    original,
                    ignores_taunt=damage_calc.base.ignores_taunt,
                )
                if final != original:
                    damage_calc.base = replace(damage_calc.base, target_id=final)
                    self._redirect_map[original] = final
                # 버프가 아니라 게임 메커니즘이므로 FIXED 대미지에도 적용된다.
                if reduction:
                    damage_calc.received_modifiers.append(
                        FloatValueModifier(
                            source_name=label,
                            value=-reduction,
                            applies_to_fixed=True,
                        )
                    )

    def _resolve_redirect(
        self: "CommandPartCalculator",
        attacker_id: CharacterId,
        original_target: CharacterId,
        ignores_taunt: bool = False,
    ) -> tuple[CharacterId, float, str]:
        """도발(공격자 기준) → 대리 수령(대상 기준) 순으로 최종 대상을 결정한다.

        ignores_taunt=True(열 광역기 등)면 도발 리다이렉트 단계를 건너뛴다.

        반환: (최종 대상, 경감 퍼센트, 계산식에 표시할 이름). 대리 수령 버프가
        없으면 경감은 0이고 이름은 빈 문자열이다.
        """
        final = original_target
        reduction: float = 0
        label = ""
        # 열 광역기 등 ignores_taunt 항목은 대상별 개별 판단이 설계 의도다.
        if not ignores_taunt:
            if self.precomputed_taunt_redirects is not None:
                taunt_target = self.precomputed_taunt_redirects.get(original_target)
            else:
                taunt_target = self._get_target_override(attacker_id)
            if taunt_target is not None and taunt_target in self.context.characters:
                final = taunt_target
        sacrifice = self._consume_sacrifice_protector(final)
        if sacrifice is not None:
            final, reduction, label = sacrifice
        return final, reduction, label

    def _get_target_override(
        self: "CommandPartCalculator", attacker_id: CharacterId
    ) -> Optional[CharacterId]:
        """precomputed_taunt_redirects가 없는 반응형 경로(create_empty_for_buff
        등)에서만 쓰이는 폴백. attacker_id에게 걸린 도발 등 대상 치환 버프 중
        동시에 여러 인스턴스(예: 서로 다른 캐릭터가 각각 건 [도발])가 있으면
        가장 최근에 걸리거나 갱신된 것(applied_at 최댓값)이 우선한다 —
        get_buffs_by()의 순회 순서(set 내부 순서, 사실상 무작위)에 의존하면
        어느 도발이 실제로 적용될지 실행마다 달라진다."""
        from battle.core.taunt_redirect import holder_ignores_taunt

        if holder_ignores_taunt(self.context, attacker_id):
            return None
        best_override: Optional[CharacterId] = None
        best_seq = -1
        for buff in self.context.buff_container.get_buffs_by(
            attacker_id, BuffApplyTiming.ON_ACTION
        ):
            override = buff.get_target_override()
            if override is not None and buff.applied_at > best_seq:
                best_seq = buff.applied_at
                best_override = override
        return best_override

    def _redirect_applied_to(
        self: "CommandPartCalculator", data: BuffAddData
    ) -> BuffAddData:
        """buff_add의 부여 대상이 리다이렉트된 대미지 대상이면 함께 치환한다."""
        if data.applied_to in self._redirect_map:
            return replace(data, applied_to=self._redirect_map[data.applied_to])
        return data

    def _consume_sacrifice_protector(
        self: "CommandPartCalculator", target_id: CharacterId
    ) -> Optional[tuple[CharacterId, float, str]]:
        """target_id를 보호하는 대리 수령 버프가 있으면 (보호자, 경감 퍼센트,
        버프 id)를 반환한다.

        경감 퍼센트는 버프의 value(퍼센트 포인트, 예: 20 → 보호자 받는 대미지 −20%)다.
        버프 id는 계산식에 그대로 표시되므로, 이 메커니즘을 쓰는 버프가 여럿이면
        각자 자기 이름으로 나온다 — 특정 버프 이름을 여기 박아 두면 시트에서
        그 버프를 지우거나 이름을 바꿔도 계산식은 옛 이름을 계속 보여준다.
        """
        for buff in self.context.buff_container.get_buffs_by(
            target_id, BuffApplyTiming.ON_ACTION
        ):
            protector = buff.get_sacrifice_override()
            if protector is None:
                continue
            if protector not in self.context.characters:
                continue
            if buff.duration.remaining_count is not None:
                buff.duration.remaining_count -= 1
                if buff.duration.finished:
                    self.context.buff_container.remove(buff.uid)
            return protector, buff.value, buff.id
        return None

    @staticmethod
    def _is_live_damage_calc(
        context: "BattlefieldContext", damage_calc: "DamageCalculateData"
    ) -> bool:
        return (
            _is_live_source(context, damage_calc.base.attacker_id)
            and damage_calc.base.target_id in context.characters
        )

    def _process_damage(self: "CommandPartCalculator", effect_seq_number: int) -> None:
        # 리다이렉트로도 구제되지 않은, 이미 사망한 공격자/대상 항목은 건너뛴다.
        # apply()가 무효화(BuffNoDamage 등)로 리스트 자체를 바꿀 수 있어
        # 두 번째 순회는 최신 리스트를 다시 읽는다.
        live_damage_calcs = [
            damage_calc
            for damage_calc in self.data_by_effect[effect_seq_number].damage_data_list
            if self._is_live_damage_calc(self.context, damage_calc)
        ]

        # 여러 effect가 같은 대상에게 대미지를 더하는 것은 여러 번의 타격이
        # 아니라 한 번의 타격을 구성하는 요소들이므로, ON_ATTACK/ON_HIT는
        # 공격자 1명/대상 1명당 한 번만 적용·차감한다.
        for damage_calc in live_damage_calcs:
            attacker_id = damage_calc.base.attacker_id
            # ON_ACTION 버프는 역할과 무관하게 target_id==holder로만 필터링하므로,
            # 공격자==대상인 자멸형 자기 대미지는 이 ON_ATTACK 디스패치에서도
            # 대상 본인의 방어 버프를 깨울 수 있다 — ON_HIT 쪽과 동일하게 막는다.
            if (
                attacker_id == damage_calc.base.target_id
                and not damage_calc.base.triggers_holder_action_buffs
            ):
                continue
            if attacker_id in self._on_attack_fired:
                # 부수효과가 있는 이벤트는 이미 한 번 돌았으므로 다시 돌리지
                # 않되, 주는 대미지 배율은 이 effect의 항목에도 얹어야 한다.
                self._apply_pure_modifier_events(
                    effect_seq_number,
                    attacker_id,
                    damage_calc.base.target_id,
                    scope_targets=self._attack_targets(effect_seq_number, attacker_id),
                )
                continue
            self._on_attack_fired.add(attacker_id)
            self._apply_buff_events(
                effect_seq_number,
                attacker_id,
                BuffCountDeductCondition.ON_ATTACK,
                damage_calc.base.target_id,
                scope_targets=self._attack_targets(effect_seq_number, attacker_id),
            )

        for damage_calc in live_damage_calcs:
            target_id = damage_calc.base.target_id
            if target_id in self._on_hit_fired:
                # ON_ATTACK 쪽과 같은 이유로, 받는 대미지 배율만 이 effect의
                # 항목에 다시 얹는다(반사·방어막 등 부수효과는 재실행 금지).
                self._apply_pure_modifier_events(
                    effect_seq_number, target_id, damage_calc.base.attacker_id
                )
            else:
                self._on_hit_fired.add(target_id)
                # 같은 대상을 향한 대미지가 전부 자멸형일 때만 건너뛴다.
                if any(
                    dc.base.target_id == target_id
                    and dc.base.triggers_holder_action_buffs
                    for dc in live_damage_calcs
                ):
                    self._apply_buff_events(
                        effect_seq_number,
                        target_id,
                        BuffCountDeductCondition.ON_HIT,  # noqa: F821
                        damage_calc.base.attacker_id,
                    )
            # 방금 적용한 ON_HIT 버프(반사 등)가 이 항목을 리스트에서 통째로
            # 제거했을 수 있다. 그러면 대상은 대미지를 전혀 받지 않은 것이므로
            # ALLY_DAMAGED 계열이 발동하면 안 된다 — live_damage_calcs는 루프
            # 시작 시점의 스냅샷이라 매번 실제 리스트를 다시 확인해야 한다.
            still_live = any(
                dc is damage_calc
                for dc in self.data_by_effect[effect_seq_number].damage_data_list
            )
            if not still_live:
                continue
            if not damage_calc.base.triggers_received_damage_passives:
                continue
            # 반응형 훅도 ON_ATTACK/ON_HIT와 같은 "한 번의 타격" 기준을 따른다.
            # 대미지 항목마다 부르면 effect를 여러 개 써서 같은 대상을 때리는
            # 스킬에서 반격·추가 대미지 버프가 구성요소 수만큼 붙는다. 대상이
            # 여럿인 광역기는 (공격자, 대상) 쌍이 서로 달라 대상별로 정상
            # 발동한다.
            reactive_key = (damage_calc.base.attacker_id, target_id)
            if reactive_key in self._reactive_hooks_fired:
                continue
            self._reactive_hooks_fired.add(reactive_key)
            self.context.buff_container.on_character_damaged(
                damage_calc.base.target_id, self, effect_seq_number
            )
            self.context.buff_container.on_ally_in_range_damaged(
                damage_calc.base.target_id,
                damage_calc.base.attacker_id,
                self,
                effect_seq_number,
            )
            self.context.buff_container.on_ally_in_range_attacked(
                damage_calc.base.attacker_id,
                damage_calc.base.target_id,
                self,
                effect_seq_number,
            )
        for damage_calc in list(
            self.data_by_effect[effect_seq_number].damage_data_list
        ):
            if not self._is_live_damage_calc(self.context, damage_calc):
                continue
            target = self.context.characters[damage_calc.base.target_id]
            damage_calc.received_modifiers.extend(
                self.target_stat_modifiers(damage_calc)
            )

            if damage_calc.base.scales_with_target_hp_ratio:
                damage_calc.base = replace(
                    damage_calc.base,
                    value=_scale_by_hp_ratio(damage_calc.base.value, target),
                )

            damage_value = ValueWithModifiers(
                damage_calc.base.value,
                damage_calc.given_modifiers,
                damage_calc.received_modifiers,
            )
            damage_calc.result_value = self.context.apply_damage(
                damage_calc.base.attacker_id,
                damage_calc.base.target_id,
                damage_value,
                self,
                effect_seq_number,
            )
            # 반사처럼 FIXED 고정값인 항목은 여기서 다시 계산하면 표시할 게
            # 없어지므로, 이벤트가 미리 만들어 둔 계산식을 그대로 남긴다.
            if damage_calc.roll_display is None:
                damage_calc.roll_display = damage_value.format_calculation()
            damage_calc.hp_after = target.status.curr_hp
            damage_calc.max_hp = target.status[CombatStatType.MAX_HP]

        # 방어막·반사가 막는 것은 대미지뿐이고 부가 효과는 그대로 적용되므로,
        # 막힌 타격도 "공격당함"으로 센다. apply_damage()는 대미지가 실제로
        # 들어간 항목만 기록하므로, 무효화로 빠진 항목을 여기서 채운다.
        for damage_calc in live_damage_calcs:
            self.context.attacked_this_round.add(
                (damage_calc.base.attacker_id, damage_calc.base.target_id)
            )

    def target_stat_modifiers(
        self: "CommandPartCalculator", damage_calc: "DamageCalculateData"
    ) -> list[ValueModifierBase]:
        """버프가 아니라 대상 캐릭터에 상시로 붙는 받는 쪽 수정자(마법 저항,
        부활 페널티). 버프 이벤트가 끝난 뒤 대미지를 적용하는 시점에 얹는다."""
        # 공격자가 필드 효과나 시스템이면 전장에 없다. 속성을 정해 오지
        # 않은 항목(시스템이 건 지속 대미지 등)은 필드 대미지와 같이 물리다.
        attacker = self.context.characters.get(damage_calc.base.attacker_id)
        target = self.context.characters[damage_calc.base.target_id]
        modifiers: list[ValueModifierBase] = []

        if damage_calc.base.is_magic_attack is not None:
            is_magic_attack = damage_calc.base.is_magic_attack
        elif attacker is not None:
            is_magic_attack = attacker.status.is_magic_attacker
        else:
            is_magic_attack = False
        if is_magic_attack:
            modifiers.append(target.status.m_res)

        # 버프가 아니라 캐릭터에 상시로 붙는 게임 메커니즘이므로 FIXED
        # 대미지에도 적용된다.
        revival_penalty = target.status.revival_penalty
        if revival_penalty is not None:
            penalty_percent = self.context.revival_penalty_percent
            if penalty_percent != 100:
                revival_penalty = replace(
                    revival_penalty,
                    value=revival_penalty.value * penalty_percent / 100,
                )
            modifiers.append(revival_penalty)
        return modifiers

    @staticmethod
    def _is_live_heal_calc(
        context: "BattlefieldContext", heal_calc: "HealCalculateData"
    ) -> bool:
        return (
            _is_live_source(context, heal_calc.base.healer_id)
            and heal_calc.base.target_id in context.characters
        )

    def _process_heal(self: "CommandPartCalculator", effect_seq_number: int) -> None:
        # apply()가 무효화(BuffNoHeal 등)로 리스트 자체를 바꿀 수 있어
        # 두 번째 순회는 최신 리스트를 다시 읽는다.
        for heal_calc in [
            heal_calc
            for heal_calc in self.data_by_effect[effect_seq_number].heal_data_list
            if self._is_live_heal_calc(self.context, heal_calc)
        ]:
            self._apply_buff_events(
                effect_seq_number,
                heal_calc.base.healer_id,
                None,
                heal_calc.base.target_id,
            )
            self._apply_buff_events(
                effect_seq_number,
                heal_calc.base.target_id,
                None,
                heal_calc.base.healer_id,
            )
        for heal_calc in list(self.data_by_effect[effect_seq_number].heal_data_list):
            if not self._is_live_heal_calc(self.context, heal_calc):
                continue
            target = self.context.characters[heal_calc.base.target_id]
            heal_value = ValueWithModifiers(
                heal_calc.base.value, heal_calc.given_modifiers, []
            )
            heal_calc.result_value = self.context.apply_heal(
                heal_calc.base.healer_id,
                heal_calc.base.target_id,
                heal_value,
                self,
                effect_seq_number,
            )
            heal_calc.roll_display = heal_value.format_calculation()
            heal_calc.hp_after = target.status.curr_hp
            heal_calc.max_hp = target.status[CombatStatType.MAX_HP]

    def _buff_add_gate_passes(
        self: "CommandPartCalculator", data: BuffAddData, effect_seq_number: int
    ) -> bool:
        """조건부 부여 게이트 판정. gate_value_source가 없으면 항상 통과."""
        if data.gate_value_source is None:
            return True
        if data.gate_value_source == ValueSourceType.CONSUMED_BUFF_STACK:
            total = sum(
                d.result_value
                for effect in self.data_by_effect[: effect_seq_number + 1]
                for d in effect.buff_remove_data_list
                if d.result_value is not None
            )
            return total >= (data.gate_value or 0)
        if data.gate_value_source == ValueSourceType.GIVEN_HEAL:
            total = sum(
                d.result_value
                for effect in self.data_by_effect[: effect_seq_number + 1]
                for d in effect.heal_data_list
                if d.result_value is not None
            )
            return total >= (data.gate_value or 0)
        return True

    def _process_buff_add(
        self: "CommandPartCalculator",
        effect_seq_number: int,
        phase: RoundPhaseType,
    ) -> None:
        buff_add_list = self.data_by_effect[effect_seq_number].buff_add_data_list
        if phase == RoundPhaseType.ALLY_ACTION:
            for data in buff_add_list:
                if self._buff_add_gate_passes(data, effect_seq_number):
                    self.context.buff_container.add(self._redirect_applied_to(data))
        elif phase == RoundPhaseType.ENEMY_PRE_ACTION:
            for data in buff_add_list:
                if data.add_timing == RoundPhaseType.ENEMY_PRE_ACTION and (
                    self._buff_add_gate_passes(data, effect_seq_number)
                ):
                    self.context.buff_container.add(self._redirect_applied_to(data))
        elif phase == RoundPhaseType.ENEMY_POST_ACTION:
            for data in buff_add_list:
                if data.add_timing == RoundPhaseType.ENEMY_POST_ACTION and (
                    self._buff_add_gate_passes(data, effect_seq_number)
                ):
                    self.context.buff_container.add(self._redirect_applied_to(data))
        else:
            raise ValueError(f"Cannot add buffs at this phase: {phase}")

    def _process_all_buff_add(
        self: "CommandPartCalculator",
        effect_seq_number: int,
    ) -> None:
        """apply_timing이 명시된 에너미 스킬 effect용: buff_add_timing에 무관하게 모두 추가."""
        for data in self.data_by_effect[effect_seq_number].buff_add_data_list:
            if self._buff_add_gate_passes(data, effect_seq_number):
                self.context.buff_container.add(self._redirect_applied_to(data))

    def _apply_pure_modifier_events(
        self: "CommandPartCalculator",
        effect_seq_number: int,
        char_id: CharacterId,
        attacker_or_target: Optional[CharacterId],
        scope_targets: Sequence[CharacterId] = (),
    ) -> None:
        """char_id의 ON_ACTION 버프 중 수치만 바꾸는 것(is_pure_damage_modifier)만
        골라 이 effect의 대미지 항목에 얹는다.

        _apply_buff_events()와 달리 지속 횟수를 차감하지 않고 부수효과 이벤트도
        건너뛴다 — 같은 커맨드 안에서 이미 한 번 디스패치한 공격자/대상에게
        "이 effect의 대미지에도 배율은 붙어야 한다"만 채워 주는 용도이기
        때문이다. 수정자 이벤트는 이 effect의 대미지 항목 전체를 훑어 조건이
        맞는 것마다 배율을 append하므로, 같은 effect에서 두 번 호출되면 그대로
        중복 적용된다 — (effect, 보유자)당 1회로 막는다."""
        key = (effect_seq_number, char_id)
        if key in self._pure_modifiers_applied:
            return
        self._pure_modifiers_applied.add(key)

        for buff in self.context.buff_container.get_buffs_by(
            char_id, BuffApplyTiming.ON_ACTION
        ):
            event = buff.create_event()
            if not event.is_pure_damage_modifier:
                continue
            self._dispatch_event(
                event, char_id, attacker_or_target, effect_seq_number, scope_targets
            )

    def _attack_targets(
        self: "CommandPartCalculator", effect_seq_number: int, attacker_id: CharacterId
    ) -> list[CharacterId]:
        """이 effect에서 attacker_id가 때리는 대상들(중복 제거, 순서 유지)."""
        return list(
            dict.fromkeys(
                dc.base.target_id
                for dc in self.data_by_effect[effect_seq_number].damage_data_list
                if dc.base.attacker_id == attacker_id
            )
        )

    def in_event_scope(self, target_id: CharacterId) -> bool:
        """대상별 판정 중이면 그 대상의 항목인지. 아니면 항상 True."""
        return self.event_target_scope is None or target_id == self.event_target_scope

    def _dispatch_event(
        self: "CommandPartCalculator",
        event: "BuffEvent",
        char_id: CharacterId,
        attacker_or_target: Optional[CharacterId],
        effect_seq_number: int,
        scope_targets: Sequence[CharacterId],
    ) -> bool:
        """이벤트를 판정해 적용하고, 한 번이라도 적용됐는지 돌려준다.

        광역기는 대상이 여럿인데 ON_ATTACK 디스패치는 공격자당 한 번이라,
        대상에 따라 갈리는 조건(이동 여부·거리·연타 등)을 첫 대상 하나로
        판정하면 그 결과가 모든 대상에 똑같이 붙는다. 대상마다 따로 얹을 수
        있는 이벤트(supports_target_scope)는 대상별로 판정하고, 그 대상의
        항목에만 적용한다. 그렇지 않은 이벤트는 예전처럼 한 번 판정한다."""
        if len(scope_targets) > 1 and event.supports_target_scope:
            applied = False
            for target_id in scope_targets:
                if not event.is_applied(self.context, char_id, target_id):
                    continue
                self.event_target_scope = target_id
                try:
                    event.apply(char_id, target_id, self, effect_seq_number)
                finally:
                    self.event_target_scope = None
                applied = True
            return applied
        if event.is_applied(self.context, char_id, attacker_or_target):
            # 상대가 없는 호출(회복 등)도 예전부터 같은 경로로 None을 넘겨 왔다.
            event.apply(
                char_id,
                attacker_or_target,  # type: ignore[arg-type]
                self,
                effect_seq_number,
            )
            return True
        return False

    def _apply_buff_events(
        self: "CommandPartCalculator",
        effect_seq_number: int,
        char_id: CharacterId,
        deduct_condition: Optional[BuffCountDeductCondition],
        attacker_or_target: Optional[CharacterId] = None,
        scope_targets: Sequence[CharacterId] = (),
    ) -> None:
        """scope_targets는 공격 쪽 디스패치에서 이 effect로 char_id가 때리는
        대상들이다. 둘 이상이면 대상마다 따로 판정할 수 있는 이벤트를 대상별로
        판정한다(_dispatch_event())."""
        # 전체 디스패치는 수정자 이벤트도 함께 얹으므로, 같은 effect에서
        # _apply_pure_modifier_events()가 또 얹지 않도록 여기서 표시해 둔다.
        self._pure_modifiers_applied.add((effect_seq_number, char_id))

        buffs = self.context.buff_container.get_buffs_by(
            char_id, BuffApplyTiming.ON_ACTION
        )
        buff_events = [(buff, buff.create_event()) for buff in buffs]
        buff_events.sort(key=lambda pair: pair[1].priority.value)

        # 조건이 실제로 충족되어 발동한 버프만 지속 횟수를 소모한다.
        applied_buffs: list[BuffBase] = []
        for buff, event in buff_events:
            if self._dispatch_event(
                event, char_id, attacker_or_target, effect_seq_number, scope_targets
            ):
                applied_buffs.append(buff)

        if deduct_condition is not None:
            for buff in applied_buffs:
                buff.duration.deduct_count(deduct_condition)
                if buff.duration.finished:
                    self._count_finished_buffs.append(buff)


def _damage_calcs_for_target(
    calculator: "CommandPartCalculator", target_id: CharacterId
) -> list["DamageCalculateData"]:
    return [
        damage_calc
        for effect_data in calculator.data_by_effect
        for damage_calc in effect_data.damage_data_list
        if damage_calc.result_value is not None
        and damage_calc.base.target_id == target_id
    ]


def _build_damage_entry(
    calculator: "CommandPartCalculator", target_id: CharacterId
) -> BattleLogEntry:
    """target_id에게 이 커맨드 파트(스킬 1회 사용) 안에서 일어난 대미지를 전부 모아
    하나의 로그 엔트리로 합친다. 스킬 하나가 effect를 여러 개 써서 같은 대상에게
    여러 번 대미지를 입혀도(예: 공격 굴림 대미지 + 스택 소모 대미지) 실제로는
    한 번의 타격이므로, HP도 순차적으로 두 줄 보여주지 않고 최종 결과 한 줄로
    보여준다. 계산식은 각 구성 요소의 계산식을 "+"로 이어붙인다.

    0 대미지 구성 요소는 계산식에서 뺀다 — 소모할 스택이 없었던 스택 비례
    항목처럼 합계에 아무것도 더하지 않는 항목이 "+ 0[버프] × 5"로 남으면
    계산식만 길어진다. 전부 0일 때는 그대로 두어, 왜 0이 나왔는지 설명할
    식이 통째로 사라지지 않게 한다."""
    calcs = _damage_calcs_for_target(calculator, target_id)
    total_value = sum(c.result_value for c in calcs if c.result_value is not None)
    last = calcs[-1]
    display_calcs = [c for c in calcs if c.result_value] or calcs
    if len(display_calcs) == 1:
        roll_display = display_calcs[0].roll_display
    else:
        roll_display = " + ".join(
            c.roll_display if c.roll_display is not None else str(c.result_value)
            for c in display_calcs
        )
    # 같은 반응형 버프가 두 구성요소를 냈다면 라벨이 겹치므로 중복을 제거한다.
    source_labels = tuple(
        dict.fromkeys(c.base.source_label for c in calcs if c.base.source_label)
    )
    return BattleLogEntry(
        target_name=target_id.name,
        kind=BattleLogEntryKind.DAMAGE,
        result=f"대미지 {total_value}",
        roll_display=roll_display,
        value=total_value,
        hp_after=last.hp_after,
        max_hp=last.max_hp,
        source_labels=source_labels,
    )


def _is_live_source(context: "BattlefieldContext", source_id: CharacterId) -> bool:
    # 필드 효과 센티넬과 admin("시스템")은 전장에 없는 부여자다 — characters
    # 조회만으로 가리면 "이미 사망한 공격자"로 오인해 그들이 건 지속 대미지/
    # 회복 항목을 통째로 버린다.
    return (
        source_id in context.characters
        or is_field_effect_holder(source_id)
        or source_id == ADMIN_ID
    )


def build_buff_add_log_entry(
    context: "BattlefieldContext", buff_add: "BuffAddData"
) -> BattleLogEntry:
    """buff_container.add()로 이미 반영된 BuffAddData 하나를 로그 엔트리로
    변환한다. build_log_entries()의 일반 경로와, ON_ACTION 버프 이벤트가
    (calculator.data_by_effect[...].buff_add_data_list를 거치지 않고) 직접
    buff_container.add()를 호출한 뒤 extra_log_entries에 결과를 얹는 경로
    양쪽에서 재사용한다 — 후자는 트리거된 시점의 페이즈(PRE/POST)에 따라
    _process_buff_add()가 항상 호출되지 않을 수 있어, 일반 경로로는 로그를
    보장할 수 없기 때문이다."""
    buff = context.get_buff_instance(
        buff_add.applied_to, buff_add.buff_id, given_by=buff_add.given_by
    )
    label = buff.display_id_label() if buff is not None else buff_add.buff_id
    is_stackable = buff is not None and buff.max_stack
    if is_stackable:
        result = f"[{label}]×{buff_add.stack_value} 부여 → 최종 {buff.stack_count}"
    else:
        duration_text = buff.duration.display_text() if buff is not None else ""
        result = f"[{label}] 부여{duration_text}"
    return BattleLogEntry(
        target_name=buff_add.applied_to.name,
        kind=BattleLogEntryKind.BUFF_ADD,
        result=result,
        buff_id=buff_add.buff_id,
        stack_delta=buff_add.stack_value,
        buff_label=label if is_stackable else None,
        final_stack=buff.stack_count if is_stackable else None,
    )


def _is_deferred_to_post(
    calculator: "CommandPartCalculator",
    effect_data: CalculatorMutableData,
    buff_add: "BuffAddData",
) -> bool:
    """적 선언(PRE) 처리에서 아직 걸리지 않고 정산(POST)으로 미뤄진 부여인지.
    _process_buff_add()/_process_all_buff_add()의 PRE 분기와 같은 기준이다."""
    return (
        calculator.processed_phase == RoundPhaseType.ENEMY_PRE_ACTION
        and effect_data.apply_timing != RoundPhaseType.ENEMY_PRE_ACTION
        and buff_add.add_timing != RoundPhaseType.ENEMY_PRE_ACTION
    )


def _build_deferred_buff_add_log_entry(
    calculator: "CommandPartCalculator", buff_add: "BuffAddData"
) -> BattleLogEntry:
    # 정산 때 사거리 이탈·처치로 빠질 수 있어 확정된 부여처럼 쓰면 안 된다.
    # 대미지가 있는 행동이면 대상이 공격을 피할 때 함께 빠진다.
    has_damage = any(effect.damage_data_list for effect in calculator.data_by_effect)
    condition = "공격 성공 시" if has_damage else "정산 시"
    return BattleLogEntry(
        target_name=buff_add.applied_to.name,
        kind=BattleLogEntryKind.BUFF_ADD,
        result=f"{condition} [{buff_add.buff_id}] 부여",
        buff_id=buff_add.buff_id,
    )


def build_log_entries(calculator: "CommandPartCalculator") -> list[BattleLogEntry]:
    """process() 완료 후 calculator.data_by_effect를 순회해 대상별 로그 엔트리를 만든다.

    로그_전투 시트에 대상 1명당 1행으로 기록하는 것과, 봇 답글 포매터
    (app/bot/battle_reply_text.py)가 플레이어에게 보여줄 텍스트를 조립하는 것
    양쪽에 쓰인다.
    """
    entries: list[BattleLogEntry] = []
    context = calculator.context

    # 대상별로 대미지를 입힌 마지막 effect 인덱스를 미리 계산해 둔다 — 같은
    # 대상에게 여러 effect가 대미지를 입히면 마지막 effect 위치에서 한 번만
    # 합쳐서 내보내기 위함(_build_damage_entry 참고).
    last_damage_effect_index: dict[CharacterId, int] = {}
    for idx, effect_data in enumerate(calculator.data_by_effect):
        for damage_calc in effect_data.damage_data_list:
            if damage_calc.result_value is not None:
                last_damage_effect_index[damage_calc.base.target_id] = idx

    emitted_damage_targets: set[CharacterId] = set()
    for idx, effect_data in enumerate(calculator.data_by_effect):
        # 스택 변화를 대미지/회복보다 먼저 내보낸다 — 실제 계산도 스택
        # 소모/부여 결과를 대미지/회복 값이 참조하는 순서다.
        for remove_calc in effect_data.buff_remove_data_list:
            if not remove_calc.result_value:
                continue
            # 스택이 0이 된 버프는 이미 제거됐으므로 다시 조회할 수 없다 —
            # 차감 시점에 기록해 둔 잔여 스택을 쓴다.
            final_stack = remove_calc.remaining_stack or 0
            removed_data = context.get_buff_data_by_id_or_none(remove_calc.base.buff_id)
            if removed_data is not None and removed_data.max_stack is None:
                # 스택이 없는 버프는 "×1 → 최종 0"이 아니라 그냥 걷힌 것이다.
                remove_result = f"[{remove_calc.base.buff_id}] 소모"
            else:
                remove_result = (
                    f"[{remove_calc.base.buff_id}]×{remove_calc.result_value} 소모"
                    f" → 최종 {final_stack}"
                )
            entries.append(
                BattleLogEntry(
                    target_name=remove_calc.base.applied_to.name,
                    kind=BattleLogEntryKind.BUFF_REMOVE,
                    result=remove_result,
                    buff_id=remove_calc.base.buff_id,
                    stack_delta=remove_calc.result_value,
                )
            )
        for buff_add in effect_data.buff_add_data_list:
            # 게이트에 막혀 실제로는 부여되지 않은 버프의 로그가 남지 않도록
            # _process_buff_add()와 동일한 게이트를 다시 통과시킨다.
            if not calculator._buff_add_gate_passes(buff_add, idx):
                continue
            # 실제 부여와 같이 도발로 옮겨진 대상 기준으로 적어야 한다.
            buff_add = calculator._redirect_applied_to(buff_add)
            if _is_deferred_to_post(calculator, effect_data, buff_add):
                entries.append(_build_deferred_buff_add_log_entry(calculator, buff_add))
                continue
            entries.append(build_buff_add_log_entry(context, buff_add))
        for target_id, message in effect_data.nullified_effect_list:
            entries.append(
                BattleLogEntry(
                    target_name=target_id.name,
                    kind=BattleLogEntryKind.NO_EFFECT,
                    result=message,
                )
            )
        # result_value가 None이면 아직 적용되지 않았거나(PRE 단계의 POST용
        # 대미지 등) 대상 사망으로 건너뛴 항목이라 로그에 남기지 않는다.
        # 뒤쪽 effect가 같은 대상을 더 때릴 예정이면 마지막 effect에서 합쳐 낸다.
        for damage_calc in effect_data.damage_data_list:
            if damage_calc.result_value is None:
                continue
            target_id = damage_calc.base.target_id
            if target_id in emitted_damage_targets:
                continue
            if last_damage_effect_index.get(target_id) != idx:
                continue
            emitted_damage_targets.add(target_id)
            entries.append(_build_damage_entry(calculator, target_id))
        for heal_calc in effect_data.heal_data_list:
            if heal_calc.result_value is None:
                continue
            entries.append(
                BattleLogEntry(
                    target_name=heal_calc.base.target_id.name,
                    kind=BattleLogEntryKind.HEAL,
                    result=f"회복 {heal_calc.result_value}",
                    roll_display=heal_calc.roll_display,
                    value=heal_calc.result_value,
                    hp_after=heal_calc.hp_after,
                    max_hp=heal_calc.max_hp,
                )
            )
        for move_data in effect_data.move_list:
            entries.append(
                BattleLogEntry(
                    target_name=move_data.character_id.name,
                    kind=BattleLogEntryKind.MOVE,
                    result=f"{move_data.to_position}열로 이동",
                )
            )
        for target_id in effect_data.debuff_clear_list:
            entries.append(
                BattleLogEntry(
                    target_name=target_id.name,
                    kind=BattleLogEntryKind.DEBUFF_CLEAR,
                    result="모든 디버프 제거",
                )
            )
        for summon in effect_data.summoned_list:
            summoned = context.characters.get(summon.character_id)
            entries.append(
                BattleLogEntry(
                    target_name=summon.character_id.name,
                    kind=BattleLogEntryKind.SUMMON,
                    result=f"{summon.column}열에 소환",
                    hp_after=summoned.status.curr_hp if summoned else None,
                    max_hp=(
                        summoned.status[CombatStatType.MAX_HP] if summoned else None
                    ),
                )
            )
        for effect_id, removed, turns in effect_data.field_effect_results:
            # 필드 효과는 캐릭터가 아니라 전장에 걸리므로 대상 이름 자리에
            # 효과 이름을 넣는다. 답글 포매터가 kind로 분기해 "대상: 결과"가
            # 아닌 전용 문구로 내보낸다.
            entries.append(
                BattleLogEntry(
                    target_name=effect_id,
                    kind=BattleLogEntryKind.FIELD_EFFECT,
                    result=(
                        FIELD_EFFECT_REMOVED_RESULT
                        if removed
                        else FIELD_EFFECT_ADDED_RESULT
                        + format_field_effect_turns(turns)
                    ),
                )
            )
        entries.extend(effect_data.extra_log_entries)
    return entries
