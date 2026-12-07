import logging
import traceback
from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Optional

from battle.core.commands.define import RoundPhaseType
from battle.core.commands.parser import count_bracket_groups, parse_character_command
from battle.exceptions import (
    CommandValidationError,
    JointSkillCancelledError,
    joint_cancelled_declarer_notice,
)
from battle.objects.models import CharacterId

from bot.battle_reply_text import format_battle_reply
from bot.field_sheet_renderer import submit_public_field_sheet_render
from bot.load_data import (
    build_keyword_date_write,
    reveal_declared_enemy_skills,
    update_character_keyword_date,
)
from bot.log_sheets import (
    BattleCommandLog,
    FieldBattleType,
    PendingCellWrite,
    write_back_changed_hp,
)

if TYPE_CHECKING:
    from battle.core.commands.models import CharacterCommand

    from bot.main import BotState
    from bot.session import BattleSession

logger = logging.getLogger(__name__)


def mark_keyword_used_if_needed(
    state: "BotState",
    char_id: CharacterId,
    command: "CharacterCommand",
    collect: "Optional[list[PendingCellWrite]]" = None,
) -> None:
    """방금 처리된 커맨드가 키워드 보정("+")을 썼다면 캐릭터 시트에 오늘 날짜를
    기록한다.

    커맨드가 실제로 처리된 뒤에만 호출해야 한다. `write_back_changed_hp()`와
    같은 이유로 실패는 흡수하고 로깅만 한다 — 라이브 세션의
    `character.keyword_date`는 이미 오늘이라 이번 전투 안에서의 오늘 재사용은 시트
    반영 여부와 무관하게 막힌다.

    `collect`가 주어지면 바로 쓰지 않고 그 목록에 셀 쓰기를 적어 둔다 — 같은
    커맨드의 체력 반영과 한 요청으로 묶기 위해서다. 그 요청이 실패하면 이
    기록도 빠지지만, 하루에 전투가 하나라는 전제라 위의 라이브 상태만으로
    충분하다.
    """
    if not any(part.keyword_boost for part in command.parts):
        return
    try:
        if collect is None:
            update_character_keyword_date(
                state.spreadsheet,
                char_id.name,
                date.today().isoformat(),
                cache=state.sheet_cache,
            )
            return
        write = build_keyword_date_write(
            state.spreadsheet,
            char_id.name,
            date.today().isoformat(),
            cache=state.sheet_cache,
        )
        if write is not None:
            collect.append(write)
    except Exception:
        logger.exception("키워드 보정 사용 기록 반영 실패: %s", char_id.name)


@dataclass(frozen=True)
class JointCancelNotice:
    """합동 스킬이 짝의 선언에서 취소됐을 때 먼저 선언한 사람에게 보낼 답글."""

    post_id: str
    acct: str
    text: str


