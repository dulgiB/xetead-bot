"""봇 재기동(크래시/재배포) 시 "필드" 시트에서 ended_at이 비어 있는 전투를
찾아 BotState에 재구성한다.

메모리에만 존재하던 BotState.session/practices는 프로세스가
재시작되면 통째로 사라진다 — 이 모듈은 그 상태를 최대한 되살리되, 다음은
복원 대상이 아니다:

- 스킬 사용 이력, 인벤토리 소비 내역: 캐릭터 시트의 최신 상태를 그대로
  신뢰한다(요구사항: 재기동 시점의 값 우선).
- 적이 PRE_ACTION에 선언했지만 아직 POST_ACTION에서 정산되지 않은 커맨드:
  RoundManager 인스턴스에만 존재했던 정보라 애초에 스냅샷 대상이 아니다.
  크래시가 정확히 이 구간에서 나면 적이 다시 선언해야 한다.

버프/디버프는 캐릭터 스냅샷의 "buffs"에 남은 턴/횟수·스택까지 담겨 복원된다
(_restore_buffs). 어느 시트에도 진실 공급원이 없는 상태라, 남기지 않으면
재기동 때마다 통째로 사라지기 때문이다.
"""

import logging
from typing import TYPE_CHECKING, Optional

from battle.core.battlefield_context import BattlefieldContext
from battle.core.commands.define import RoundPhaseType
from battle.core.joint_skill import load_joint_state
from battle.exceptions import CommandValidationError
from battle.objects.define import BattlefieldColumnIndex, FactionType
from battle.objects.field_effect.models import FieldEffectSource
from battle.objects.models import CharacterId
from battle.practice.context import PracticeBattlefieldContext
from battle.practice.define import PracticeBattleMode, PracticeRoundPhase, SideType
from battle.practice.round_manager import PracticeRoundManager

from bot.log_sheets import FieldBattleType, FieldRow, load_open_battle_rows
from bot.noncombat_state import InvestigationSession
from bot.practice_state import PracticeBattleState
from bot.thread_index import normalize_post_id
from bot.session import ATTACK_DICE_COUNT, BattleSession

if TYPE_CHECKING:
    from bot.main import BotState

logger = logging.getLogger(__name__)


def restore_all(
    state: "BotState",
    buff_dict: dict,
    skill_dict: dict,
    passive_skill_dict: dict,
    item_dict: dict,
    inventory,
) -> list[str]:
    """ "필드" 시트에서 미종료 전투를 찾아 state에 복원하고, 복원된 전투를
    사람이 읽을 수 있는 한 줄 요약 리스트로 반환한다(admin DM 알림용).
    시트 자체를 못 읽거나 열린 전투가 없으면 빈 리스트를 반환한다."""
    try:
        rows = load_open_battle_rows(state.spreadsheet)
    except Exception:
        logger.exception("'필드' 시트에서 복원 대상 조회 실패")
        return []

    summaries: list[str] = []
    for row in rows:
        try:
            if row.battle_type == FieldBattleType.MAIN:
                summary = _restore_main_battle(
                    state,
                    row,
                    buff_dict,
                    skill_dict,
                    passive_skill_dict,
                    item_dict,
                    inventory,
                )
            elif row.battle_type == FieldBattleType.INVESTIGATION_QUEST:
                summary = _restore_investigation_session(state, row)
            else:
                summary = _restore_practice_battle(
                    state, row, buff_dict, skill_dict, passive_skill_dict, item_dict
                )
        except Exception:
            logger.exception(
                "전투 복원 실패: field_id=%s battle_type=%s",
                row.field_id,
                row.battle_type.value,
            )
            continue
        if summary is not None:
            summaries.append(summary)
    return summaries


def _restore_characters_full(
    session: "BattleSession", state: "BotState", characters: list[dict]
) -> int:
    """본 전투 캐릭터 스냅샷을 순서대로 재배치한다. 시트에서 이름을 못
    찾으면 건너뛰고, 시트 상 이미 사망 처리된 캐릭터는
    add_character()가 거부하므로 그 역시 건너뛴다(라운드 종료 시 필드에서
    자동 제거된 캐릭터를 되살리지 않는다).
    반환값: 실제로 복원된 캐릭터 수."""
    restored = 0
    for entry in characters:
        name = entry.get("name", "")
        data = state.name_dict.get(name)
        if data is None:
            logger.warning(
                "'%s'을(를) 캐릭터/에너미 시트에서 찾을 수 없어 복원에서 "
                "건너뜁니다(시트에서 삭제된 캐릭터일 수 있습니다)",
                name,
            )
            continue
        try:
            faction = FactionType(entry["faction"])
            column = BattlefieldColumnIndex.from_str(str(entry["position"]))
            session.add_character(data, faction, column)
        except (CommandValidationError, ValueError, KeyError) as e:
            logger.warning("'%s' 복원 실패, 건너뜁니다: %s", name, e)
            continue
        char = session.context.characters.get(CharacterId(data.name))
        if char is not None and "remaining_cost" in entry:
            char.status.remaining_cost = entry["remaining_cost"]
        restored += 1
    return restored


