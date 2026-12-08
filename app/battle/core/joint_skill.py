"""합동 스킬: 짝이 된 아군이 같은 라운드에 함께 선언해야 발동하는 스킬.

먼저 선언한 쪽은 코스트만 내고 대기 상태로 남는다(PendingJointSkill). 짝이
같은 라운드에 선언하면 효과가 한 번 발동하며, 시전자는 먼저 선언한 쪽이다 —
버프 부여자·위치·공격력 계수가 그 사람 기준이다. 라운드가 끝날 때까지 짝이
선언하지 않으면 대기는 풀리고 낸 코스트는 돌려주지 않는다.

사거리는 짝이 합류하는 선언에서만 본다. 먼저 선언한 뒤에도 두 사람 모두
같은 라운드 안에서 움직일 수 있어, 효과가 나가는 시점의 위치가 아니면 의미가
없기 때문이다. 실패는 합류하는 쪽이 고칠 수 있는지로 갈린다:

- 합류하는 쪽의 사거리 밖: 합류하는 쪽이 이동을 고치면 성공할 수 있으므로
  평범한 검증 실패다. 대기는 남고 합류하는 쪽은 코스트를 내지 않는다.
- 먼저 선언한 쪽의 사거리 밖, 대상이나 먼저 선언한 쪽이 필드에 없음: 합류하는
  쪽이 무엇을 고쳐도 성공할 수 없으므로 대기를 걷는다(JointSkillFailedError).
  먼저 선언한 쪽의 코스트는 불발과 같이 돌려주지 않고, 사거리 실패면 합류하는
  쪽도 합동 스킬 코스트만 낸다. 두 사람이 함께 선언했으니 대가도 함께 치른다.
  스킬은 쓰지 않은 것으로 남는다.
"""

from dataclasses import dataclass, replace
from collections.abc import Callable
from typing import TYPE_CHECKING, Optional

from battle.core.commands.models import (
    BattleLogEntry,
    BattleLogEntryKind,
    CommandPart,
)
from battle.exceptions import (
    CommandValidationError,
    error_joint_already_declared,
    error_joint_keyword_not_allowed,
    error_joint_partner_not_on_field,
    error_joint_skill_already_used,
    error_joint_skill_locked,
    error_joint_target_mismatch,
    error_joint_target_out_of_range,
    error_target_does_not_exist,
    JointFailReason,
    JointSkillFailedError,
)
from battle.objects.define import BattlefieldColumnIndex, CombatStatType
from battle.objects.models import CharacterId
from battle.objects.skill.models import SkillData
from utils.battle_helpers import is_reachable_between

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext

JointTarget = CharacterId | BattlefieldColumnIndex


@dataclass(frozen=True)
class PendingJointSkill:
    skill_id: str
    declarer: CharacterId
    targets: tuple[JointTarget, ...]
    # 짝의 합류 시점에 실패하면 알릴 먼저 한 선언 게시물.
    source_post_id: Optional[str] = None


def joint_partner_of(
    context: "BattlefieldContext", skill_id: str, user_id: CharacterId
) -> Optional[PendingJointSkill]:
    """user가 이 합동 스킬을 선언하면 짝의 대기에 합류하는지. 합류한다면 그
    대기를, 이번 선언이 먼저 하는 선언이면 None을 돌려준다."""
    pending = context.joint_pending.get(skill_id)
    if pending is None or pending.declarer == user_id:
        return None
    return pending


def validate_joint_part(
    context: "BattlefieldContext",
    user_id: CharacterId,
    part: CommandPart,
    skill: SkillData,
) -> CommandPart:
    """합동 스킬 선언을 검증하고, 짝의 대기에 합류하는 선언이면 대상을 짝이
    지정한 대상으로 채운 파트를 돌려준다."""
    if part.keyword_boost:
        raise CommandValidationError(error_joint_keyword_not_allowed())
    if not skill.joint_unlocked:
        raise CommandValidationError(error_joint_skill_locked(skill.id))
    if skill.id in context.joint_used:
        raise CommandValidationError(error_joint_skill_already_used(skill.id))

    pending = context.joint_pending.get(skill.id)
    if pending is not None and pending.declarer == user_id:
        raise CommandValidationError(error_joint_already_declared(skill.id))

    if pending is not None:
        if part.targets and tuple(part.targets) != pending.targets:
            raise CommandValidationError(error_joint_target_mismatch(skill.id))
        if pending.declarer not in context.characters:
            raise _failed(JointFailReason.DECLARER_GONE, pending, user_id)
        if any(
            isinstance(target, CharacterId) and target not in context.characters
            for target in pending.targets
        ):
            raise _failed(JointFailReason.TARGET_GONE, pending, user_id)
        part = replace(part, targets=list(pending.targets))

    members, missing = context.joint_skill_members(skill)
    if missing:
        raise CommandValidationError(
            error_joint_partner_not_on_field(skill.id, missing)
        )

    for target in part.targets:
        if isinstance(target, CharacterId) and target not in context.characters:
            raise CommandValidationError(error_target_does_not_exist(target))
    return part