def handle_character_command(
    acct: str,
    text: str,
    state: "BotState",
    session: "BattleSession",
    field_id: str,
    battle_type: FieldBattleType,
    post_id: Optional[str] = None,
) -> tuple[str, str, Optional[BattleCommandLog]]:
    """
    mastodon acct를 char_dict로 캐릭터 ID로 변환 후 커맨드를 파싱·처리한다.
    검증 실패 시 오류 메시지 문자열을 반환한다.

    `battle_type`은 기본값 없이 호출측이 넘긴다 — 기본값을 두면 넘기는 것을
    잊은 경로가 조용히 본 전투로 기록된다.

    반환값: (reply_text_or_None, calc_text, battle_log_or_None). 두 번째
    요소(calc_text)는 계산식만 모은 텍스트로, 비어 있지 않으면 호출측이
    spoiler_text="계산식" 후속 게시물로 이어 보낸다. 세 번째 요소는
    로그_전투 기록용 자료다 (전투가 시작되지 않았거나 캐릭터를 찾지 못하는
    등, 커맨드 자체를 시도하지 않은 경우는 None).

    """
    if not session.started:
        return "◊ 전투가 시작되지 않았습니다.", "", None

    if acct not in state.char_dict:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", "", None

    char_data = state.char_dict[acct]
    char_id = CharacterId(char_data.name)

    if char_id not in session.context.characters:
        return "◊ 해당 캐릭터는 현재 필드에 배치되지 않았습니다.", "", None

    phase = session.current_phase
    char = session.context.characters[char_id]
    is_enemy_declare = char.faction.value == "적군"

    if char.faction.value == "아군" and phase != RoundPhaseType.ALLY_ACTION:
        return "◊ 지금은 아군 행동 단계가 아닙니다.", "", None
    if is_enemy_declare and phase != RoundPhaseType.ENEMY_PRE_ACTION:
        return "◊ 지금은 적군 행동 선언 단계가 아닙니다.", "", None

    round_n = session.round_n

    if count_bracket_groups(text) >= 2:
        return (
            "◊ 한 메시지에는 대괄호 커맨드를 하나만 입력할 수 있습니다. "
            "여러 스킬/아이템을 한 번에 쓰려면 '[스킬A/대상 - 스킬B]'처럼 "
            "하이픈으로 이어서 한 대괄호 안에 작성해 주세요.",
            "",
            None,
        )

    try:
        command = parse_character_command(char_id, text, session.context)
        if command is None:
            return (
                "◊ 커맨드 형식을 인식할 수 없습니다. 예: [공격/이름] 또는 [이동/3]",
                "",
                None,
            )

        command = replace(command, source_post_id=post_id)
        before = len(session.context.results)
        session.context.inventory.cache = state.sheet_cache
        session.process_command(command)
        new_results = session.context.results[before:]
        entries = [entry for result in new_results for entry in result.log_entries]
        keyword_writes: list[PendingCellWrite] = []
        mark_keyword_used_if_needed(state, char_id, command, collect=keyword_writes)
        write_back_changed_hp(
            state.spreadsheet,
            session.context,
            entries,
            cache=state.sheet_cache,
            written_hp=session.sheet_hp,
            extra_writes=keyword_writes,
        )

        if battle_type == FieldBattleType.MAIN:
            try:
                submit_public_field_sheet_render(
                    state.field_spreadsheet,
                    session.context,
                    round_n=round_n,
                    phase=phase.value,
                    enemy_declared=session.manager.get_enemy_declared_commands(),
                    ally_declared=session.manager.get_ally_declared_commands(),
                    battle_name=session.name,
                    cache=state.field_sheet_cache,
                )
            except Exception:
                logger.exception("공개 필드 시트 실시간 갱신 실패")

        battle_log = BattleCommandLog(
            field_id=field_id,
            round_n=round_n,
            phase=phase.value,
            battle_type=battle_type,
            command_text=text,
            mastodon_id=acct,
            entries=entries,
        )
        reply_text, calc_text = format_battle_reply(
            session.context, char_id, new_results, show_skill_preview=is_enemy_declare
        )
        if is_enemy_declare:
            reveal_declared_enemy_skills(
                state.spreadsheet, session.context, command, cache=state.sheet_cache
            )
        return reply_text, calc_text, battle_log
    except CommandValidationError as e:
        if isinstance(e, JointSkillCancelledError):
            _queue_joint_cancel_notice(state, session, e)
        battle_log = BattleCommandLog(
            field_id=field_id,
            round_n=round_n,
            phase=phase.value,
            battle_type=battle_type,
            command_text=text,
            mastodon_id=acct,
            error_trace=traceback.format_exc(),
        )
        return f"◊ {e}", "", battle_log


def _queue_joint_cancel_notice(
    state: "BotState", session: "BattleSession", error: JointSkillCancelledError
) -> None:
    """먼저 선언한 게시물을 알 때만 답글을 남긴다. 재기동 전 대기처럼 게시물을
    모르면 짝에게 간 오류 답글이 유일한 안내다."""
    if error.declarer_post_id is None:
        return
    declarer_acct = next(
        (
            acct
            for acct, data in state.char_dict.items()
            if data.name == error.declarer.name
        ),
        None,
    )
    if declarer_acct is None:
        return
    session.joint_cancel_notices.append(
        JointCancelNotice(
            error.declarer_post_id,
            declarer_acct,
            f"◊ {joint_cancelled_declarer_notice(error)}",
        )
    )
