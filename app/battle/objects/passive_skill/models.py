import importlib
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from battle.objects.buff.buff_events import BuffEvent
from battle.objects.buff.models import PassiveBuffData
from battle.objects.define import (
    MAX_PASSIVE_EFFECT_COUNT,
    BuffApplyTiming,
    FactionType,
)
from battle.objects.models import BuffUid, CharacterId
from battle.objects.skill.models import SkillEffectBase, parse_skill_effect
from utils.spreadsheet_row import SpreadsheetRow

# buff_mod_event 추출용 임시 인스턴스는 create_event()만 호출하고 버려지므로
# 실제 캐릭터가 필요 없다 — 데이터 로드 시점엔 전투 참가자도 아직 없다.
_TEMPLATE_CHARACTER_ID = CharacterId("__buff_mod_template__")


class PassiveSkillTrigger(str, Enum):
    BATTLE_START = "전투 시작"
    ROUND_START = "라운드 시작"
    ROUND_END = "라운드 종료"
    ON_ACTION = "행동 시"
    ON_ENEMY_MOVE = "적 이동 시"
    ENEMY_POST_ACTION = "적 후행 시"
    ALLY_DAMAGED = "아군 피격 시"
    ALLY_IN_RANGE_DAMAGED = "사거리 내 아군 피격 시"


class PassiveSkillTargetType(str, Enum):
    SELF = "자신"
    SAME_COLUMN_ALLIES = "같은 열 아군"
    SELF_AND_SAME_COLUMN_ALLIES = "자신을 포함한 같은 열 아군"
    SELF_AND_ADJACENT_COLUMN_ALLIES = "자신을 포함한 좌우 1열 아군"
    ALL_ALLIES = "전체 아군"
    ATTACKER_OR_TARGET = "공격자 또는 대상"
    LOWEST_HP_ALLY = "체력 최저 아군"

    # 필드 효과 전용. 위의 값들이 홀더를 기준으로 상대적인 범위를 잡는 것과
    # 달리, 이 넷은 홀더를 보지 않는다 — 필드 효과는 캐릭터가 아니라 전장에
    # 붙으므로 기준이 될 홀더가 없다. 앞의 셋은 진영을 절대 기준으로 지정하며,
    # 그래서 보스가 자기 진영을 강화하는 필드 효과는 FIELD_ENEMY_SIDE다.
    FIELD_ALLY_SIDE = "필드 아군 진영"
    FIELD_ENEMY_SIDE = "필드 적군 진영"
    FIELD_ALL = "필드 전원"
    # 반응형 트리거(이동 시·피격 시 등)에서 그 사건을 일으킨 당사자만 대상으로
    # 삼는다. 진영을 가리지 않으므로 양쪽 진영의 사건에 모두 반응한다.
    FIELD_SUBJECT = "필드 사건 당사자"


# 홀더 없이 해석되는 대상 범위. 필드 효과에 쓸 수 있는 값이자, 캐릭터
# 패시브에는 쓰면 안 되는 값이기도 하다(홀더 진영이 무시되므로).
FIELD_SCOPE_TARGET_TYPES: frozenset[PassiveSkillTargetType] = frozenset(
    {
        PassiveSkillTargetType.FIELD_ALLY_SIDE,
        PassiveSkillTargetType.FIELD_ENEMY_SIDE,
        PassiveSkillTargetType.FIELD_ALL,
        PassiveSkillTargetType.FIELD_SUBJECT,
    }
)

# 필드 범위 → 그 범위가 가리키는 진영. None이면 진영을 가리지 않는다.
# 대상을 고르는 데도, 반응형 트리거에서 "누구의 사건에 반응하는가"를 가리는
# 데도 같은 표를 쓴다 — 둘이 갈리면 "아군 진영 효과인데 적의 이동에 반응"
# 같은 상태가 생긴다.
FIELD_SCOPE_FACTIONS: dict[PassiveSkillTargetType, Optional[FactionType]] = {
    PassiveSkillTargetType.FIELD_ALLY_SIDE: FactionType.ALLY,
    PassiveSkillTargetType.FIELD_ENEMY_SIDE: FactionType.ENEMY,
    PassiveSkillTargetType.FIELD_ALL: None,
    PassiveSkillTargetType.FIELD_SUBJECT: None,
}


def field_scope_includes(
    target_type: PassiveSkillTargetType, faction: FactionType
) -> bool:
    """필드 범위가 그 진영을 포함하는지. 필드 범위가 아닌 값은 항상 False."""
    if target_type not in FIELD_SCOPE_TARGET_TYPES:
        return False
    wanted = FIELD_SCOPE_FACTIONS[target_type]
    return wanted is None or wanted == faction