def _restore_field_effects(session: "BattleSession", row: FieldRow) -> None:
    """전장에 걸려 있던 필드 효과를 "필드" 시트 meta_json에서 되살린다.

    필드 효과는 어느 시트에도 진실 공급원이 없어, 복원하지 않으면 봇
    재기동만으로 조용히 사라진다. 일시 효과는 남은 턴까지 이어받는다. 한
    항목이 잘못돼도(시트에서 지워진 id 등) 복원 전체를 막지 않는다.
    """
    for entry in row.meta.get("field_effects", []) or []:
        effect_id = str(entry.get("id", "") or "")
        if not effect_id:
            continue
        try:
            source = FieldEffectSource(entry.get("source", FieldEffectSource.ADMIN))
        except ValueError:
            source = FieldEffectSource.ADMIN
        turns_raw = entry.get("remaining_turns")
        try:
            session.context.add_field_effect(
                effect_id,
                source,
                str(entry.get("source_detail", "") or ""),
                turns=int(turns_raw) if turns_raw is not None else None,
            )
        except CommandValidationError as e:
            logger.warning("필드 효과 '%s' 복원 실패, 건너뜁니다: %s", effect_id, e)


def _restore_move_records(context: "BattlefieldContext", row: FieldRow) -> None:
    """이번 라운드에 이동한/이동을 선언한 캐릭터 기록을 되살린다.

    라운드 종료 때 이 기록을 읽는 효과(이동하지 않은 캐릭터에게 대미지 등)가
    있어, 라운드 도중 재기동으로 기록이 비면 이미 움직인 캐릭터가 대가를
    치르거나 이동을 선언한 캐릭터가 빠진다."""
    context.moved_this_round = {
        CharacterId(str(name)) for name in row.meta.get("moved_this_round") or []
    }
    context.move_declared_this_round = {
        CharacterId(str(name))
        for name in row.meta.get("move_declared_this_round") or []
    }


def _restore_buffs(context: "BattlefieldContext", characters: list[dict]) -> int:
    """캐릭터 스냅샷에 담긴 버프를 되살리고, 되살린 개수를 반환한다.

    **반드시 on_battle_start() 뒤에 불러야 한다.** 앞에 두면 "전투 시작"
    트리거가 같은 버프를 다시 걸면서 지속시간을 시트 값으로 리셋해, 남은 턴이
    스냅샷보다 늘어난다.

    한 항목이 깨졌다고 전투 복원을 포기하지는 않는다 — 그 버프만 빠지는 편이
    전투가 통째로 사라지는 것보다 낫다. "버프" 시트에서 사라진 id, 필드에 없는
    대상도 같은 이유로 건너뛴다.
    """
    restored = 0
    for entry in characters:
        applied_to = CharacterId(entry.get("name", ""))
        if applied_to not in context.characters:
            continue
        for raw in entry.get("buffs") or []:
            try:
                given_by = CharacterId(raw.get("given_by") or applied_to.name)
                if "charm" in raw:
                    if not context.charm_auras.restore_buff(
                        given_by, raw["charm"], applied_to, raw.get("turns")
                    ):
                        logger.warning(
                            "등록되지 않은 부적(%s[%s])이라 복원에서 건너뜁니다: %s",
                            raw["charm"],
                            given_by.name,
                            applied_to.name,
                        )
                        continue
                    restored += 1
                    continue
                buff_id = raw["id"]
                if context.get_buff_data_by_id_or_none(buff_id) is None:
                    logger.warning(
                        "'버프' 시트에 없는 id(%s)라 복원에서 건너뜁니다: %s",
                        buff_id,
                        applied_to.name,
                    )
                    continue
                context.buff_container.restore(
                    buff_id=buff_id,
                    given_by=given_by,
                    applied_to=applied_to,
                    stack_count=raw.get("stack", 1),
                    remaining_turns=raw.get("turns"),
                    remaining_count=raw.get("count"),
                    value_override=raw.get("value"),
                    applied_at=raw.get("seq"),
                )
            except Exception:
                logger.exception(
                    "버프 복원 실패, 건너뜁니다: %s %r", applied_to.name, raw
                )
                continue
            restored += 1
    return restored


