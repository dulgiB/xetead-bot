from enum import Enum
from typing import Optional

from battle.objects.define import (
    CHARACTER_PER_COLUMN,
    BattlefieldColumnIndex,
)
from battle.objects.models import CharacterId


class CommandValidationError(Exception):
    pass


class JointFailReason(Enum):
    OUT_OF_DECLARER_RANGE = "out_of_declarer_range"
    TARGET_GONE = "target_gone"
    DECLARER_GONE = "declarer_gone"


class JointSkillFailedError(CommandValidationError):
    """짝이 합류하는 선언에서, 합류하는 쪽이 커맨드를 고쳐도 성공할 수 없는
    이유로 합동 스킬이 실패했다. 잡는 쪽(process_ally_command)이 대기를 걷고,
    사거리 실패면 합류하는 쪽에게 합동 스킬 코스트만 차감한 뒤 잔여 코스트를
    채운다. 먼저 선언한 쪽이 낸 코스트는 돌려주지 않는다."""

    def __init__(
        self,
        reason: JointFailReason,
        skill_id: str,
        declarer: CharacterId,
        partner: CharacterId,
        joint_cost: int,
    ):
        super().__init__()
        self.reason = reason
        self.skill_id = skill_id
        self.declarer = declarer
        self.partner = partner
        self.joint_cost = joint_cost
        self.partner_remaining_cost = 0
        self.declarer_remaining_cost: Optional[int] = None
        self.declarer_post_id: Optional[str] = None

    @property
    def charges_partner(self) -> bool:
        return self.reason is JointFailReason.OUT_OF_DECLARER_RANGE

    def _cause(self) -> str:
        if self.reason is JointFailReason.OUT_OF_DECLARER_RANGE:
            return f"합동 스킬 【{self.skill_id}】의 대상이 {self.declarer.name}의 사거리 밖에 있어"
        if self.reason is JointFailReason.TARGET_GONE:
            return f"합동 스킬 【{self.skill_id}】의 대상이 필드에 없어"
        return f"합동 스킬 【{self.skill_id}】을(를) 먼저 선언한 {self.declarer.name}이(가) 필드에 없어"

    def __str__(self) -> str:
        refund = (
            "합동 스킬 소모분을 제외한 코스트가 반환됩니다."
            if self.charges_partner
            else "코스트가 모두 반환됩니다."
        )
        return (
            f"{self._cause()} 스킬 사용이 실패했습니다. {refund}"
            f" (잔여 코스트: {self.partner_remaining_cost})"
        )

    def declarer_notice(self) -> Optional[str]:
        if self.declarer_remaining_cost is None:
            return None
        return (
            f"{self.partner.name}의 선언 시점에 {self._cause()} 스킬 사용이"
            " 실패했습니다. 소모한 코스트는 반환되지 않습니다."
            f" (잔여 코스트: {self.declarer_remaining_cost})"
        )


def error_too_many_characters(pos: BattlefieldColumnIndex) -> str:
    return f"지정한 위치({pos})에 이미 {CHARACTER_PER_COLUMN}명이 위치하고 있어 이동할 수 없습니다."


def error_span_out_of_board(pos: BattlefieldColumnIndex, span: int) -> str:
    """지정하는 위치는 언제나 가장 왼쪽 열이므로, 왼쪽 끝이 아니라 span이
    문제라는 것을 문구에 드러낸다."""
    return (
        f"{span}개 열을 차지하는 대상은 지정한 위치({pos})에서 필드 밖으로 "
        f"벗어나 배치할 수 없습니다."
    )


def error_target_does_not_exist(target_id: CharacterId) -> str:
    return f"지정한 대상({target_id.name})을 찾을 수 없습니다."


def error_attack_position_too_far(pos: BattlefieldColumnIndex) -> str:
    return f"지정한 위치({pos})가 공격 가능 범위를 벗어나 공격할 수 없습니다."


def error_invalid_move_destination(pos: BattlefieldColumnIndex) -> str:
    return f"지정한 위치({pos})는 이동 가능한 위치가 아닙니다."


def error_column_not_occupied_by_target(
    target_id: CharacterId, pos: BattlefieldColumnIndex
) -> str:
    return (
        f"지정한 위치({pos})는 대상({target_id.name})이 차지한 열이 아닙니다."
        " 대상이 걸친 열 중 하나를 지정해 주세요."
    )


def error_skill_not_registered(skill_name: str) -> str:
    return f"지정한 스킬({skill_name})이 등록되어 있지 않아 사용할 수 없습니다."


def error_no_remaining_cost(needed_cost: int, remaining_cost: int) -> str:
    return f"코스트가 부족하여 사용할 수 없습니다. (필요 코스트: {needed_cost}, 잔여 코스트: {remaining_cost})"


def error_too_many_targets(skill_id: str, max_count: int, actual_count: int) -> str:
    return f"스킬({skill_id})의 최대 대상 수({max_count})를 초과하였습니다. (지정한 대상 수: {actual_count})"


def error_invalid_command_format() -> str:
    return "커맨드가 잘못되었습니다. 형식을 다시 확인해 주세요."


def error_column_target_required() -> str:
    return (
        "이 스킬은 대상으로 열을 지정해야 합니다."
        " 캐릭터 이름 대신 '3' 또는 '3열' 형식으로 입력해 주세요."
    )


def error_distinct_columns_required(count: int) -> str:
    return f"이 스킬은 서로 다른 열 {count}개를 지정해야 합니다."


def error_character_target_required() -> str:
    return (
        "이 스킬은 대상으로 캐릭터를 지정해야 합니다."
        " 열 번호 대신 캐릭터 이름을 입력해 주세요."
    )