@dataclass(frozen=True)
class PassiveSkillData:
    id: str
    trigger: PassiveSkillTrigger
    target_type: PassiveSkillTargetType
    effects: list[SkillEffectBase]
    description: str
    # 버프 모디파이어 경로. effects와 동시에 채워질 수 있다(상호 배타적이지 않음).
    buff_mod_event: Optional[BuffEvent] = None
    # buff_mod_event를 만든 버프 클래스의 타이밍. 반응형이면 trigger 대신 이
    # 타이밍으로 등록한다(PassiveSkillWrapperBuff.timing) — 그래야 한 패시브가
    # trigger로는 효과(effects)를, 버프 모디파이어로는 다른 사건을 받을 수 있다.
    buff_mod_timing: Optional[BuffApplyTiming] = None

    @property
    def is_field_effect(self) -> bool:
        """이 행이 캐릭터 패시브가 아니라 필드 효과인지. "스킬_패시브" 시트
        하나를 둘이 함께 쓰므로 target_type이 구분자 역할을 한다."""
        return self.target_type in FIELD_SCOPE_TARGET_TYPES

    @classmethod
    def from_dict(
        cls, data: SpreadsheetRow, passive_buff_dict: dict[str, PassiveBuffData]
    ) -> "PassiveSkillData":
        buff_mod_event: Optional[BuffEvent] = None
        buff_mod_timing: Optional[BuffApplyTiming] = None
        top_buff_id_raw = data.get("buff_id") or None
        top_buff_id = str(top_buff_id_raw) if top_buff_id_raw is not None else None
        if top_buff_id:
            passive_buff_data = passive_buff_dict[top_buff_id]
            buff_module = importlib.import_module("battle.objects.buff.buffs")
            buff_class = getattr(buff_module, passive_buff_data.buff_class_name)
            template = buff_class._create_bare(
                id_=passive_buff_data.id,
                uid=BuffUid(
                    _TEMPLATE_CHARACTER_ID,
                    _TEMPLATE_CHARACTER_ID,
                    passive_buff_data.buff_class_name,
                ),
                given_by=_TEMPLATE_CHARACTER_ID,
                applied_to=_TEMPLATE_CHARACTER_ID,
                value=passive_buff_data.value,
                value_type=passive_buff_data.value_type,
                value_2=passive_buff_data.value_2,
                condition=passive_buff_data.condition,
                reference_buff_id=passive_buff_data.reference_buff_id,
            )
            buff_mod_event = template.create_event()
            buff_mod_timing = template.timing

        effects: list[SkillEffectBase] = []
        for i in range(MAX_PASSIVE_EFFECT_COUNT):
            effect = parse_skill_effect(data, i)
            if effect is not None:
                effects.append(effect)

        return cls(
            id=str(data["id"]),
            trigger=PassiveSkillTrigger(data["trigger"]),
            target_type=PassiveSkillTargetType(data["target_type"]),
            effects=effects,
            buff_mod_event=buff_mod_event,
            buff_mod_timing=buff_mod_timing,
            description=str(data.get("description", "")),
        )


def field_effect_config_error(data: PassiveSkillData) -> Optional[str]:
    """ "스킬_패시브" 시트 한 행의 필드 효과 설정 중 조용히 어긋나는 조합을
    찾아 경고 문구를 만든다. 문제가 없으면 None.

    "스킬_패시브" 시트 하나를 캐릭터 패시브와 필드 효과가 함께 쓰므로, 한쪽
    전용 값이 다른 쪽에 들어가도 로드는 성공한다. 그 어긋남은 전투 중에야
    드러나고, 그때는 아무 일도 일어나지 않거나(대상이 안 잡힘) 커맨드가
    죽는 형태라 원인을 짚기 어렵다.
    """
    if not data.is_field_effect:
        return None

    holder_dependent = [
        type(effect).__name__
        for effect in data.effects
        if effect.requires_holder_character
    ]
    if holder_dependent:
        return (
            f"필드 효과 '{data.id}'의 효과 {', '.join(holder_dependent)}은(는)"
            " 시전자가 필드에 있어야 동작합니다. 필드 효과에는 시전자가 없으므로"
            " 대미지는 커맨드를 실패시키고 회복은 조용히 사라집니다."
        )

    if data.buff_mod_event is not None:
        return (
            f"필드 효과 '{data.id}'의 buff_id는 적용되지 않습니다 — 버프"
            " 모디파이어는 보유자에게만 걸리는데 필드 효과의 보유자는 필드에"
            " 없는 자리이기 때문입니다. effect_N으로 실제 버프를 부여하세요."
        )

    return None


def character_passive_config_error(data: PassiveSkillData) -> Optional[str]:
    """캐릭터/에너미의 passive_skill_id가 필드 효과 행을 가리킬 때의 경고."""
    if not data.is_field_effect:
        return None
    return (
        f"패시브 '{data.id}'는 필드 범위 대상({data.target_type.value})이라"
        " 캐릭터 패시브로 쓸 수 없습니다 — 보유자의 진영과 무관하게 대상이"
        " 정해집니다. [필드효과] 커맨드나 스킬로 거세요."
    )