def _restore_main_battle(
    state: "BotState",
    row: FieldRow,
    buff_dict: dict,
    skill_dict: dict,
    passive_skill_dict: dict,
    item_dict: dict,
    inventory,
) -> Optional[str]:
    try:
        phase = RoundPhaseType(row.phase)
    except ValueError:
        logger.warning(
            "본 전투 복원 실패: 알 수 없는 phase=%s (field_id=%s)",
            row.phase,
            row.field_id,
        )
        return None

    session = BattleSession(
        buff_dict, skill_dict, passive_skill_dict, item_dict, inventory
    )
    session.context.summon_roster_source = lambda: state.name_dict
    restored = _restore_characters_full(session, state, row.characters)
    if restored == 0:
        logger.warning(
            "본 전투 복원 실패: 복원 가능한 캐릭터가 없습니다 (field_id=%s)",
            row.field_id,
        )
        return None

    # 캐릭터 배치 뒤, on_battle_start() 전에 되살린다 — 뒤로 미루면 "전투
    # 시작" 트리거 필드 효과가 이번 복원에서 발동하지 못한다.
    _restore_field_effects(session, row)
    load_joint_state(session.context, row.meta.get("joint_skills", {}) or {})

    session.context.on_battle_start()
    _restore_buffs(session.context, row.characters)
    session.restore_progress(row.round_n, phase)
    _restore_move_records(session.context, row)
    session.name = row.meta.get("name")

    state.session = session
    state.preparation_status_id = int(row.field_id)
    state.active_phase_post_id = normalize_post_id(row.meta.get("active_phase_post_id"))

    name_label = session.name or "(이름 없음)"
    return (
        f"본전투 「{name_label}」 {row.round_n}라운드 {phase.value} — "
        f"캐릭터 {restored}명 복원 (field_id={row.field_id})"
    )


_PRACTICE_MODE_BY_FIELD_TYPE: dict[FieldBattleType, PracticeBattleMode] = {
    FieldBattleType.PRACTICE: PracticeBattleMode.PRACTICE,
    FieldBattleType.INVESTIGATION: PracticeBattleMode.INVESTIGATION,
    FieldBattleType.DUEL: PracticeBattleMode.DUEL,
}


def _maybe_side(value: object) -> Optional[SideType]:
    """필드 시트 meta에 저장된 진영 문자열을 SideType으로 되돌린다. 알 수 없는
    값이면 None (그 항목만 버리고 나머지는 그대로 복원한다)."""
    try:
        return SideType(value)
    except ValueError:
        return None


def _parse_declared_positions(
    raw: dict,
) -> dict[str, tuple[SideType, BattlefieldColumnIndex]]:
    """필드 메타의 포지션 선언({acct: [진영, 열]})을 되돌린다. 인식할 수 없는
    항목은 그 항목만 버린다 — 한 명의 값이 깨졌다고 세션 전체를 포기하면
    손해가 더 크다(그 참가자만 다시 선언하면 된다)."""
    positions: dict[str, tuple[SideType, BattlefieldColumnIndex]] = {}
    for acct, value in raw.items():
        try:
            side_value, column_value = value
            positions[acct] = (
                SideType(side_value),
                BattlefieldColumnIndex(column_value),
            )
        except (TypeError, ValueError):
            logger.warning("포지션 선언 복원 실패, 건너뜁니다: %s=%r", acct, value)
    return positions