def error_self_target_not_allowed() -> str:
    return "이 스킬은 자신을 대상으로 지정할 수 없습니다."


def error_item_does_not_exist(item_id: str) -> str:
    return f"지정한 아이템({item_id})이 등록되어 있지 않아 사용할 수 없습니다."


def error_no_item_in_inventory(item_id: str) -> str:
    return f"지정한 아이템({item_id})을 보유하고 있지 않아 사용할 수 없습니다."


def error_item_not_usable_here() -> str:
    return "이 전투에서는 아이템을 사용할 수 없습니다."


def error_item_has_no_effect() -> str:
    return "사용할 수 없는 아이템입니다."


def error_item_not_usable_in_battle() -> str:
    return "전투 중에는 사용할 수 없는 아이템입니다."


def error_skill_or_item_not_registered() -> str:
    return "등록된 스킬도 아이템도 아닙니다."


def error_character_already_defeated(char_id: CharacterId) -> str:
    return f"'{char_id.name}'은(는) 이미 전투불능(체력 0) 상태이므로 필드에 배치할 수 없습니다."


def error_character_already_on_field(char_id: CharacterId) -> str:
    return f"'{char_id.name}'은(는) 이미 필드에 배치되어 있습니다."


def error_summon_target_required() -> str:
    return (
        "소환은 열 1개와 소환할 에너미 1명을 함께 지정해야 합니다. (예시: 3열/에너미)"
    )


def error_summon_target_not_found(char_id: CharacterId) -> str:
    return f"소환할 에너미({char_id.name})를 찾을 수 없습니다."


def error_summon_column_full(pos: BattlefieldColumnIndex) -> str:
    return f"지정한 위치({pos})에 이미 {CHARACTER_PER_COLUMN}명이 위치하고 있어 소환할 수 없습니다."


def error_character_is_defeated() -> str:
    return "체력이 0인 캐릭터는 행동할 수 없습니다."


def error_keyword_not_available_here() -> str:
    return "이 전투에서는 키워드 보정을 사용할 수 없습니다."


def error_keyword_requires_revival(required_count: int) -> str:
    return (
        f"키워드 보정은 부활 횟수가 {required_count}회 이상인 캐릭터만"
        " 사용할 수 있습니다."
    )


def error_keyword_already_used() -> str:
    return "키워드 보정은 오늘 이미 사용했습니다."


def error_keyword_only_once_per_command() -> str:
    return "키워드 보정은 한 커맨드에 하나의 행동에만 붙일 수 있습니다."


def error_keyword_unsupported_command() -> str:
    return "키워드 보정은 공격 또는 스킬 커맨드에만 붙일 수 있습니다."


def error_keyword_skill_without_damage(skill_id: str) -> str:
    return (
        f"지정한 스킬({skill_id})은 키워드 보정을 받을 대미지가 없고 보정 효과도"
        " 설정되어 있지 않아 적용할 수 없습니다."
    )


def error_keyword_not_enough_hp(hp_cost: int, curr_hp: Optional[int]) -> str:
    """체력을 가리는 캐릭터는 curr_hp를 None으로 넘겨 현재 체력을 빼고 알린다."""
    message = f"키워드 보정은 체력 {hp_cost}을 소모하므로 체력이 그보다 많아야 합니다."
    if curr_hp is None:
        return message
    return f"{message} (현재 체력: {curr_hp})"


def error_move_hp_cost_not_enough_hp(hp_cost: int, curr_hp: Optional[int]) -> str:
    message = f"이 커맨드는 체력 {hp_cost}을 소모하므로 체력이 그보다 많아야 합니다."
    if curr_hp is None:
        return message
    return f"{message} (현재 체력: {curr_hp})"


def error_field_effect_not_found(effect_id: str) -> str:
    return f"지정한 필드 효과({effect_id})가 '스킬_패시브' 시트에 없습니다."


def error_not_a_field_effect(effect_id: str, target_type: str) -> str:
    return (
        f"지정한 패시브({effect_id})는 필드 효과가 아닙니다. (대상 범위: {target_type})"
    )


def error_field_effects_not_available_here() -> str:
    return "이 전투에서는 필드 효과를 사용할 수 없습니다."


def error_joint_skill_locked(skill_id: str) -> str:
    return f"합동 스킬({skill_id})은 아직 해금되지 않았습니다."


def error_joint_skill_already_used(skill_id: str) -> str:
    return f"합동 스킬({skill_id})은 이번 전투에서 이미 사용했습니다."


def error_joint_partner_not_on_field(skill_id: str, names: list[str]) -> str:
    return f"합동 스킬({skill_id})의 짝({', '.join(names)})이 필드에 없습니다."


def error_joint_already_declared(skill_id: str) -> str:
    return f"합동 스킬({skill_id})은 이미 선언했습니다. 짝의 선언을 기다리는 중입니다."


def error_joint_target_mismatch(skill_id: str) -> str:
    return (
        f"합동 스킬({skill_id})의 대상은 먼저 선언한 짝과 같아야 합니다."
        " 대상을 생략하면 짝이 지정한 대상을 그대로 씁니다."
    )


def error_joint_target_out_of_range(skill_id: str, member: CharacterId) -> str:
    return (
        f"합동 스킬 【{skill_id}】의 대상이 {member.name}의 사거리 밖에 있습니다."
        " 위치를 정정해 다시 선언해 주세요."
    )


def error_joint_keyword_not_allowed() -> str:
    return "합동 스킬에는 키워드 보정을 쓸 수 없습니다."