def _failed(
    reason: JointFailReason,
    pending: PendingJointSkill,
    partner: CharacterId,
    joint_cost: int = 0,
) -> JointSkillFailedError:
    return JointSkillFailedError(
        reason, pending.skill_id, pending.declarer, partner, joint_cost
    )


def check_joint_range(
    context: "BattlefieldContext",
    pending: PendingJointSkill,
    partner: CharacterId,
    partner_columns: tuple[BattlefieldColumnIndex, ...],
    target_columns_after_moves: Callable[
        [CharacterId], tuple[BattlefieldColumnIndex, ...]
    ],
    joint_cost: int,
) -> None:
    """대상이 두 사람 모두의 사거리 안인지 본다. 먼저 선언한 쪽은 지금 필드
    위치로 본다 — 합류하는 쪽의 커맨드는 실패하면 하나도 처리되지 않으므로,
    그 커맨드의 이동을 반영해 통과시키면 안 된다. 먼저 선언한 쪽을 먼저 보아,
    둘 다 사거리 밖이면 고칠 수 없는 실패로 친다."""
    declarer = context.characters[pending.declarer]
    for target in pending.targets:
        if isinstance(target, CharacterId):
            field_columns = context.find_character_columns(target)
        else:
            field_columns = (target,)
        if not is_reachable_between(
            context.find_character_columns(pending.declarer),
            field_columns,
            declarer.status[CombatStatType.RANGE],
        ):
            raise _failed(
                JointFailReason.OUT_OF_DECLARER_RANGE, pending, partner, joint_cost
            )

    for target in pending.targets:
        moved_columns = (
            target_columns_after_moves(target)
            if isinstance(target, CharacterId)
            else (target,)
        )
        if not is_reachable_between(
            partner_columns,
            moved_columns,
            context.characters[partner].status[CombatStatType.RANGE],
        ):
            raise CommandValidationError(
                error_joint_target_out_of_range(pending.skill_id, partner)
            )


def settle_joint_failure(
    context: "BattlefieldContext", error: JointSkillFailedError
) -> None:
    """대기를 걷고, 사거리 실패면 합류하는 쪽에게 합동 스킬 코스트를 물린 뒤
    답글에 쓸 잔여 코스트를 채운다. 같은 커맨드의 다른 파트는 처리되지 않으므로
    그 코스트는 내지 않는다."""
    pending = context.joint_pending.pop(error.skill_id, None)
    if pending is not None:
        error.declarer_post_id = pending.source_post_id
    partner = context.characters[error.partner]
    if error.charges_partner:
        partner.status.remaining_cost -= error.joint_cost
    error.partner_remaining_cost = partner.status.remaining_cost
    declarer = context.characters.get(error.declarer)
    if declarer is not None:
        error.declarer_remaining_cost = declarer.status.remaining_cost


def joint_waiting_entry(skill_id: str, user_id: CharacterId) -> BattleLogEntry:
    return BattleLogEntry(
        target_name=user_id.name,
        kind=BattleLogEntryKind.JOINT_SKILL,
        result=f"합동 스킬 「{skill_id}」 선언 — 짝의 선언을 기다립니다",
    )


def joint_fired_entry(
    skill_id: str, user_id: CharacterId, pending: PendingJointSkill
) -> BattleLogEntry:
    return BattleLogEntry(
        target_name=user_id.name,
        kind=BattleLogEntryKind.JOINT_SKILL,
        result=f"합동 스킬 「{skill_id}」 발동 — 시전자 {pending.declarer.name}",
    )


def joint_expired_entry(pending: PendingJointSkill) -> BattleLogEntry:
    return BattleLogEntry(
        target_name=pending.declarer.name,
        kind=BattleLogEntryKind.JOINT_SKILL,
        result=f"합동 스킬 「{pending.skill_id}」 불발 — 짝이 선언하지 않았습니다",
    )


def dump_joint_state(context: "BattlefieldContext") -> dict:
    """재기동 복원용 합동 스킬 상태. 어느 시트에도 진실 공급원이 없다."""
    return {
        "used": sorted(context.joint_used),
        "pending": [
            {
                "skill_id": pending.skill_id,
                "declarer": pending.declarer.name,
                "targets": [
                    {"name": target.name}
                    if isinstance(target, CharacterId)
                    else {"column": target.value}
                    for target in pending.targets
                ],
                "source_post_id": pending.source_post_id,
            }
            for pending in context.joint_pending.values()
        ],
    }


def load_joint_state(context: "BattlefieldContext", data: dict) -> None:
    context.joint_used = set(data.get("used", []) or [])
    context.joint_pending = {}
    for entry in data.get("pending", []) or []:
        targets: list[JointTarget] = [
            CharacterId(target["name"])
            if "name" in target
            else BattlefieldColumnIndex(int(target["column"]))
            for target in entry.get("targets", [])
        ]
        source_post_id = entry.get("source_post_id")
        pending = PendingJointSkill(
            str(entry["skill_id"]),
            CharacterId(str(entry["declarer"])),
            tuple(targets),
            source_post_id=None if source_post_id is None else str(source_post_id),
        )
        context.joint_pending[pending.skill_id] = pending
