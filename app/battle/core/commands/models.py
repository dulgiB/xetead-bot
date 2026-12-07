from dataclasses import KW_ONLY, dataclass, field
from enum import Enum
from typing import Literal, Optional

from battle.core.commands.define import RoundPhaseType
from battle.objects.buff.buff_base import BuffAddData, BuffRemoveData
from battle.objects.define import MAX_EFFECT_COUNT, ActionType, BattlefieldColumnIndex
from battle.objects.field_effect.models import FieldEffectOp
from battle.objects.models import (
    BuffUid,
    CharacterId,
    DamageData,
    HealData,
    MoveData,
    SummonData,
    ValueModifierBase,
)


@dataclass(frozen=True)
class CharacterCommand:
    user_id: CharacterId
    parts: list["CommandPart"]
    # 적 선언(PRE) 직전의 시전자 위치. 이동은 PRE에 끝나고 대미지는 POST에
    # 재전개되므로, 경로 광역처럼 출발 열을 읽는 효과가 이미 옮겨 간 위치를
    # 출발 열로 오인하지 않게 PRE가 채워 둔다. None이면 현재 위치다.
    departure_position: Optional[BattlefieldColumnIndex] = None
    # 이 커맨드를 담은 게시물. 합동 스킬이 취소되면 먼저 한 선언에 답글로
    # 코스트 반환을 알린다.
    source_post_id: Optional[str] = None

    @property
    def is_resolution_reexpansion(self) -> bool:
        """에너미 POST 정산의 재전개인지. PRE가 남긴 커맨드만 departure_position을
        가진다. 재전개는 PRE의 이동이 이미 끝난 전장에서 다시 펼친다."""
        return self.departure_position is not None


@dataclass(frozen=True)
class CommandPart:
    type_: ActionType

    _: KW_ONLY
    # 스킬과 아이템은 id = name
    skill_id: Optional[str] = None
    item_id: Optional[str] = None

    # SkillTargetRuleNamedWithColumn처럼 이름과 열을 함께 지정하는 커맨드가
    # 있어 list[A] | list[B]가 아니라 원소별로 섞이는 list[A | B]다.
    targets: list[CharacterId | BattlefieldColumnIndex] = field(default_factory=list)

    # 커맨드 이름 뒤에 "+"를 붙여 선언했는지("[공격+/대상]"). parser.py가 채운다.
    keyword_boost: bool = False


@dataclass(frozen=True)
class CommandPartDataPerEffect:
    move_list: list[MoveData] = field(default_factory=list)
    damage_list: list[DamageData] = field(default_factory=list)
    heal_list: list[HealData] = field(default_factory=list)
    buff_add_list: list[BuffAddData] = field(default_factory=list)
    buff_remove_list: list[BuffRemoveData] = field(default_factory=list)
    # SkillEffectRemoveDebuffs가 디버프를 일괄 제거한 대상 (답글 표시용).
    debuff_clear_list: list[CharacterId] = field(default_factory=list)
    # 이 effect가 전장에 올리거나 걷기를 요청한 필드 효과.
    field_effect_ops: list[FieldEffectOp] = field(default_factory=list)
    # 이 effect가 전장에 새로 들이는 캐릭터. 이동과 같은 시점에 처리한다.
    summon_list: list[SummonData] = field(default_factory=list)
    # 에너미 스킬 전용: None이면 페이즈별 기본값(이동→PRE, 대미지/힐→POST) 사용.
    apply_timing: Optional[
        Literal[RoundPhaseType.ENEMY_PRE_ACTION, RoundPhaseType.ENEMY_POST_ACTION]
    ] = None


@dataclass
class CommandPartData:
    original_part: Optional[CommandPart]

    _: KW_ONLY
    data_per_effect: tuple[Optional[CommandPartDataPerEffect], ...] = field(
        default_factory=lambda: tuple(None for _ in range(MAX_EFFECT_COUNT))
    )

    admin_target_phase: Optional[RoundPhaseType] = None
    admin_buff_remove_list: list[BuffUid] = field(default_factory=list)

    def __post_init__(self):
        assert len(self.data_per_effect) <= MAX_EFFECT_COUNT

        if len(self.data_per_effect) < MAX_EFFECT_COUNT:
            padded_data = [data for data in self.data_per_effect]
            while len(padded_data) != MAX_EFFECT_COUNT:
                padded_data.append(None)
            self.data_per_effect = tuple(padded_data)

    def create_new_except_move(self) -> "CommandPartData":
        new_data_per_effect_list: list[Optional[CommandPartDataPerEffect]] = []

        for data in self.data_per_effect:
            if data is None:
                continue

            if data.apply_timing is not None:
                # apply_timing이 명시된 effect는 process()가 페이즈를 보고
                # 처리 여부를 정하므로 그대로 보존한다.
                new_data_per_effect_list.append(data)
            else:
                new_data_per_effect_list.append(
                    CommandPartDataPerEffect(
                        move_list=[],
                        # 소환도 이동과 같이 PRE에서 이미 끝났다.
                        summon_list=[],
                        damage_list=data.damage_list,
                        heal_list=data.heal_list,
                        buff_add_list=data.buff_add_list,
                        buff_remove_list=data.buff_remove_list,
                        debuff_clear_list=data.debuff_clear_list,
                        field_effect_ops=data.field_effect_ops,
                    )
                )
        return CommandPartData(
            original_part=self.original_part,
            data_per_effect=tuple(new_data_per_effect_list),
        )