def _restore_practice_prep(
    state: "BotState",
    row: FieldRow,
    buff_dict: dict,
    skill_dict: dict,
    passive_skill_dict: dict,
    item_dict: dict,
) -> Optional[str]:
    """아직 라운드가 열리지 않은(포지션 선언 단계) 대련/결투/상시전투를
    복원한다. 캐릭터도 페이즈도 없으므로 메타에 실어 둔 참여 대상과 지금까지
    들어온 선언만 되살리면, 남은 참가자가 같은 준비 게시물에 이어서 선언해
    그대로 전투를 시작할 수 있다."""
    meta = row.meta
    prep_post_id = normalize_post_id(meta.get("prep_post_id"))
    expected_accts = list(meta.get("expected_accts") or [])
    if not prep_post_id or not expected_accts:
        logger.warning(
            "대련/상시전투 준비 단계 복원 실패: prep_post_id/참여 대상 메타가"
            " 없습니다 (field_id=%s)",
            row.field_id,
        )
        return None

    mode = _PRACTICE_MODE_BY_FIELD_TYPE.get(
        row.battle_type, PracticeBattleMode.PRACTICE
    )
    context = PracticeBattlefieldContext(
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        mode=mode,
        milestone_n=ATTACK_DICE_COUNT,
    )
    # 게시물 id는 normalize_post_id()로 맞춘다 — 알림에서 받는 id도 같은
    # 모양으로 맞춰 다루므로, 메타의 문자열을 그대로 두면 복원된 세션이 어떤
    # 답글과도 매칭되지 않는다.
    ps = PracticeBattleState(
        context=context,
        manager=PracticeRoundManager(context),
        mode=mode,
        prep_post_id=prep_post_id,
        field_id=row.field_id,
        visibility=meta.get("visibility", "public"),
        expected_accts=expected_accts,
        declared=_parse_declared_positions(meta.get("positions") or {}),
    )
    state.practices[prep_post_id] = ps

    return (
        f"{mode.value} 포지션 선언 단계 — 참여 대상 {len(expected_accts)}명 중 "
        f"{len(ps.declared)}명 선언 완료 (field_id={row.field_id})"
    )


def _restore_practice_battle(
    state: "BotState",
    row: FieldRow,
    buff_dict: dict,
    skill_dict: dict,
    passive_skill_dict: dict,
    item_dict: dict,
) -> Optional[str]:
    if row.round_n < 1:
        # 라운드가 한 번도 열리지 않은 행 = 포지션 선언 단계.
        return _restore_practice_prep(
            state, row, buff_dict, skill_dict, passive_skill_dict, item_dict
        )

    active_post_id = normalize_post_id(row.meta.get("active_post_id"))
    if active_post_id is None:
        logger.warning(
            "대련/상시전투 복원 실패: active_post_id 메타가 없습니다 (field_id=%s)",
            row.field_id,
        )
        return None
    try:
        phase = PracticeRoundPhase(row.phase)
    except ValueError:
        logger.warning(
            "대련/상시전투 복원 실패: 알 수 없는 phase=%s (field_id=%s)",
            row.phase,
            row.field_id,
        )
        return None

    meta = row.meta
    first_mover_str = meta.get("first_mover")
    second_mover_str = meta.get("second_mover")
    if not first_mover_str or not second_mover_str:
        logger.warning(
            "대련/상시전투 복원 실패: 선공/후공 메타가 없습니다 (field_id=%s)",
            row.field_id,
        )
        return None
    try:
        first_mover = SideType(first_mover_str)
        second_mover = SideType(second_mover_str)
    except ValueError:
        logger.warning(
            "대련/상시전투 복원 실패: 선공/후공 값을 인식할 수 없습니다 (field_id=%s)",
            row.field_id,
        )
        return None

    mode = _PRACTICE_MODE_BY_FIELD_TYPE.get(
        row.battle_type, PracticeBattleMode.PRACTICE
    )
    context = PracticeBattlefieldContext(
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        mode=mode,
        milestone_n=ATTACK_DICE_COUNT,
    )
    manager = PracticeRoundManager(context)

    restored = 0
    expected_accts: list[str] = []
    for entry in row.characters:
        name = entry.get("name", "")
        data = state.name_dict.get(name)
        if data is None:
            logger.warning(
                "'%s'을(를) 캐릭터/에너미 시트에서 찾을 수 없어 복원에서 건너뜁니다",
                name,
            )
            continue
        try:
            faction = FactionType(entry["faction"])
            side = SideType.SIDE_1 if faction == FactionType.ALLY else SideType.SIDE_2
            column = BattlefieldColumnIndex.from_str(str(entry["position"]))
            context.add_character(data, side, column)
        except (CommandValidationError, ValueError, KeyError) as e:
            logger.warning("'%s' 복원 실패, 건너뜁니다: %s", name, e)
            continue
        char = context.characters.get(CharacterId(data.name))
        if char is not None:
            if "remaining_cost" in entry:
                char.status.remaining_cost = entry["remaining_cost"]
            if "curr_hp" in entry:
                char.status.curr_hp = entry["curr_hp"]
        restored += 1
        # expected_accts는 필드 시트 스냅샷에 담기지 않으므로 복원된 캐릭터의
        # mastodon_id로 다시 채운다 — 비우면 재기동 이후의 라운드 전환
        # 게시물이 멘션 없이 나가 참여자가 알림을 못 받는다.
        if data.mastodon_id and data.mastodon_id not in expected_accts:
            expected_accts.append(data.mastodon_id)

    if restored == 0:
        logger.warning(
            "대련/상시전투 복원 실패: 복원 가능한 캐릭터가 없습니다 (field_id=%s)",
            row.field_id,
        )
        return None

    # 본 전투 복원과 같은 이유로, 배치를 마친 뒤 "전투 시작" 트리거 패시브를
    # 다시 태운다 — 패시브 스킬 래퍼는 스냅샷에 담기지 않아 이 호출이 다시
    # 등록한다.
    context.on_battle_start()
    _restore_buffs(context, row.characters)

    declared = {
        CharacterId(name)
        for name in meta.get("declared", [])
        if CharacterId(name) in context.characters
    }
    manager.set_phase_for_restore(phase, first_mover, second_mover, declared)
    context.damaged_this_round = {
        CharacterId(name)
        for name in meta.get("damaged_this_round") or []
        if CharacterId(name) in context.characters
    }

    # 이 함수 위쪽에서 캐릭터 배치용 `side`(SideType)를 이미 쓰고 있으므로
    # 여기서는 이름을 달리한다 — 같은 이름을 재사용하면 mypy가 먼저 추론한
    # 비-Optional 타입과 충돌한다.
    initial_max_hp: dict[SideType, int] = {}
    for side_value, hp in (meta.get("initial_max_hp") or {}).items():
        parsed_side = _maybe_side(side_value)
        if parsed_side is not None:
            initial_max_hp[parsed_side] = hp

    roster: dict[SideType, list[str]] = {}
    for side_value, names in (meta.get("roster") or {}).items():
        parsed_side = _maybe_side(side_value)
        if parsed_side is not None:
            roster[parsed_side] = list(names)

    ps = PracticeBattleState(
        context=context,
        manager=manager,
        mode=mode,
        round_n=row.round_n,
        # 라운드 상한이 없는 모드는 meta가 없는 행이어도 기본값 3이 들어가
        # 첫 라운드에 바로 끝나는 일이 없어야 한다.
        round_limit=(meta.get("round_limit", 3) if mode.has_round_limit else None),
        # "필드" 행은 start_round() 이후에만 만들어지므로, 복원 대상 행이
        # 있다는 것 자체가 선언 접수가 끝났다는 뜻이다(prep_post_id=0).
        prep_post_id=0,
        # 다만 시트 기록의 영속 키는 prep_post_id와 별개로 이어져야 한다 —
        # 물려받지 않으면 이후 기록이 전부 field_id="0"으로 뒤섞인다.
        field_id=row.field_id,
        active_post_id=active_post_id,
        visibility=meta.get("visibility", "public"),
        first_mover=first_mover,
        second_mover=second_mover,
        expected_accts=expected_accts,
        initial_max_hp_by_side=initial_max_hp,
        roster_by_side=roster,
        retired_damage={
            str(name): int(damage)
            for name, damage in (meta.get("retired_damage") or {}).items()
        },
    )
    state.practices[active_post_id] = ps

    return (
        f"{mode.value} {row.round_n}라운드 {phase.value} — "
        f"캐릭터 {restored}명 복원 (field_id={row.field_id})"
    )


def _restore_investigation_session(state: "BotState", row: FieldRow) -> Optional[str]:
    """[상시조사] 진행 상태(메뉴/의뢰 개요 게시물, 선택한 quest_id)를
    복원한다 — 전투와 달리 라운드/페이즈/캐릭터 배치 개념이 없어 meta만
    읽으면 된다."""
    meta = row.meta
    accts = meta.get("accts")
    if not accts and meta.get("acct"):
        accts = [meta["acct"]]
    menu_post_id = normalize_post_id(meta.get("menu_post_id"))
    if not accts or menu_post_id is None:
        logger.warning(
            "상시조사 세션 복원 실패: accts/menu_post_id 메타가 없습니다 (field_id=%s)",
            row.field_id,
        )
        return None

    session = InvestigationSession(
        field_id=row.field_id,
        accts=list(accts),
        menu_post_id=menu_post_id,
        overview_post_id=normalize_post_id(meta.get("overview_post_id")),
        quest_id=meta.get("quest_id"),
    )
    state.noncombat.investigations[session.field_id] = session

    stage = "의뢰 개요" if session.overview_post_id is not None else "메뉴"
    return (
        f"상시조사 {stage} 단계 — {', '.join(session.accts)} 복원 "
        f"(field_id={row.field_id})"
    )