@dataclass
class DamageCalculateData:
    base: DamageData
    # BuffGivenDamage 등 공격자 쪽 modifier.
    given_modifiers: list[ValueModifierBase] = field(default_factory=list)
    # BuffReceivedDamage·m_res·희생 방어 등 대상 쪽 modifier.
    received_modifiers: list[ValueModifierBase] = field(default_factory=list)
    result_value: Optional[int] = None
    # 굴림을 포함한 계산식 표기. 로그 기록용.
    roll_display: Optional[str] = None
    # 적용 직후의 HP 스냅샷. 같은 대상이 한 커맨드에서 여러 번 맞을 수 있어,
    # 나중에 context를 다시 조회하면 최종 HP만 보이므로 그 시점 값을 남긴다.
    hp_after: Optional[int] = None
    max_hp: Optional[int] = None


@dataclass
class HealCalculateData:
    base: HealData
    # "받는 회복" 버프는 아직 없어 받는 쪽 그룹은 두지 않는다.
    given_modifiers: list[ValueModifierBase] = field(default_factory=list)
    result_value: Optional[int] = None
    # 굴림을 포함한 계산식 표기. 로그 기록용.
    roll_display: Optional[str] = None
    # DamageCalculateData.hp_after 참고.
    hp_after: Optional[int] = None
    max_hp: Optional[int] = None


@dataclass
class BuffRemoveCalculateData:
    base: BuffRemoveData
    result_value: Optional[int] = None
    # 차감 직후의 잔여 스택 수. 스택이 0이 되면 버프 인스턴스는 그 자리에서
    # 제거되므로(CommandPartCalculator._process_buff_remove), 로그를 만들 때
    # 버프를 다시 조회해서는 "최종 0스택"을 표시할 수 없다 — 차감 시점에
    # 여기 기록해 둔 값을 쓴다.
    remaining_stack: Optional[int] = None


class BattleLogEntryKind(str, Enum):
    DAMAGE = "damage"
    HEAL = "heal"
    MOVE = "move"
    BUFF_ADD = "buff_add"
    BUFF_REMOVE = "buff_remove"
    DEBUFF_CLEAR = "debuff_clear"
    BUFF_CLEAR = "buff_clear"
    FIELD_EFFECT = "field_effect"
    # 합동 스킬의 선언 대기와 불발. 대상이 아니라 선언한 캐릭터 이름이 들어간다.
    JOINT_SKILL = "joint_skill"
    SUMMON = "summon"
    # 방어막/반사 등이 항목 자체를 없앴을 때 "왜 대미지가 안 보이는지"를
    # 답글에 남기기 위한 종류.
    NO_EFFECT = "no_effect"


# FIELD_EFFECT 엔트리의 result. 답글 포매터가 부여/해제를 이 값으로 가른다.
FIELD_EFFECT_ADDED_RESULT = "필드 효과 발생"
FIELD_EFFECT_REMOVED_RESULT = "필드 효과 해제"


@dataclass(frozen=True)
class BattleLogEntry:
    """로그_전투 시트 한 행에 대응하는 정산 결과 (대상 1명당 1개).

    `result`/`roll_display`는 로그_전투 시트 기록용 텍스트로 그대로 유지한다.
    `kind`와 나머지 구조화 필드는 봇 답글 포매터(app/bot/battle_reply_text.py)가
    `entry.result` 문자열을 접두사로 재해석하지 않고 종류별로 바로 분기할 수
    있도록 하기 위한 것이다.
    """

    target_name: str
    kind: BattleLogEntryKind
    result: str
    roll_display: Optional[str] = None
    value: Optional[int] = None  # damage/heal 최종 수치
    buff_id: Optional[str] = None  # buff_add/buff_remove
    stack_delta: Optional[int] = (
        None  # buff_add: 이번에 추가된 스택 / buff_remove: 이번에 소모된 스택
    )
    # 적층형 buff_add 한정. 답글 포매터가 여러 부여를 한 줄로 합칠 때
    # entry.result를 다시 파싱하지 않아도 되도록 구조화해 둔 필드다.
    buff_label: Optional[str] = None
    final_stack: Optional[int] = None
    # DamageCalculateData.hp_after 참고.
    hp_after: Optional[int] = None
    max_hp: Optional[int] = None
    # 반격/반사류처럼 제3자가 대신 가한 대미지의 발생 원인 라벨.
    # 캐릭터 본인의 직접 행동이면 비어 있다.
    source_labels: tuple[str, ...] = ()
    # 이 엔트리의 체력이 전장의 체력이 아니라 "캐릭터" 시트의 체력일 때 True.
    # 결투처럼 임시 체력으로 싸우면서 일부 대가만 시트의 체력에서 빼는 모드가
    # 있어(PracticeBattlefieldContext 참고), 답글에서 두 체력을 구분해 보여줄
    # 수 있어야 한다.
    hp_is_persistent: bool = False


@dataclass(frozen=True)
class CommandPartProcessResult:
    expanded_part: CommandPartData
    log_entries: list[BattleLogEntry] = field(default_factory=list)
    # 도발 등으로 치환된 (원래 대상 → 실제 대상). 답글 헤더에 쓰인다.
    redirect_map: dict[CharacterId, CharacterId] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandProcessResult:
    original_command: CharacterCommand
    part_results: list[CommandPartProcessResult]
