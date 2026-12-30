import logging
import os
import queue
import re
import threading
import time
import traceback
import dataclasses
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Iterable, Optional

import gspread
from battle.core.commands.define import RoundPhaseType
from battle.core.commands.models import (
    BattleLogEntry,
    BattleLogEntryKind,
    CharacterCommand,
)
from battle.core.commands.parser import count_bracket_groups, parse_character_command
from battle.exceptions import CommandValidationError
from battle.objects.define import BattlefieldColumnIndex
from battle.objects.models import CharacterId
from battle.practice.define import (
    PracticeBattleMode,
    PracticeRoundPhase,
    SideType,
)
from dotenv import load_dotenv
from mastodon import Mastodon, MastodonNotFoundError, StreamListener
from spreadsheets.models.combat import CombatCharacterDataFromSpreadsheet
from spreadsheets.models.noncombat import NoncombatCharacterDataFromSpreadsheet
from utils.game_config import apply as apply_game_config
from utils.game_config import current as game_config
from utils.name_matching import whitespace_tolerant_literal

from bot.battle_reply_text import (
    escape_markdown,
    format_battle_end_log_entries,
    format_battle_reply,
    format_eliminated_characters,
    format_log_entry_block,
)
from bot.commands import admin as admin_commands
from bot.commands import noncombat as noncombat_commands
from bot.commands.admin import (
    AdminCommandResult,
    build_field_meta,
    handle_admin_command,
)
from bot.commands.character import handle_character_command, mark_keyword_used_if_needed
from bot.commands.noncombat import (
    RollTarget,
    finalize_daily_quest_mid,
    finalize_investigation_menu_post,
    finalize_investigation_overview_post,
    handle_dice,
    handle_bag,
    handle_daily_quest_roll,
    handle_daily_quest_start,
    handle_investigation_accept,
    handle_investigation_decline,
    handle_investigation_start,
    handle_investigation_venue_choice,
    handle_roll,
    handle_transfer_item,
    handle_use_item,
    parse_bare_item_command,
    parse_dice_command,
    parse_roll_command,
    parse_roll_target,
    parse_transfer_item_args,
)
from bot import bio_hp_sync, field_restore, log_sheets, sheet_writer
from bot.field_sheet_image import capture_field_sheet_image
from bot.load_data import (
    load_all_data,
    load_char_data,
    load_game_config,
    update_character_curr_hp,
)
from bot.noncombat_state import DailyQuestMidState, InvestigationSession, NonCombatState
from bot.practice_state import PracticeBattleState
from bot.session import BattleSession
from bot.sheet_cache import SheetCache
from bot.thread_index import ThreadIndex, normalize_post_id

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# admin의 mastodon acct 값 (로컬 계정: "username", 리모트: "username@domain")
ADMIN_MASTODON_ID: str = os.environ["ADMIN_MASTODON_ID"]
# 세계관 서술 담당 계정. [상시전투] 개시와 그 참가자 대상 프록시 커맨드에
# 한해 admin과 동등하게 허용된다(그 외 admin 권한은 없다).
WORLD_MASTODON_ID: str = os.environ["WORLD_MASTODON_ID"]

_RE_MENTION = re.compile(r"@\S+")
# 팀/열 번호를 느슨하게 캡처한다 — 범위를 벗어난 입력([3팀/9열] 등)도 일단
# 매칭시켜야 오류 답글을 보낼 수 있다. 엄격하게 제한하면 무응답이 되어
# 사용자가 무엇이 잘못됐는지 알 수 없다.
_RE_DECLARATION = re.compile(
    rf"\[([^\[\]/]+){whitespace_tolerant_literal('팀')}\s*/\s*([^\[\]]+)]"
)
# 상시전투는 참여자가 모두 아군이라 진영 없이 [N열]로 선언한다. 숫자로
# 시작하기만 하면 일단 매칭해 범위 밖 입력([9열])에도 오류 답글을 보낸다.
_RE_INVESTIGATION_DECLARATION = re.compile(r"\[\s*(\d[^\[\]/]*)]")
_RE_PRACTICE_RETIRE = re.compile(rf"\[{whitespace_tolerant_literal('탈락')}]")
_PRACTICE_PHASE_GUIDE = "해당 팀 전원이 타래로 이어서 커맨드를 입력해 주세요."
# 운영 기록에서 판정과 그 진행 게시물 사이는 최대 11단계였다.
_ROLL_TARGET_MAX_DEPTH = 15
_RE_INVESTIGATION_BATTLE_SELF = re.compile(
    rf"\[{whitespace_tolerant_literal('상시전투')}]"
)
_RE_ACCEPT = re.compile(rf"\[{whitespace_tolerant_literal('수락')}]")
_RE_DAILY_QUEST_START = re.compile(rf"\[{whitespace_tolerant_literal('의뢰')}]")
_RE_INVESTIGATION_START = re.compile(rf"\[{whitespace_tolerant_literal('상시조사')}]")
_RE_BAG = re.compile(rf"\[{whitespace_tolerant_literal('가방')}]")
_MAX_POST_LENGTH = 500
# 계산식을 CW 합본 본문에 실을 때 남겨야 하는 최소 자리. 계산식 한 줄이
# 대개 이보다 짧아, 이만큼도 안 남으면 따로 후속 게시물로 보낸다.
_MIN_CALC_CHUNK_LENGTH = 120

# 커맨드를 수신하는 페이즈 (active_phase_post_id 설정 대상)
_COMMAND_PHASES = {
    RoundPhaseType.ENEMY_PRE_ACTION,
    RoundPhaseType.ALLY_ACTION,
}


class _TextExtractor(HTMLParser):
    """Mastodon 포스트의 HTML 콘텐츠에서 평문을 추출한다.

    `<p>`/`<br>` 등 블록 경계에서 줄바꿈을 넣지 않으면 여러 문단이 그대로
    이어붙어 "묘사 문단\n\n◊ 커맨드" 같은 여러 줄짜리 입력이 한 줄로
    뭉개진다 — 프록시 커맨드는 줄 단위로 매칭되므로(여러 개를 한 메시지에
    함께 실을 수 있다) 문단 구분이 plain text에도 살아있어야 한다."""

    _BLOCK_TAGS = {"p", "br", "div"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def get_text(self) -> str:
        return "".join(self._parts).strip()


def _strip_html(html_content: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(html_content)
    return extractor.get_text()


def _extract_command(raw_html: str) -> str:
    """HTML 콘텐츠에서 멘션(@...)을 제거하고 커맨드 텍스트만 반환한다."""
    text = _strip_html(raw_html)
    text = _RE_MENTION.sub("", text)
    return text.strip()


def _truncate(text: str) -> str:
    if len(text) <= _MAX_POST_LENGTH:
        return text
    return text[: _MAX_POST_LENGTH - 1] + "…"


def _split_for_post(text: str, prefix_len: int) -> list[str]:
    """`text`를 `prefix_len`(매 게시물에 붙는 멘션 등 고정 접두어 길이)을
    감안해 `_MAX_POST_LENGTH` 이내의 여러 조각으로 나눈다. 계산식이 길어져도
    truncate로 뒤가 잘려나가지 않도록, 줄 단위로 묶다가 한도를 넘기 직전에
    새 조각을 시작한다. 한 줄 자체가 한도를 넘으면(예: 매우 긴 계산식 한
    줄) 그 줄만 강제로 다시 분할한다."""
    limit = max(1, _MAX_POST_LENGTH - prefix_len)
    lines = text.split("\n")
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        current = line
    if current:
        chunks.append(current)
    return chunks or [""]


_PRACTICE_MODE_TO_FIELD_TYPE: dict[PracticeBattleMode, log_sheets.FieldBattleType] = {
    PracticeBattleMode.PRACTICE: log_sheets.FieldBattleType.PRACTICE,
    PracticeBattleMode.INVESTIGATION: log_sheets.FieldBattleType.INVESTIGATION,
    PracticeBattleMode.DUEL: log_sheets.FieldBattleType.DUEL,
}

# 위 매핑에서 파생한다 — 모드를 하나 더 늘렸을 때 "필드" 행을 갱신할 종류를
# 따로 나열해 두면 거기만 빠뜨리고, 그 모드는 커맨드마다 스냅샷이 갱신되지
# 않아 재기동 복원이 전투 시작 시점으로 되돌아간다.
_PRACTICE_FIELD_TYPES: frozenset[log_sheets.FieldBattleType] = frozenset(
    _PRACTICE_MODE_TO_FIELD_TYPE.values()
)


def _practice_battle_type(ps: PracticeBattleState) -> log_sheets.FieldBattleType:
    return _PRACTICE_MODE_TO_FIELD_TYPE[ps.mode]


def _practice_field_meta(ps: PracticeBattleState) -> dict:
    return {
        "prep_post_id": ps.prep_post_id,
        "active_post_id": ps.active_post_id,
        "visibility": ps.visibility,
        "round_limit": ps.round_limit,
        "first_mover": ps.first_mover.value if ps.first_mover else None,
        "second_mover": ps.second_mover.value if ps.second_mover else None,
        # 이번 페이즈에 이미 선언을 마친 캐릭터. 페이즈는 그 팀 전원이 선언해야
        # 넘어가므로, 복원 시 이 목록이 비어 있으면 이미 행동한 캐릭터가 같은
        # 페이즈에 한 번 더 행동할 수 있게 된다.
        "declared": [c.name for c in ps.manager.declared_this_phase],
        # 라운드 종료 때 "이번 라운드에 누가 맞았는가"를 읽는 효과가 있어, 라운드
        # 도중 재기동해도 피격 기록이 남아야 한다.
        "damaged_this_round": sorted(
            c.name for c in ps.context.damaged_this_round if c in ps.context.characters
        ),
        # 승패 비율의 분모. 필드에서 빠진 캐릭터는 복원 대상에 없으므로
        # 복원 후 다시 계산하면 값이 달라진다.
        "initial_max_hp": {
            side.value: hp for side, hp in ps.initial_max_hp_by_side.items()
        },
        # 결투 피해 정산 대상. 자진 기권한 캐릭터는 필드 스냅샷에 남지 않아
        # 복원 후 명부를 다시 만들면 정산에서 빠져 버린다. 같은 이유로 기권
        # 시점의 피해도 함께 싣는다.
        "roster": {side.value: names for side, names in ps.roster_by_side.items()},
        "retired_damage": dict(ps.retired_damage),
        # 아래 둘은 포지션 선언 단계를 복원하기 위한 값이다. 라운드가 열린
        # 뒤에는 캐릭터 스냅샷으로 대신할 수 있지만, 선언 단계의 행에는
        # 배치된 캐릭터가 하나도 없어 이 둘이 유일한 복원 근거다.
        "expected_accts": list(ps.expected_accts),
        "positions": {
            acct: [side.value, column.value]
            for acct, (side, column) in ps.declared.items()
        },
    }


def _upsert_practice_field_row(
    state: "BotState", ps: PracticeBattleState, *, phase_value: str, ended: bool = False
) -> None:
    """대련/상시전투 라운드 시작/종료처럼 캐릭터 커맨드 없이 "필드" 행을
    직접 갱신해야 하는 지점에서 쓴다(평상시 커맨드별 갱신은
    `_persist_battle_log`가 담당). `phase_value`를 직접 받는 이유는, 라운드
    종료 시점엔 `ps.phase`가 이미 None(`PracticeRoundManager.end_round()`가
    비운 뒤)이라 호출측이 전환 전에 붙잡아 둔 값을 넘겨야 하기 때문이다."""
    try:
        log_sheets.upsert_field_row(
            state.spreadsheet,
            ps.field_id,
            battle_type=_practice_battle_type(ps),
            round_n=ps.round_n,
            phase=phase_value,
            characters=log_sheets.build_field_characters(ps.context, include_hp=True),
            ended=ended,
            meta=_practice_field_meta(ps),
            cache=state.sheet_cache,
        )
    except Exception:
        logger.exception("필드 시트 저장 실패 (대련/상시전투 field_id=%s)", ps.field_id)


def _persist_practice_prep(state: "BotState", ps: PracticeBattleState) -> None:
    """포지션 선언 단계의 대련/결투/상시전투를 "필드" 시트에 기록한다.

    라운드가 열리기 전에도 행을 남겨야 재기동이 선언 단계를 통째로 날리지
    않는다 — 이 행이 없으면 그 상태는 메모리(state.practices)에만 있어,
    봇을 다시 올리는 순간 참가자가 [대련]부터 다시 시작해야 한다.

    field_id를 준비 게시물 id로 미리 고정하므로, 라운드가 열린 뒤에도
    _begin_practice_rounds()가 같은 값을 쓰고 같은 행이 이어서 갱신된다."""
    if not ps.prep_post_id:
        return
    ps.field_id = str(ps.prep_post_id)
    _upsert_practice_field_row(state, ps, phase_value="")


def _register_practice(
    state: "BotState", ps: PracticeBattleState, new_post_id: int, *, prep: bool
) -> None:
    """PracticeBattleState의 진행 게시물(tip) 키를 new_post_id로 옮긴다.

    state.practices는 진행 게시물 id(prep 단계엔 prep_post_id, 시작 후엔
    active_post_id)를 키로 쓰므로, 옛 키를 먼저 지우지 않으면 이전 게시물
    id로도 계속 라우팅되는 좀비 항목이 남는다.
    """
    old_key = (
        ps.active_post_id
        if ps.active_post_id is not None
        else (ps.prep_post_id or None)
    )
    if old_key is not None:
        state.practices.pop(normalize_post_id(old_key), None)
    if prep:
        ps.prep_post_id = new_post_id
    else:
        ps.prep_post_id = 0
        ps.active_post_id = new_post_id
    state.practices[normalize_post_id(new_post_id)] = ps


def _update_practice_field_active_post(
    state: "BotState", ps: PracticeBattleState
) -> None:
    """대련/상시전투 진행 게시물(active_post_id)이 바뀔 때마다 "필드" 시트
    메타에 반영한다 — upsert_field_row 호출 시점엔 아직 새 게시물 id가
    정해지지 않은 경우가 많아(게시 완료 후에야 알 수 있음), 게시가 끝난
    직후 별도로 패치한다."""
    try:
        log_sheets.update_field_meta(
            state.spreadsheet,
            ps.field_id,
            {"active_post_id": ps.active_post_id},
            cache=state.sheet_cache,
        )
    except Exception:
        logger.exception("필드 메타 갱신 실패 (대련/상시전투 field_id=%s)", ps.field_id)


def _apply_game_post_side_effects(
    state: "BotState", result: AdminCommandResult, new_post_id: int
) -> None:
    """game_post_text가 실제로 게시된 후, 그 post_id를 필요한 상태에 반영한다.

    reply_text 유무에 따라 게시 방식(첨부 미디어/가시성/답글 대상 등)은
    다르지만, 게시가 끝난 뒤 post_id를 어디에 반영할지는 두 경로에서 항상
    동일하므로 공용 헬퍼로 뽑았다.
    """
    if (
        result.set_practice_prep_from_game_post
        and result.practice_to_register is not None
    ):
        _register_practice(state, result.practice_to_register, new_post_id, prep=True)
        _persist_practice_prep(state, result.practice_to_register)
    if state.session is not None and state.session.started:
        state.active_phase_post_id = (
            new_post_id if state.session.current_phase in _COMMAND_PHASES else None
        )
        if state.preparation_status_id is not None:
            try:
                log_sheets.update_field_meta(
                    state.spreadsheet,
                    str(state.preparation_status_id),
                    {"active_phase_post_id": state.active_phase_post_id},
                    cache=state.sheet_cache,
                )
            except Exception:
                logger.exception(
                    "필드 메타 갱신 실패 (본 전투 field_id=%s)",
                    state.preparation_status_id,
                )


def _persist_battle_log(
    state: "BotState",
    battle_log: Optional[log_sheets.BattleCommandLog],
    reply_ref: str,
) -> None:
    """커맨드 정산 결과를 로그_전투(내부 자동화 DB)에 기록하고 필드 DB 행을
    갱신한다. 답글과 무관하므로 백그라운드 기록기로 보낸다 — 기록할 값은
    지금의 전장으로 여기서 다 만든다.

    스프레드시트 기록 실패가 전투 진행 자체를 막지 않도록 예외를 흡수한다.
    """
    if battle_log is None:
        return

    try:
        field_row: Optional[dict] = None
        if (
            battle_log.battle_type == log_sheets.FieldBattleType.MAIN
            and state.session is not None
        ):
            field_row = {
                "battle_type": log_sheets.FieldBattleType.MAIN,
                "round_n": state.session.round_n,
                "phase": state.session.current_phase.value,
                "characters": log_sheets.build_field_characters(
                    state.session.context, include_hp=False
                ),
                "meta": {
                    **build_field_meta(state),
                    "active_phase_post_id": state.active_phase_post_id,
                },
            }
        elif battle_log.battle_type in _PRACTICE_FIELD_TYPES:
            ps = admin_commands.find_practice_by_field_id(state, battle_log.field_id)
            if ps is not None:
                phase = ps.phase
                field_row = {
                    "battle_type": battle_log.battle_type,
                    "round_n": ps.round_n,
                    "phase": phase.value if phase is not None else "",
                    "characters": log_sheets.build_field_characters(
                        ps.context, include_hp=True
                    ),
                    "meta": _practice_field_meta(ps),
                }
    except Exception:
        logger.exception("전투 로그 기록 실패 (field_id=%s)", battle_log.field_id)
        return

    if field_row is not None and state.sheet_cache is not None:
        log_sheets.invalidate_field_rows(state.sheet_cache)

    def job() -> None:
        try:
            log_sheets.append_battle_log(
                state.log_spreadsheet,
                battle_log.field_id,
                battle_log.round_n,
                battle_log.phase,
                battle_log.command_text,
                battle_log.entries,
                reply_ref=reply_ref,
                error_trace=battle_log.error_trace,
                mastodon_id=battle_log.mastodon_id,
                cache=sheet_writer.job_cache(
                    state.log_spreadsheet, state.log_sheet_cache
                ),
            )
            if field_row is not None:
                log_sheets.upsert_field_row(
                    state.spreadsheet,
                    battle_log.field_id,
                    **field_row,
                    cache=sheet_writer.job_cache(state.spreadsheet, state.sheet_cache),
                )
        except Exception:
            logger.exception("전투 로그 기록 실패 (field_id=%s)", battle_log.field_id)

    sheet_writer.submit(job)


def _persist_noncombat_log(
    state: "BotState",
    log_info: Optional[log_sheets.NoncombatLogInfo],
    reply_ref: str,
) -> None:
    if log_info is None:
        return
    try:
        log_sheets.append_noncombat_log(
            state.log_spreadsheet,
            log_info.command_text,
            dice_roll=log_info.dice_roll,
            result=log_info.result,
            error_trace=log_info.error_trace,
            reply_ref=reply_ref,
            cache=state.log_sheet_cache,
        )
    except Exception:
        logger.exception("비전투 로그 기록 실패")


@dataclass
class BotState:
    char_dict: dict[str, CombatCharacterDataFromSpreadsheet]  # mastodon_id → data
    name_dict: dict[str, CombatCharacterDataFromSpreadsheet]  # name → data
    noncombat_char_dict: dict[
        str, NoncombatCharacterDataFromSpreadsheet
    ]  # mastodon_id → data
    spreadsheet: gspread.Spreadsheet
    field_spreadsheet: gspread.Spreadsheet
    log_spreadsheet: gspread.Spreadsheet
    session: Optional[BattleSession] = None
    preparation_status_id: Optional[int] = None  # [전투 준비] 안내 게시물 ID
    active_phase_post_id: Optional[int] = None  # 현재 페이즈 공지 게시물 ID
    pending_participants: list[str] = field(default_factory=list)  # mastodon_ids
    pending_placements: list[tuple] = field(
        default_factory=list
    )  # (name, faction, column)
    # key = 현재 진행 게시물 id(prep 단계엔 prep_post_id, 시작 후엔
    # active_post_id). 여러 대련/상시전투가 동시에 진행될 수 있다.
    practices: dict[int, PracticeBattleState] = field(default_factory=dict)
    noncombat: NonCombatState = field(default_factory=NonCombatState)
    # 스프레드시트별 읽기 캐시. 시트 값은 멘션마다 비우고 메타데이터만
    # 멘션을 넘어 재사용한다(SheetCache 참고).
    sheet_cache: Optional[SheetCache] = None
    field_sheet_cache: Optional[SheetCache] = None
    log_sheet_cache: Optional[SheetCache] = None
    # 아이템명 인식용 캐시 — sheet_cache와 달리 멘션마다 교체되지 않고
    # TTL이 만료될 때까지 여러 멘션에 걸쳐 재사용된다.
    item_name_cache: Optional[frozenset[str]] = None
    item_name_cache_loaded_at: float = 0.0


def _reset_sheet_caches(state: BotState) -> None:
    """전투 중 시트를 실시간으로 고쳐도 다음 멘션부터는 최신 값을 읽게 한다."""
    if state.sheet_cache is None:
        state.sheet_cache = SheetCache(state.spreadsheet)
    if state.field_sheet_cache is None:
        state.field_sheet_cache = SheetCache(state.field_spreadsheet)
    if state.log_sheet_cache is None:
        state.log_sheet_cache = SheetCache(state.log_spreadsheet)
    for cache in (state.sheet_cache, state.field_sheet_cache, state.log_sheet_cache):
        cache.reset_values()


def reload_char_data(state: BotState) -> None:
    """'캐릭터' 시트를 새로 읽어 state의 캐릭터 관련 캐시를 갱신한다.

    캐릭터 명단은 세션 도중에도 바뀔 수 있으므로(참전 신청, 수정 중인 행 등),
    캐릭터 관련 커맨드가 들어올 때마다(멘션 수신 시) 매번 새로 읽는다.
    """
    char_dict, name_dict, noncombat_char_dict = load_char_data(
        state.spreadsheet, cache=state.sheet_cache
    )
    state.char_dict = char_dict
    state.name_dict = name_dict
    state.noncombat_char_dict = noncombat_char_dict


def reload_game_config(state: BotState) -> list[str]:
    """'config' 시트의 수치를 적용하고 잘못된 항목의 설명을 돌려준다. 읽기 자체가
    실패하면(일시 장애 등) 지금 쓰던 값을 그대로 둔다."""
    try:
        config, problems = load_game_config(state.spreadsheet, cache=state.sheet_cache)
    except Exception:
        logger.exception("'config' 시트를 읽지 못해 이전 값을 유지합니다")
        return []
    apply_game_config(config)
    return problems


_STREAM_WATCHDOG_CHECK_INTERVAL_SEC = 20
_STREAM_WATCHDOG_STALE_THRESHOLD_SEC = 60


class MastodonBotListener(StreamListener):
    def __init__(self, mastodon: Mastodon, state: BotState, bot_acct: str) -> None:
        super().__init__()
        self._mastodon = mastodon
        self._state = state
        self._bot_acct = bot_acct
        self._last_event_at = time.monotonic()
        # on_notification()은 여기 넣기만 하고 즉시 반환한다 — 실제 처리는
        # _notification_worker() 스레드가 순서대로 꺼내 수행한다.
        self._notification_queue: "queue.Queue[dict]" = queue.Queue()
        # 지금 처리 중인 멘션 게시물 id → 그 게시물에 답할 때 멘션할 계정.
        self._reply_mentions: dict[int, list[str]] = {}
        self._threads = ThreadIndex()
        # admin에게 마지막으로 알린 config 문제. 고치기 전까지 멘션마다 같은
        # DM이 나가지 않게 한다.
        self._reported_config_problems: list[str] = []

    def _report_config_problems(self, problems: list[str]) -> None:
        if problems == self._reported_config_problems:
            return
        self._reported_config_problems = problems
        if not problems:
            return
        lines = "\n".join(f"- {p}" for p in problems)
        try:
            self._status_post(
                _truncate(
                    f"@{ADMIN_MASTODON_ID} ◊ config 시트에 확인이 필요한 항목이"
                    f" 있습니다.\n{lines}"
                ),
                visibility="direct",
            )
        except Exception:
            logger.exception("config 문제 안내 DM 전송 실패")

    def _status_post(self, *args, **kwargs) -> dict:
        status = self._mastodon.status_post(*args, **kwargs)
        # 돌려받은 게시물 id도 알림에서 받는 id와 같은 모양으로 맞춘다
        # (normalize_post_id 참고). mastodon.py의 응답 dict는 대입하면 다시
        # 원래 타입으로 바꾸므로 일반 dict로 옮겨 담는다.
        status = {**status, "id": normalize_post_id(status["id"])}
        self._threads.record(status["id"], kwargs.get("in_reply_to_id"), self._bot_acct)
        return status

    def _thread_ancestor_ids(
        self, in_reply_to_id: int, wanted: Iterable[Optional[int]]
    ) -> set[int]:
        """이 게시물의 스레드 조상 id. `wanted` 중 하나에 닿으면 거기까지만
        확인한다. 봇이 모르는 게시물에서 끊기면 그 게시물만 조회해 이어 간다."""
        targets = [post_id for post_id in wanted if post_id is not None]
        while True:
            ancestors, missing = self._threads.ancestor_ids(in_reply_to_id, targets)
            if missing is None:
                return ancestors
            try:
                status = self._mastodon.status(missing)
            except MastodonNotFoundError:
                self._threads.record(missing, None)
                continue
            self._threads.record(
                missing,
                status.get("in_reply_to_id"),
                status.get("account", {}).get("acct"),
            )

    def on_abort(self, err: Exception) -> None:
        """스트리밍 연결이 끊어졌을 때 호출된다(재연결 직전마다 반복 호출됨).
        run_async=True + reconnect_async=True로 실행 중이면 라이브러리가
        백그라운드 스레드 안에서 알아서 재연결을 재시도하므로 여기서는
        가시성을 위해 로그만 남긴다 — 프로세스는 죽지 않는다."""
        logger.warning("스트리밍 연결이 끊어져 재연결을 시도합니다: %s", err)

    def handle_heartbeat(self) -> None:
        """서버가 15초 간격으로 보내는 하트비트(':thump', mastodon/streaming/
        index.js). watchdog()이 silent hang을 판단하는 기준 시각이라, 실제
        이벤트가 뜸해도 하트비트만 계속 오면 여기서 계속 갱신된다."""
        self._last_event_at = time.monotonic()

    def on_any_event(self, name: str, data=None, for_stream=None) -> None:
        """실제 이벤트(멘션 등) 수신 시각도 watchdog 기준에 반영한다."""
        self._last_event_at = time.monotonic()

    def watchdog(self, handle) -> None:
        """연결이 예외 없이 응답만 멎는 silent hang을 감지해 강제 재연결시킨다.

        `on_abort`는 라이브러리가 연결 종료를 예외로 감지했을 때만 불린다.
        그런데 리버스 프록시의 idle 타임아웃 등으로 TCP 연결 자체는 살아있는
        채 서버 응답(하트비트 포함)만 완전히 멎는 경우, requests의 read
        timeout(기본 300초)에만 기대면 재연결이 걸리지 않을 수 있다. 하트비트
        최종 수신 시각을 직접
        추적해 임계값을 넘기면 현재 연결을 강제로 닫아, 라이브러리의 기존
        reconnect_async 경로(on_abort → 백그라운드 재연결)를 타게 만든다.

        `on_notification`이 처리를 큐로 넘기고 즉시 반환하므로, 이 스레드가 느려질 원인이 우리 쪽 처리 지연(스프레드시트/Mastodon
        API 호출 등)일 수는 없다 — 순수하게 서버/네트워크 쪽 silent hang만
        이 워치독의 대상이다."""
        while handle.is_alive():
            time.sleep(_STREAM_WATCHDOG_CHECK_INTERVAL_SEC)
            idle_sec = time.monotonic() - self._last_event_at
            if idle_sec < _STREAM_WATCHDOG_STALE_THRESHOLD_SEC:
                continue
            logger.warning(
                "스트리밍 워치독: %.0f초간 하트비트/이벤트가 없어 연결을 강제로 "
                "끊고 재연결을 유도합니다",
                idle_sec,
            )
            connection = getattr(handle, "connection", None)
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    logger.exception("스트리밍 워치독: 연결 강제 종료 실패")
            self._last_event_at = time.monotonic()

    def _capture_field_media_ids(self, state: "BotState") -> list:
        """공개 필드 시트를 이미지로 캡처해 업로드하고 media_id 리스트를 반환한다.

        캡처/업로드 실패는 예외를 흡수하고 빈 리스트를 반환한다 — 텍스트만
        게시되며, 이 실패가 전투 진행 자체를 막지 않는다.
        """
        try:
            with capture_field_sheet_image(
                state.field_spreadsheet, cache=state.field_sheet_cache
            ) as image_path:
                media = self._mastodon.media_post(
                    str(image_path), mime_type="image/png"
                )
                return [media["id"]]
        except Exception:
            logger.exception("공개 필드 시트 이미지 캡처/업로드 실패")
            return []

    def on_notification(self, notification: dict) -> None:
        """스트리밍 SSE를 읽는 스레드에서 매 이벤트마다 동기 호출된다.

        여기서는 큐에 넣기만 하고 즉시 반환한다 — 실제 처리(스프레드시트
        조회/기록, Mastodon API 호출 등)를 이 자리에서 하면, 그 호출이
        느려지거나 재시도에 걸리는 동안 이 스레드가 서버 하트비트를 읽지
        못해 watchdog(60초 무응답 시 강제 재연결, watchdog() 참고)가
        개입하고 그 사이 도착한 다른 알림이 유실될 수 있다. 처리 시간이
        읽기 스레드를 절대 막지 않도록, 실제 처리는 `_notification_worker`가
        도는 별도 스레드로 완전히 넘긴다."""
        self._notification_queue.put(notification)

    def _notification_worker(self) -> None:
        """`on_notification`이 큐에 넣은 알림을 순서대로(FIFO) 처리하는
        전용 워커 스레드의 루프.

        스트리밍 읽기 스레드와 분리하는 것만이 목적이라 워커는 항상
        하나만 둔다 — BotState/BattleSession 등은 스레드 세이프하지
        않고, 같은 전투의 커맨드가 도착 순서와 다르게 처리되면 코스트
        차감/라운드 전환 순서가 꼬일 수 있다. 워커 여러 개로 병렬
        처리하는 것은 안전하지도, 필요하지도 않다."""
        while True:
            notification = self._notification_queue.get()
            self._process_notification(notification)
            self._notification_queue.task_done()

    def _process_notification(self, notification: dict) -> None:
        acct: Optional[str] = None
        status_id: Optional[int] = None
        try:
            if notification["type"] != "mention":
                return

            account = notification["account"]
            status = notification["status"]
            acct = account["acct"]
            # 봇이 다루는 게시물 id는 전부 normalize_post_id()로 맞춘다 —
            # mastodon.py는 id를 문자열 계열로 주는데 시트·메타에서 되읽는 id와
            # 섞이면 같은 게시물끼리도 비교가 거짓이 된다.
            status_id = normalize_post_id(status["id"])
            in_reply_to_id: Optional[int] = normalize_post_id(
                status.get("in_reply_to_id")
            )

            self._threads.record(status_id, in_reply_to_id, acct)
            command_text = _extract_command(status["content"])
            if not command_text:
                return

            _reset_sheet_caches(self._state)

            reload_char_data(self._state)
            self._report_config_problems(reload_game_config(self._state))

            mentions = [
                m["acct"]
                for m in status.get("mentions", [])
                if m["acct"] != self._bot_acct
            ]
            self._reply_mentions = {status_id: [acct, *mentions]}
            # 선언 시점의 Optional은 아래 except가 로그에 None을 안전하게
            # 쓰기 위한 것일 뿐, 여기 도달했다면 항상 채워져 있다.
            assert acct is not None
            assert status_id is not None
            self.__dispatch(
                acct,
                status_id,
                in_reply_to_id,
                command_text,
                status["visibility"],
                mentions,
            )
        except Exception:
            logger.exception(
                "멘션 처리 중 오류 (acct=%s, status_id=%s)", acct, status_id
            )

    def _resolve_practice(
        self,
        acct: str,
        status_id: int,
        in_reply_to_id: Optional[int],
        state: "BotState",
    ) -> Optional[PracticeBattleState]:
        """이 답글이 어느 대련/상시전투 세션에 속하는지 찾는다.

        state.practices는 "현재 진행 게시물"(준비 단계엔 prep_post_id, 시작
        후엔 매 페이즈 바뀌는 active_post_id)을 키로 쓰므로, 직속 답글만
        받으면 캐릭터가 긴 선언을 여러 답글로 나눠 쓰는 순간
        (봇 공지 ← 사담 ← 커맨드) 커맨드가 어느 분기에도 걸리지 않고 조용히
        사라진다. 직접 매칭이 실패하면 스레드 조상을 거슬러 올라가, 그 안에
        이 세션의 게시물이 있으면 같은 스레드로 인정한다.

        조상 조회는 마스토돈 API 호출이 한 번 더 드는 경로라, 진행 중인
        세션이 있고 **발신자가 그 세션의 참여자로 등록돼 있을 때만** 한다 —
        본 전투 커맨드나 사담처럼 대련과 무관한 고빈도 멘션까지 매번 스레드를
        조회하지 않도록."""
        if in_reply_to_id is None:
            return None
        direct = state.practices.get(normalize_post_id(in_reply_to_id))
        if direct is not None:
            return direct
        sessions = [ps for ps in state.practices.values() if acct in ps.expected_accts]
        if not sessions:
            return None

        try:
            ancestor_ids = self._thread_ancestor_ids(
                in_reply_to_id,
                (post for ps in sessions for post in _practice_thread_posts(ps)),
            )
        except Exception:
            logger.exception("스레드 대련 세션 조회 실패 (status_id=%s)", status_id)
            return None

        for ps in sessions:
            if _practice_thread_posts(ps) & ancestor_ids:
                return ps
        return None

    def _in_main_battle_thread(
        self,
        acct: str,
        status_id: int,
        in_reply_to_id: Optional[int],
        state: "BotState",
    ) -> bool:
        """이 답글이 본 전투의 현재 페이즈 공지 스레드에 속하는지.

        _resolve_practice()와 같은 규칙이다 — 직속 답글이 아니어도 스레드
        조상에 페이즈 공지가 있으면 인정해, 선언을 여러 답글로 나눠 쓰거나
        봇의 오류 안내 답글에 다시 선언해도 받는다. 지난 페이즈의 공지는
        보지 않는다(그 스레드의 늦은 답글이 현재 페이즈 커맨드로 처리되면 안
        된다). 조상 조회는 API 호출이 한 번 더 드는 경로라 필드에 배치된
        캐릭터의 답글일 때만 한다."""
        phase_post_id = state.active_phase_post_id
        if phase_post_id is None or in_reply_to_id is None:
            return False
        if normalize_post_id(in_reply_to_id) == normalize_post_id(phase_post_id):
            return True
        char_data = state.char_dict.get(acct)
        if (
            state.session is None
            or char_data is None
            or CharacterId(char_data.name) not in state.session.context.characters
        ):
            return False

        try:
            ancestor_ids = self._thread_ancestor_ids(in_reply_to_id, (phase_post_id,))
        except Exception:
            logger.exception("스레드 본 전투 조회 실패 (status_id=%s)", status_id)
            return False
        return normalize_post_id(phase_post_id) in ancestor_ids

    def _in_battle_prep_thread(
        self,
        acct: str,
        status_id: int,
        in_reply_to_id: Optional[int],
        state: "BotState",
    ) -> bool:
        """이 답글이 본 전투 준비 게시물 스레드에 속하는지(참전 신청).

        _in_main_battle_thread()와 같은 규칙이다 — 다른 사람의 신청 답글이나
        사담에 이어 달아도 스레드 조상에 준비 게시물이 있으면 인정한다. 조상
        조회는 아직 신청하지 않은 캐릭터의 답글일 때만 한다."""
        prep_post_id = state.preparation_status_id
        if prep_post_id is None or in_reply_to_id is None:
            return False
        if normalize_post_id(in_reply_to_id) == normalize_post_id(prep_post_id):
            return True
        if acct not in state.char_dict or acct in state.pending_participants:
            return False

        try:
            ancestor_ids = self._thread_ancestor_ids(in_reply_to_id, (prep_post_id,))
        except Exception:
            logger.exception("스레드 전투 준비 조회 실패 (status_id=%s)", status_id)
            return False
        return normalize_post_id(prep_post_id) in ancestor_ids

    def _resolve_practice_for_proxy(
        self,
        status_id: int,
        in_reply_to_id: Optional[int],
        state: "BotState",
        *,
        require_investigation: bool,
    ) -> Optional[PracticeBattleState]:
        """admin/world의 프록시 게시물이 어느 대련/상시전투 스레드에 속하는지
        찾는다. 어디에도 속하지 않으면 None.

        _resolve_practice()(캐릭터 본인 답글)와 같은 규칙을 프록시에도
        적용하기 위한 것이다. 프록시는 발신자가 admin/world라
        `expected_accts` 기준으로 걸러낼 수 없어 별도 경로로 둔다.

        **이름만으로 세션을 고르면 안 된다.** 종료되지 않은 세션에 같은
        이름이 남아 있으면 다른 전장(본 전투 등)으로 보낸 프록시를 그쪽이
        조용히 가져간다 — 오류도 로그도 없이 엉뚱한 세션의 페이즈 안내만
        돌아온다. 동시에 여러 대련을 진행할 수 있으므로(state.practices가
        dict) 이름이 겹칠 여지는 상시 존재한다.
        """
        if in_reply_to_id is None:
            return None

        def _eligible(ps: PracticeBattleState) -> bool:
            if ps.active_post_id is None:
                return False
            return ps.is_investigation if require_investigation else True

        direct = state.practices.get(normalize_post_id(in_reply_to_id))
        if direct is not None and _eligible(direct):
            return direct

        candidates = [ps for ps in state.practices.values() if _eligible(ps)]
        if not candidates:
            return None

        # 진행 중인 세션이 있을 때만 스레드를 조회한다 — 대련과 무관한
        # 고빈도 admin 멘션까지 매번 API를 한 번 더 쓰지 않도록.
        try:
            ancestor_ids = self._thread_ancestor_ids(
                in_reply_to_id,
                (post for ps in candidates for post in _practice_thread_posts(ps)),
            )
        except Exception:
            logger.exception(
                "스레드 대련 세션 조회 실패 (프록시, status_id=%s)", status_id
            )
            return None

        for ps in candidates:
            if _practice_thread_posts(ps) & ancestor_ids:
                return ps
        return None

    def _resolve_investigation_session(
        self,
        acct: str,
        status_id: int,
        in_reply_to_id: Optional[int],
        state: "BotState",
        sessions: Optional[list[InvestigationSession]] = None,
    ) -> tuple[Optional[InvestigationSession], str, bool]:
        """이 답글이 acct가 참여 중인 상시조사 세션 중 어느 것에 속하는지 찾는다.

        직속 답글이 가장 흔하고 저렴한 경로라 먼저 확인하고, 아니면
        스레드 조상을 거슬러 올라가 세션의 메뉴/개요
        게시물이 그 안에 있는지 찾는다 — 사담이 몇 번을 이어지든 같은
        스레드인 이상 세션을 다시 찾아낼 수 있게 하기 위함이다. 활성
        세션이 아예 없는 acct는 이 조상 조회 자체를 하지 않는다(고빈도
        메시지에서 불필요한 API 호출을 피하기 위함).

        한 acct가 여러 세션을 병행할 수 있어, 조상에 여러 세션의 게시물이
        걸리면(같은 스레드에서 [상시조사]를 다시 연 경우) 가장 최근 게시물의
        세션을 고른다 — 답글에 가장 가까운 쪽이 지금 진행 중인 세션이다.

        반환값: (session_or_None, stage, is_direct). stage는
        "menu"|"overview". is_direct는 in_reply_to_id가 세션의 게시물을
        정확히 가리키는지(스레드 조상으로만 찾은 게 아닌지) 여부다 —
        사담(인식 가능한 커맨드가 없는 답글)에 대한 종결성 응답(장소
        미지정/미수락 안내)은 직속 답글에서만 트리거해야 하므로, 조상
        경유로만 찾은 경우와 구분해야 한다.

        `sessions`를 넘기면 acct의 세션 대신 그 안에서 찾는다([수락]처럼
        참여자가 아니어도 받는 커맨드용)."""
        if sessions is None:
            sessions = state.noncombat.active_investigations(acct)
        if not sessions or in_reply_to_id is None:
            return None, "", False

        for session in sessions:
            if normalize_post_id(in_reply_to_id) == normalize_post_id(
                session.overview_post_id
            ):
                return session, "overview", True
            if normalize_post_id(in_reply_to_id) == normalize_post_id(
                session.menu_post_id
            ):
                return session, "menu", True

        try:
            ancestor_ids = self._thread_ancestor_ids(
                in_reply_to_id,
                (
                    post_id
                    for session in sessions
                    for post_id in (session.overview_post_id, session.menu_post_id)
                ),
            )
        except Exception:
            logger.exception("스레드 상시조사 세션 조회 실패 (status_id=%s)", status_id)
            return None, "", False

        best: Optional[tuple[int, InvestigationSession, str]] = None
        for session in sessions:
            for post_id, stage in (
                (session.overview_post_id, "overview"),
                (session.menu_post_id, "menu"),
            ):
                post_key = normalize_post_id(post_id)
                if post_key is None or post_key not in ancestor_ids:
                    continue
                if best is None or post_key > best[0]:
                    best = (post_key, session, stage)
        if best is None:
            return None, "", False
        return best[1], best[2], False

    def _in_daily_quest_thread(
        self,
        acct: str,
        status_id: int,
        in_reply_to_id: Optional[int],
        text: str,
        state: "BotState",
    ) -> bool:
        """이 답글이 일일 의뢰 판정 답글로 처리될 자리인지.

        의뢰 안내 게시물에 대한 직속 답글이면 그대로 받는다. 아니면 acct가
        의뢰를 진행 중이고 답글이 [판정]일 때만 스레드 조상을 거슬러 올라가
        acct 자신의 의뢰 안내 게시물을 찾는다 — 의뢰 ← 주사위 굴림 ← 판정처럼
        스레드를 이어 쓰면 판정이 독립 판정으로 빠져 의뢰가 끝나지 않는다.
        조상 경로는 남의 의뢰 스레드를 보지 않는다(거기서 한 판정이 내 의뢰를
        끝내면 안 된다)."""
        if in_reply_to_id is None:
            return False
        nc = state.noncombat
        if normalize_post_id(in_reply_to_id) in nc.get_daily_quest_post_ids():
            return True
        mid = nc.daily_quest_mid.get(acct)
        if mid is None or parse_roll_command(text) is None:
            return False
        quest_post_id = normalize_post_id(mid.bot_reply_post_id)
        if not quest_post_id:
            # 안내 게시물 id가 아직 기록되지 않았다(finalize_daily_quest_mid 전).
            return False
        try:
            ancestor_ids = self._thread_ancestor_ids(in_reply_to_id, (quest_post_id,))
        except Exception:
            logger.exception("스레드 일일 의뢰 조회 실패 (status_id=%s)", status_id)
            return False
        return quest_post_id in ancestor_ids

    def _quest_accept_participants(
        self,
        session: InvestigationSession,
        acct: str,
        in_reply_to_id: int,
        mentions: Optional[list[str]],
        state: "BotState",
    ) -> list[str]:
        """일반 의뢰 [수락] 시점에 그 스레드에 참여한 캐릭터 전원.

        [상시조사]에 함께 잡힌 인원(session.accts), 메뉴 게시물부터 [수락]
        답글까지 이어진 게시물의 작성자, [수락] 답글에 멘션된 인원을 모은다.
        누가 [수락]을 입력했든 같은 인원이 잡히도록 발신자 멘션에만 기대지
        않는다 — 멘션을 지우거나 빠뜨려도 대화에 낀 캐릭터는 빠지지 않는다.

        메뉴 위쪽의 RP 게시물은 보지 않는다. 그 시점의 참여자는 [상시조사]
        멘션으로 이미 session.accts에 있고, 거기까지 올라가면 깊은 스레드에서
        조회가 길어진다. [수락]의 조상 줄기만 보므로 옆 가지에만 글을 쓴
        인원은 멘션으로 들어온다(마스토돈 답글은 부모의 멘션을 이어받는다).

        캐릭터 계정만 남긴다 — 봇·world·admin은 참여자가 아니다. 발신자가
        맨 앞이다."""
        try:
            ancestors = self._thread_ancestor_ids(
                in_reply_to_id, (session.menu_post_id,)
            )
        except Exception:
            logger.exception(
                "[수락] 스레드 작성자 조회 실패 (in_reply_to=%s)", in_reply_to_id
            )
            ancestors = set()
        authors = [self._threads.author_of(post_id) for post_id in sorted(ancestors)]
        candidates = [
            acct,
            *session.accts,
            *(a for a in authors if a is not None),
            *(mentions or []),
        ]
        return [a for a in dict.fromkeys(candidates) if a in state.char_dict]

    def _find_roll_target(self, in_reply_to_id: Optional[int]) -> Optional[RollTarget]:
        """스레드에서 가장 가까운 world/admin 게시물이 요구한 판정 목표치를 찾는다.

        플레이어들은 진행 게시물에 바로 달지 않고 서로의 판정에 이어 달기
        때문에 직속 부모만으로는 부족하다. 가장 가까운 진행 게시물에 목표치가
        없으면 None이다 — 그보다 위의 요구는 이미 결과를 서술하며 넘어간
        판정이다.

        부모를 하나씩 조회하되 `_ROLL_TARGET_MAX_DEPTH`까지만 올라간다. 그
        위에 진행 게시물이 있으면 목표치 없이 굴림만 나가고 GM이 직접
        확인한다.
        """
        current = in_reply_to_id
        try:
            for _ in range(_ROLL_TARGET_MAX_DEPTH):
                if current is None:
                    return None
                status = self._mastodon.status(current)
                parent = status.get("in_reply_to_id")
                self._threads.record(current, parent, status["account"]["acct"])
                if status["account"]["acct"] in (WORLD_MASTODON_ID, ADMIN_MASTODON_ID):
                    return parse_roll_target(_strip_html(status["content"]))
                current = parent
        except Exception:
            logger.exception("판정 목표치 조회 실패 (status_id=%s)", current)
        return None

    def __dispatch(
        self,
        acct: str,
        status_id: int,
        in_reply_to_id: Optional[int],
        text: str,
        visibility: str,
        mentions: list[str] | None = None,
    ) -> None:
        state = self._state

        is_admin = acct == ADMIN_MASTODON_ID
        is_world = acct == WORLD_MASTODON_ID

        # 0. 대련/상시전투 중 프록시 커맨드 (계정 없는 캐릭터를 admin/world가
        # 대신 입력) — admin 라우팅보다 먼저 처리해야 캐릭터 본인 답글과
        # 똑같이 처리 직후 자동으로 다음 페이즈로 넘어간다. 대련은 참가자
        # 전원이 실제 계정이라 world에게는 상시전투만 허용한다.
        # 이 분기가 admin 라우팅보다 먼저인 만큼 대상 세션을 스레드로
        # 좁힌다 — 이름만 보면 종료되지 않은 세션이 본 전투 프록시를
        # 가로챈다.
        if is_admin or is_world:
            (
                proxy_reply,
                proxy_calc,
                proxy_game_post,
                proxy_battle_logs,
                proxy_ended,
                proxy_ps,
            ) = _handle_practice_proxy_command(
                text,
                state,
                acct,
                session=self._resolve_practice_for_proxy(
                    status_id,
                    in_reply_to_id,
                    state,
                    require_investigation=not is_admin,
                ),
            )
            if proxy_ps is not None:
                assert proxy_reply is not None
                practice_participants = _practice_post_mention_accts(proxy_ps)
                reply_status, reply_tail = self._reply_with_calc(
                    status_id,
                    acct,
                    visibility,
                    proxy_reply,
                    proxy_calc,
                    mention_accts=(
                        _practice_mention_accts(proxy_ps, acct)
                        if proxy_ps.is_investigation
                        else None
                    ),
                )
                for proxy_battle_log in proxy_battle_logs:
                    _persist_battle_log(
                        state, proxy_battle_log, str(reply_status["id"])
                    )
                if proxy_game_post is not None:
                    new_post = self._post_practice_game_post(
                        proxy_ps,
                        proxy_game_post,
                        reply_tail["id"],
                        practice_participants,
                        proxy_ended,
                    )
                    if not proxy_ended:
                        _register_practice(state, proxy_ps, new_post["id"], prep=False)
                        _update_practice_field_active_post(state, proxy_ps)
                return
            # proxy_ps가 None이면 활성 세션의 참가자가 대상이 아니라는 뜻이라,
            # 아래 기존 라우팅으로 넘어간다.

        # 1. admin 직접 멘션 또는 [상시전투] self-mention bypass → admin 커맨드
        is_investigation_self_mention = acct == self._bot_acct and bool(
            _RE_INVESTIGATION_BATTLE_SELF.search(text)
        )
        if is_admin or is_investigation_self_mention:
            result: AdminCommandResult = handle_admin_command(
                text,
                state,
                acct=acct,
                mentions=_mentioned_characters(state, acct, mentions),
                visibility=visibility,
                in_reply_to_id=in_reply_to_id,
            )
            self._post_admin_result(result, status_id, acct, visibility, state)
            return

        # 1.1. world 계정은 [상시전투] 개시만 admin과 동일하게 허용한다
        # (배치는 이 명령 안에 [배치/이름/적군 N열]로 함께 실어 처리된다).
        # 그 외 admin 전용 커맨드([전투준비] 등)에는 접근할 수 없다.
        if is_world and admin_commands._RE_INVESTIGATION_BATTLE.search(text):
            result = admin_commands._cmd_investigation_battle(
                text, _mentioned_characters(state, acct, mentions), state, visibility
            )
            self._post_admin_result(result, status_id, acct, visibility, state)
            return

        # 1.5. 캐릭터 계정이 직접 [대련]/[결투]를 시작 — 상시전투와 달리 이
        # 둘은 admin 커맨드가 아니다.
        if acct in state.char_dict:
            prep_mode = None
            if admin_commands._RE_DUEL_PREP.search(text):
                prep_mode = PracticeBattleMode.DUEL
            elif admin_commands._RE_PRACTICE_PREP.search(text):
                prep_mode = PracticeBattleMode.PRACTICE
            if prep_mode is not None:
                expected_accts = [acct] + _mentioned_characters(state, acct, mentions)
                result = admin_commands._cmd_practice_prep(
                    expected_accts, state, visibility, prep_mode
                )
                self._post_admin_result(result, status_id, acct, visibility, state)
                return

        # 1.9. [NdM]만 단독으로 적은 멘션 — 시트를 읽지 않는 독립 굴림이라
        # 어떤 맥락(전투·준비·의뢰·상시조사 스레드)에서도 아래 분기보다 먼저
        # 처리한다. 다른 커맨드와 함께 적은 멘션은 그 커맨드를 가로채지 않도록
        # 기존 순서(14.5)로 넘긴다.
        dice_command = parse_dice_command(text)
        if dice_command is not None and count_bracket_groups(text) == 1:
            response, log_info = handle_dice(acct, *dice_command, state)
            reply_status = self._reply(status_id, acct, visibility, response)
            _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

        # 2. 대련/상시전투 준비 게시물 답글 (포지션 선언)
        practice = self._resolve_practice(acct, status_id, in_reply_to_id, state)
        if practice is not None and practice.prep_post_id != 0:
            ps = practice
            if ps.is_investigation:
                # 상시전투: [N열] 포지션 선언
                m = _RE_INVESTIGATION_DECLARATION.search(text)
                if m and acct in ps.expected_accts:
                    col_str = "".join(m.group(1).split())
                    try:
                        column = BattlefieldColumnIndex.from_str(col_str)
                    except ValueError:
                        self._reply(
                            status_id,
                            acct,
                            visibility,
                            f"◊ 입력된 열({col_str})을 인식할 수 없습니다. '1' 등 "
                            "숫자만 입력하거나, '2열' 등 '○열' 형식을 사용해 "
                            "주세요. 예: [2열]",
                        )
                        return
                    ps.declared[acct] = (SideType.SIDE_1, column)
                    logger.info("상시전투 포지션 선언: %s → 아군 %s", acct, column)
                    if ps.all_declared():
                        game_post_text = _start_investigation_battle(state, ps)
                        # 선언이 타래로 이어졌다면 마지막 선언 아래에 붙여야
                        # 스레드가 갈라지지 않는다.
                        new_post = self._post_practice_game_post(
                            ps,
                            game_post_text,
                            status_id,
                            _practice_post_mention_accts(ps),
                            ended=False,
                        )
                        _register_practice(state, ps, new_post["id"], prep=False)
                        _update_practice_field_active_post(state, ps)
                    else:
                        _persist_practice_prep(state, ps)
            else:
                # 대련: [N팀/N열] 포지션 선언
                m = _RE_DECLARATION.search(text)
                if m and acct in ps.expected_accts:
                    side_str = m.group(1).strip()
                    if side_str not in ("1", "2"):
                        self._reply(
                            status_id,
                            acct,
                            visibility,
                            f"◊ 입력된 팀 번호({side_str})를 인식할 수 없습니다. "
                            "1팀 또는 2팀만 사용할 수 있습니다. 예: [1팀/2열]",
                        )
                        return
                    side = SideType.SIDE_1 if side_str == "1" else SideType.SIDE_2

                    col_str = m.group(2).strip()
                    try:
                        column = BattlefieldColumnIndex.from_str(col_str)
                    except ValueError:
                        self._reply(
                            status_id,
                            acct,
                            visibility,
                            f"◊ 입력된 열({col_str})을 인식할 수 없습니다. '1' 등 "
                            "숫자만 입력하거나, '2열' 등 '○열' 형식을 사용해 "
                            "주세요. 예: [1팀/2열]",
                        )
                        return

                    ps.declared[acct] = (side, column)
                    logger.info(
                        "대련 포지션 선언: %s → %s %s", acct, side.value, column
                    )
                    if ps.all_declared() and ps.teams_valid():
                        game_post_text = _start_practice_battle(state, ps)
                        # 선언이 타래로 이어졌다면 마지막 선언 아래에 붙여야
                        # 스레드가 갈라지지 않는다.
                        new_post = self._post_practice_game_post(
                            ps,
                            game_post_text,
                            status_id,
                            _practice_post_mention_accts(ps),
                            ended=False,
                        )
                        _register_practice(state, ps, new_post["id"], prep=False)
                        _update_practice_field_active_post(state, ps)
                    else:
                        # 아직 전원이 선언하지 않았거나 한 팀이 비어 있다 —
                        # 다음 선언을 기다리는 동안에도 상태를 남겨 둔다.
                        _persist_practice_prep(state, ps)
            return

        # 3. 대련/상시전투 진행 중 커맨드 (practice active post 답글)
        if practice is not None and practice.active_post_id is not None:
            ps = practice
            # 정산 게시물(game_post)에 참여자 전원을 멘션하려면 호출 전에
            # 미리 담아둬야 한다 — 전투가 이번 커맨드로 종료되면 ended=True로
            # 알려준다.
            practice_participants = _practice_post_mention_accts(ps)
            reply, calc_text, game_post, battle_log, ended = _handle_practice_command(
                acct, text, state, ps
            )
            if reply is None:
                # 대괄호 커맨드가 없는 답글(사담 등) — 조용히 무시한다.
                # 스레드는 그대로 남아 이후 정상 커맨드가 오면 이어진다.
                return
            reply_status, reply_tail = self._reply_with_calc(
                status_id,
                acct,
                visibility,
                reply,
                calc_text,
                mention_accts=(
                    _practice_mention_accts(ps, acct) if ps.is_investigation else None
                ),
            )
            _persist_battle_log(state, battle_log, str(reply_status["id"]))
            if game_post is not None:
                # 커맨드 답글 바로 뒤에 이어 붙여야 스레드가 갈라지지 않는다 —
                # 예전 라운드 공지에 다시 답글로 달면 커맨드 답글과 형제가 된다.
                # 알림은 바로 위 답글 작성자에게만 가므로, 참여자 전원이 받도록
                # 멘션을 명시적으로 붙인다.
                new_post = self._post_practice_game_post(
                    ps, game_post, reply_tail["id"], practice_participants, ended
                )
                if not ended:
                    _register_practice(state, ps, new_post["id"], prep=False)
                    _update_practice_field_active_post(state, ps)
            return

        # 4. 전투 준비 참전 신청 (bot 준비 게시물 스레드의 답글)
        if self._in_battle_prep_thread(acct, status_id, in_reply_to_id, state):
            if acct in state.char_dict and acct not in state.pending_participants:
                state.pending_participants.append(acct)
                logger.info("참전 신청: %s (%s)", acct, state.char_dict[acct].name)
            return

        # 5. 전투 중 캐릭터 커맨드 (active_phase_post_id 스레드의 답글)
        if self._in_main_battle_thread(acct, status_id, in_reply_to_id, state):
            # active_phase_post_id와 session은 항상 같이 산다(admin.py 참고).
            assert state.session is not None
            if count_bracket_groups(text) == 0:
                # 선언을 여러 답글로 나눠 쓰는 중의 사담 — 대련과 같이 무시한다.
                return
            response, calc_text, battle_log = handle_character_command(
                acct,
                text,
                state,
                state.session,
                str(state.preparation_status_id),
                log_sheets.FieldBattleType.MAIN,
                post_id=str(status_id),
            )
            reply_status, _ = self._reply_with_calc(
                status_id, acct, visibility, response, calc_text
            )
            _persist_battle_log(state, battle_log, str(reply_status["id"]))
            while state.session.joint_fail_notices:
                notice = state.session.joint_fail_notices.pop(0)
                self._reply(
                    normalize_post_id(notice.post_id),
                    notice.acct,
                    visibility,
                    notice.text,
                )
            return

        nc = state.noncombat

        # 6. 일일 의뢰 판정 답글 (봇이 의뢰를 알려준 포스트에 대한 답글) — 사이에
        # 주사위 굴림이나 사담이 끼어도 같은 스레드면 받는다.
        if self._in_daily_quest_thread(acct, status_id, in_reply_to_id, text, state):
            roll_command = parse_roll_command(text)
            if roll_command is not None:
                stat_name, keyword_boost = roll_command
                if keyword_boost:
                    # "+"를 조용히 무시하면 플레이어는 보정이 적용된 줄 안다.
                    self._reply(
                        status_id,
                        acct,
                        visibility,
                        "◊ 일일 의뢰 판정에는 키워드 보정을 사용할 수 없습니다.",
                    )
                    return
                response, log_info = handle_daily_quest_roll(acct, stat_name, state)
                reply_status = self._reply(status_id, acct, visibility, response)
                _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

        # 7/8. 상시조사 진행 중 답글 — 사이에 사담이 섞여도 스레드 조상을
        # 거슬러 올라가 같은 세션으로 인식한다.
        investigation_session, investigation_stage, investigation_is_direct = (
            self._resolve_investigation_session(acct, status_id, in_reply_to_id, state)
        )
        if investigation_session is None and _RE_ACCEPT.search(text):
            # [수락]은 세션 참여자가 아니어도 받는다 — 나중에 대화에 낀
            # 캐릭터가 입력해도 의뢰가 수주돼야 한다. 다른 단계(장소 선택 등)는
            # 그대로 참여자만 진행한다.
            outsiders = [
                session
                for session in nc.investigations.values()
                if not session.ended and acct not in session.accts
            ]
            if outsiders:
                found, stage, is_direct = self._resolve_investigation_session(
                    acct, status_id, in_reply_to_id, state, sessions=outsiders
                )
                if stage == "overview":
                    investigation_session = found
                    investigation_stage = stage
                    investigation_is_direct = is_direct
        if investigation_session is not None and investigation_stage == "menu":
            bracket_match = noncombat_commands._RE_BARE_BRACKET.search(text)
            if bracket_match:
                # [자율 탐사]도 같은 핸들러가 내부에서 분기해 처리한다.
                venue_name = bracket_match.group(1).strip()
                response, log_info = handle_investigation_venue_choice(
                    investigation_session, venue_name, state
                )
                post = self._reply(
                    status_id,
                    acct,
                    visibility,
                    response,
                    mention_accts=investigation_session.accts,
                )
                _persist_noncombat_log(state, log_info, str(post["id"]))
                finalize_investigation_overview_post(
                    investigation_session, post["id"], state
                )
                return
            # 장소 커맨드가 없는 답글(사담 등)은 세션을 유지한 채 아래 다른
            # 커맨드 인식을 계속 시도한다 — world 인계는 [자율 탐사]로만 한다.

        if (
            investigation_session is not None
            and investigation_stage == "overview"
            and _RE_ACCEPT.search(text)
        ):
            assert in_reply_to_id is not None  # 세션이 잡혔다면 답글이다.
            participants = self._quest_accept_participants(
                investigation_session, acct, in_reply_to_id, mentions, state
            )
            response, log_info = handle_investigation_accept(
                investigation_session, participants, state
            )
            reply_status = self._reply(
                status_id, acct, visibility, response, mention_accts=participants
            )
            _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

        # 9. [판정/스탯] — 독립 판정 (어떤 맥락에서도 사용 가능).
        # [판정+/스탯]이면 키워드 보정이 붙는다. [NdM]을 함께 적었으면 두 결과를
        # 한 답글로 보낸다.
        roll_command = parse_roll_command(text)
        if roll_command is not None:
            stat_name, keyword_boost = roll_command
            response, log_info = handle_roll(
                acct,
                stat_name,
                state,
                keyword_boost=keyword_boost,
                target=self._find_roll_target(in_reply_to_id),
            )
            log_infos = [log_info]
            if dice_command is not None and acct in state.noncombat_char_dict:
                dice_response, dice_log_info = handle_dice(acct, *dice_command, state)
                response = f"{dice_response}\n{response}"
                log_infos.insert(0, dice_log_info)
            reply_status = self._reply(status_id, acct, visibility, response)
            for info in log_infos:
                _persist_noncombat_log(state, info, str(reply_status["id"]))
            return

        # 10. [의뢰] — 일일 의뢰 시작
        if _RE_DAILY_QUEST_START.search(text):
            response, log_info = handle_daily_quest_start(acct, state)
            post = self._reply(status_id, acct, visibility, response)
            _persist_noncombat_log(state, log_info, str(post["id"]))
            finalize_daily_quest_mid(acct, post["id"], state)
            return

        # 11. [상시조사] — 상시조사 메뉴. 발신자와 멘션된 캐릭터 전원이 한
        # 세션을 공유한다.
        if _RE_INVESTIGATION_START.search(text):
            investigation_accts = [acct] + _mentioned_characters(state, acct, mentions)
            response, log_info = handle_investigation_start(investigation_accts, state)
            post = self._reply(
                status_id,
                acct,
                visibility,
                response,
                mention_accts=investigation_accts,
            )
            _persist_noncombat_log(state, log_info, str(post["id"]))
            finalize_investigation_menu_post(investigation_accts, post["id"], state)
            return

        # 12. [아이템명(/대상)(/개수)] — 비전투 아이템 사용. 접두어 없이
        # 아이템명으로 바로 시작하므로 다른 키워드 커맨드와 겹치지 않도록
        # 전부 확인한 뒤 최후순위로 검사한다.
        bare_item_args = parse_bare_item_command(text, state)
        if bare_item_args:
            item_name, target_name, count = bare_item_args
            response, log_info = handle_use_item(
                acct, item_name, target_name, count, state
            )
            reply_status = self._reply(status_id, acct, visibility, response)
            _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

        # 13. [양도/아이템/대상(/개수)] — 비전투 아이템 양도
        transfer_item_args = parse_transfer_item_args(text)
        if transfer_item_args:
            item_name, target_name, count = transfer_item_args
            response, log_info = handle_transfer_item(
                acct, item_name, target_name, count, state
            )
            reply_status = self._reply(status_id, acct, visibility, response)
            _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

        # 14. [가방] — 소지금/아이템 확인 (어떤 맥락에서도 사용 가능)
        if _RE_BAG.search(text):
            response, log_info = handle_bag(acct, state)
            reply_status = self._reply(status_id, acct, visibility, response)
            _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

        # 14.5. [NdM] — 다른 대괄호와 함께 적었지만 위 커맨드 어디에도 걸리지
        # 않은 독립 굴림 (단독이면 1.9에서 이미 처리됨)
        if dice_command is not None:
            response, log_info = handle_dice(acct, *dice_command, state)
            reply_status = self._reply(status_id, acct, visibility, response)
            _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

        # 15. 의뢰 개요 게시물에 대한 그 외의 "직속" 답글([수락]도 아니고
        # 위의 다른 커맨드에도 매칭되지 않음) — 의뢰를 받지 않고 떠난
        # 것으로 안내(세션 종료). 스레드 조상으로만 연결된 답글(사담)은
        # 여기서도 무시해 세션을 유지한다 — [수락]이 나중에 올 수 있으므로.
        if (
            investigation_session is not None
            and investigation_stage == "overview"
            and investigation_is_direct
        ):
            response, log_info = handle_investigation_decline(
                investigation_session, state
            )
            reply_status = self._reply(
                status_id,
                acct,
                visibility,
                response,
                mention_accts=investigation_session.accts,
            )
            _persist_noncombat_log(state, log_info, str(reply_status["id"]))
            return

    def _post_admin_result(
        self,
        result: AdminCommandResult,
        status_id: int,
        acct: str,
        visibility: str,
        state: "BotState",
    ) -> None:
        """AdminCommandResult를 실제 게시물로 발행한다.

        Admin 커맨드(handle_admin_command)뿐 아니라, 캐릭터가 직접 시작하는
        [대련]처럼 같은 AdminCommandResult 셰이프를 반환하는 다른 진입점에서도
        재사용한다."""
        if not result.reply_text:
            # reply_text가 비면 game_post_text를 단일 답글로 보낸다. 이 경로도
            # 계산식을 반영해야 한다 — 무시하면 종료 정산의 계산식이 통째로
            # 사라진다.
            if result.game_post_text is not None:
                prep = result.practice_to_register
                mention_accts = (
                    _practice_mention_accts(prep, acct) if prep is not None else None
                )
                post = self._reply(
                    status_id,
                    acct,
                    visibility,
                    result.game_post_text,
                    mention_accts=mention_accts,
                )
                _apply_game_post_side_effects(state, result, post["id"])
                self._post_calc_followups(
                    post["id"],
                    None,
                    result.game_post_calc_text,
                    prefix=self._mention_prefix(status_id, acct, mention_accts),
                )
        else:
            # 필드 시트 이미지는 아래 페이즈 게시물에만 첨부한다.
            if result.post_as_new_status:
                reply_status = self._status_post(
                    _truncate(result.reply_text), visibility="public"
                )
            else:
                reply_status, _ = self._reply_with_calc(
                    status_id,
                    acct,
                    visibility,
                    result.reply_text,
                    result.calc_text,
                )
            _persist_battle_log(state, result.battle_log, str(reply_status["id"]))
            for extra_log in result.battle_logs:
                _persist_battle_log(state, extra_log, str(reply_status["id"]))

            if result.set_preparation_post:
                state.preparation_status_id = reply_status["id"]

            # 페이즈 게시물. 시트 렌더링은 admin.py의 각 핸들러가 이미 했으므로
            # 여기서는 캡처만 한다.
            if result.game_post_text is not None:
                game_media_ids = (
                    self._capture_field_media_ids(state)
                    if result.attach_field_image
                    else []
                )
                post_text = result.game_post_text
                # 캡처가 실패했을 때만 필드 현황을 텍스트로 대체한다.
                if (
                    result.attach_field_image
                    and not game_media_ids
                    and state.session is not None
                ):
                    post_text = f"{post_text}\n\n{state.session.context}"
                # 캐릭터가 많으면 500자를 넘을 수 있다 — 뒷부분을 잘라내지 않고
                # 계산식과 동일하게 줄 단위로 나눠 스레드로 이어 보낸다.
                chunks = _split_for_post(post_text, 0)
                new_post = self._status_post(
                    chunks[0], media_ids=game_media_ids or None
                )
                for chunk in chunks[1:]:
                    new_post = self._status_post(chunk, in_reply_to_id=new_post["id"])
                _apply_game_post_side_effects(state, result, new_post["id"])
                self._post_calc_followups(
                    new_post["id"], None, result.game_post_calc_text
                )

        if result.admin_dm_text:
            # 공개 게시물과 별개로, admin에게만 알려야 하는 내용(시트 설정
            # 오류 등)을 DM으로 보낸다.
            try:
                self._status_post(
                    f"@{ADMIN_MASTODON_ID} {result.admin_dm_text}",
                    visibility="direct",
                )
            except Exception:
                logger.exception("admin DM 전송 실패")

    def _mention_prefix(
        self, in_reply_to_id: int, acct: str, mention_accts: Optional[list[str]]
    ) -> str:
        """답글 맨 앞의 멘션. 웹 UI에서 답글을 달 때와 같이 원 게시물의
        작성자, 그 게시물의 멘션 순으로 스레드 참여자 전원을 멘션하고,
        mention_accts는 그 뒤에 덧붙인다."""
        thread = self._reply_mentions.get(in_reply_to_id, [acct])
        accts = [
            a
            for a in dict.fromkeys([*thread, *(mention_accts or [])])
            if a != self._bot_acct
        ]
        return "".join(f"@{a} " for a in accts)

    def _reply(
        self,
        in_reply_to_id: int,
        acct: str,
        visibility: str,
        text: str,
        media_ids: Optional[list] = None,
        mention_accts: Optional[list[str]] = None,
    ) -> dict:
        """답글을 보낸다. 계산식이 길어 한 게시물 길이 한도를 넘으면
        truncate로 뒷부분을 잘라내지 않고, 줄 단위로 나눈 여러 게시물을
        서로 답글로 이어붙인 스레드로 보낸다. 반환값은 그 스레드의 마지막
        게시물 status dict — 이 답글에 이어지는 후속 게시물(다음 라운드
        공지 등)이 스레드 맨 끝에 달리게 하기 위함이다.

        멘션은 _mention_prefix()가 정한다. mention_accts는 스레드 참여자가
        아니어도 결과를 알려야 할 계정(대련 참여자 전원 등)이다."""
        mention_prefix = self._mention_prefix(in_reply_to_id, acct, mention_accts)
        chunks = _split_for_post(text, len(mention_prefix))
        status = self._status_post(
            f"{mention_prefix}{chunks[0]}",
            in_reply_to_id=in_reply_to_id,
            visibility=visibility,
            media_ids=media_ids or None,
        )
        for chunk in chunks[1:]:
            status = self._status_post(
                f"{mention_prefix}{chunk}",
                in_reply_to_id=status["id"],
                visibility=visibility,
            )
        return status

    def _reply_with_calc(
        self,
        in_reply_to_id: int,
        acct: str,
        visibility: str,
        text: str,
        calc_text: str,
        media_ids: Optional[list] = None,
        mention_accts: Optional[list[str]] = None,
    ) -> tuple[dict, dict]:
        """계산식(calc_text)이 없으면 평범한 답글 하나만 보낸다.

        있으면 게시물을 둘로 나누는 대신, CW(content warning) 게시물 하나로
        합쳐 보낸다 — 본문(text, 결과 요약)은 spoiler_text로 넣어 항상 바로
        보이게 하고, 계산식은 그 게시물의 (접었다 펴는) 본문으로 넣는다.
        Mastodon의 글자수 제한은 spoiler_text와 본문 길이를 합산해서
        적용되므로, 계산식이 길어 한 게시물에 안 들어가면 truncate하지
        않고 spoiler_text에 "(1/2)"처럼 번호를 매긴 여러 게시물로 나눠
        순서대로 이어 보낸다.

        반환값은 (첫 게시물, 마지막 게시물) status dict다. 커맨드 로그는 첫
        게시물을 가리키고, 이어지는 공지는 마지막 게시물에 달아야 같은
        게시물에 답글이 둘 달려 스레드가 갈라지지 않는다.

        멘션(@계정)은 spoiler_text에 넣어도 실제 멘션으로 파싱되지 않아
        상대방에게 알림이 가지 않으므로, 반드시 본문(계산식) 쪽에 넣는다.

        `spoiler_text`는 실측 결과 본문(status)과 별개로 그 자체가 500자
        한도를 갖는다(합산 500자 제한과는 별도). 매 답글에 필드 보드
        텍스트가 덧붙어 `text`가 그 자체로 500자를 넘어가면
        한 게시물로 합칠 수 없으므로, 그 경우엔 본문을 평범한 답글로
        먼저 보내고 계산식만 별도의 CW 후속 게시물로 이어 붙인다."""
        if not calc_text:
            status = self._reply(
                in_reply_to_id, acct, visibility, text, media_ids, mention_accts
            )
            return status, status

        mention_prefix = self._mention_prefix(in_reply_to_id, acct, mention_accts)
        # spoiler_text에 " (N/N)" 접미사가 붙을 수 있어, 먼저 접미사 없이
        # 나눠 조각 수를 가늠한 뒤 그 길이만큼 예산을 줄여 다시 나눈다.
        provisional_chunks = _split_for_post(calc_text, len(mention_prefix) + len(text))
        suffix_len = (
            len(f" ({len(provisional_chunks)}/{len(provisional_chunks)})")
            if len(provisional_chunks) > 1
            else 0
        )
        # Mastodon은 spoiler_text와 본문을 합쳐 한도를 센다. 본문 자리에는 멘션
        # 접두어와 계산식이 들어가므로, 접두어를 빼고 재면 한도 근처의 text에서
        # 422가 나고, 계산식 자리가 거의 없으면 몇 글자짜리 조각이 쏟아진다.
        if (
            len(mention_prefix) + len(text) + suffix_len
            > _MAX_POST_LENGTH - _MIN_CALC_CHUNK_LENGTH
        ):
            return self._reply_then_calc_followup(
                in_reply_to_id,
                acct,
                visibility,
                text,
                calc_text,
                media_ids,
                mention_accts,
            )

        calc_chunks = (
            _split_for_post(calc_text, len(mention_prefix) + len(text) + suffix_len)
            if suffix_len
            else provisional_chunks
        )

        multiple = len(calc_chunks) > 1

        def _spoiler(i: int) -> str:
            return f"{text} ({i}/{len(calc_chunks)})" if multiple else text

        first_status = self._status_post(
            f"{mention_prefix}{calc_chunks[0]}",
            in_reply_to_id=in_reply_to_id,
            visibility=visibility,
            media_ids=media_ids or None,
            spoiler_text=_spoiler(1),
        )
        last_status = first_status
        for i, chunk in enumerate(calc_chunks[1:], start=2):
            last_status = self._status_post(
                f"{mention_prefix}{chunk}",
                in_reply_to_id=last_status["id"],
                visibility=visibility,
                spoiler_text=_spoiler(i),
            )
        return first_status, last_status

    def _reply_then_calc_followup(
        self,
        in_reply_to_id: int,
        acct: str,
        visibility: str,
        text: str,
        calc_text: str,
        media_ids: Optional[list] = None,
        mention_accts: Optional[list[str]] = None,
    ) -> tuple[dict, dict]:
        """`_reply_with_calc`의 폴백: 본문(text)이 그 자체로 spoiler_text
        한도(500자)를 넘어 한 게시물로 합칠 수 없을 때, 본문을 평범한 답글로
        먼저 보내고 계산식을 별도의 CW(spoiler_text="계산식") 후속
        게시물로 이어 붙인다. 반환값은 `_reply_with_calc`와 같다."""
        reply_status = self._reply(
            in_reply_to_id, acct, visibility, text, media_ids, mention_accts
        )
        last_status = self._post_calc_followups(
            reply_status["id"],
            visibility,
            calc_text,
            prefix=self._mention_prefix(in_reply_to_id, acct, mention_accts),
        )
        return reply_status, last_status or reply_status

    def _post_practice_game_post(
        self,
        ps: PracticeBattleState,
        game_post: str,
        in_reply_to_id: int,
        mention_accts: list[str],
        ended: bool,
    ) -> dict:
        """대련/상시전투 진행 공지를 올리고, 진행 중이면 버프/디버프 목록을
        "버프 목록" CW 후속 게시물로 이어 붙인다. 반환값은 공지 본문의 마지막
        게시물 status dict다."""
        prefix = _practice_mention_prefix(mention_accts)
        post: dict = {"id": in_reply_to_id}
        for chunk in _split_for_post(game_post, len(prefix)):
            post = self._status_post(
                f"{prefix}{chunk}",
                visibility=ps.visibility,
                in_reply_to_id=post["id"],
            )
        if not ended:
            self._post_calc_followups(
                post["id"],
                ps.visibility,
                ps.context.format_status_summary(),
                prefix=prefix,
                label="버프 목록",
            )
        return post

    def _post_calc_followups(
        self,
        in_reply_to_id: int,
        visibility: Optional[str],
        calc_text: str,
        prefix: str = "",
        label: str = "계산식",
    ) -> Optional[dict]:
        """계산식(calc_text)이 있으면 spoiler_text="계산식"을 붙인 CW
        게시물로 in_reply_to_id에 답글로 이어 보낸다. 계산식이 길어 한
        게시물에 안 들어가면 truncate하지 않고 "계산식(1)", "계산식(2)"...
        로 번호를 매긴 여러 게시물로 나눠 순서대로 이어 보낸다.

        `visibility`가 None이면(부모 게시물도 visibility를 명시하지 않고
        계정 기본값을 따르는 경우) 이 후속 게시물도 동일하게 visibility
        인자 자체를 생략해 계정 기본값을 따르게 한다.

        `prefix`는 매 조각 앞에 반복해서 붙일 멘션 접두어다. 스레드 안에서는
        바로 앞 게시물과 같은 멘션을 넘긴다 — 봇 게시물에 이어 단 답글은
        멘션이 없으면 봇 자신에게만 달린 글이 되어 참여자에게 알림이 가지
        않는다. 본 전투 페이즈 게시물처럼 스레드 밖 공지면 빈 문자열이다.

        반환값은 마지막으로 올린 게시물이고, 올린 것이 없으면 None이다."""
        if not calc_text:
            return None
        # Mastodon은 spoiler_text와 본문을 합쳐 한도를 센다. 조각 수는 나눠 봐야
        # 알 수 있으므로 번호 자리를 늘 비워 둔다.
        calc_chunks = _split_for_post(calc_text, len(prefix) + len(f"{label}(99)"))
        multiple = len(calc_chunks) > 1
        reply_to = in_reply_to_id
        calc_status: Optional[dict] = None
        for i, chunk in enumerate(calc_chunks, start=1):
            spoiler = f"{label}({i})" if multiple else label
            post_kwargs: dict = {"in_reply_to_id": reply_to, "spoiler_text": spoiler}
            if visibility is not None:
                post_kwargs["visibility"] = visibility
            calc_status = self._status_post(f"{prefix}{chunk}", **post_kwargs)
            reply_to = calc_status["id"]
        return calc_status


def _mentioned_characters(
    state: "BotState", acct: str, mentions: Optional[list[str]]
) -> list[str]:
    """참여자를 등록하는 커맨드([대련]/[결투]/[상시전투]/[상시조사])의
    참여 대상 — 발신자를 뺀, 그 게시물에 멘션된 캐릭터 계정. 스레드의 다른
    게시물은 보지 않는다."""
    return [
        m for m in dict.fromkeys(mentions or []) if m != acct and m in state.char_dict
    ]


def _practice_thread_posts(ps: PracticeBattleState) -> set[int]:
    """스레드 조상에 하나라도 있으면 그 세션의 스레드로 보는 게시물들.

    field_id(전투 개시 게시물)는 세션 내내 고정이라 스레드 어느 위치에서든
    조상으로 잡힌다. 아직 시작 전(field_id 미확정)이거나 페이즈가 막 넘어간
    직후를 위해 prep/active 게시물도 함께 본다.

    id는 `normalize_post_id()`로 맞춘다 — 게시물 id는 Mastodon.py가 문자열
    계열로, field_id는 시트에서 읽은 문자열로 들어와 그대로는 서로, 또 스레드
    조상과 비교되지 않는다. 시작 후의 prep_post_id(0)는 게시물이 아니므로
    뺀다 — 넣으면 "가장 오래된 세션 게시물"이 0이 되어 조상 탐색이 스레드
    루트까지 내려간다.
    """
    posts = {
        normalize_post_id(post)
        for post in (ps.active_post_id, ps.prep_post_id, ps.field_id)
        if post
    }
    return {post for post in posts if isinstance(post, int) and post > 0}


def _practice_mention_accts(ps: PracticeBattleState, sender: str) -> list[str]:
    """발신자의 게시물에 답하는 봇 게시물 맨 앞에 멘션할 계정. admin이 대신
    입력했다면 그 답글은 admin에게도 가야 하므로 발신자도 넣는다."""
    return list(dict.fromkeys([*_practice_post_mention_accts(ps), sender]))


def _practice_post_mention_accts(ps: PracticeBattleState) -> list[str]:
    """라운드 전환·종료 같은 진행 공지에 멘션할 계정.

    상시전투의 적군은 world가 프록시로 조작하는데 world는 참여
    대상(expected_accts)이 아니라, 넣지 않으면 적 차례가 와도 알림을 받지
    못한다."""
    if ps.is_investigation:
        return list(dict.fromkeys([WORLD_MASTODON_ID, *ps.expected_accts]))
    return list(ps.expected_accts)


def _practice_mention_prefix(participants: list[str]) -> str:
    """대련/상시전투 참여자 멘션 텍스트를 만든다. 정산(라운드 전환/종료)
    게시물은 바로 위 답글(캐릭터 커맨드에 대한 봇의 응답)에 이어 붙는
    별도 게시물이라, 명시적으로 멘션하지 않으면 그 답글 작성자를 제외한
    나머지 참여자는 알림을 받지 못한다."""
    if not participants:
        return ""
    return " ".join(f"@{a}" for a in participants) + " "


def _field_board(ps: PracticeBattleState) -> str:
    """대련/상시전투 필드 위치 보드. 버프/디버프 목록은 길어지면 게시물
    길이 한도를 넘기므로 보드에 싣지 않고 접은 후속 게시물로 따로 보낸다
    (`_post_practice_game_post`).

    대련은 "1팀"/"2팀"으로 진영 헤더가 바뀌고, 팀 번호 순서와 어긋나지
    않게 "1팀"을 먼저 출력한다(ally_first)."""
    return ps.context.format_position_board(
        ally_label=ps.side_label(SideType.SIDE_1),
        enemy_label=ps.side_label(SideType.SIDE_2),
        ally_first=not ps.is_investigation,
        compact_columns=True,
    )


def _winner_roster_text(ps: PracticeBattleState, winner: Optional[SideType]) -> str:
    """승자 팀 명단을 "(이름1, 이름2)" 형식으로 반환한다. 승자가 없으면
    (동점) 빈 문자열."""
    if winner is None:
        return ""
    names = [char.id.name for char in ps.context.get_side_characters(winner)]
    if not names:
        return ""
    return f" ({', '.join(names)})"


def _mover_label(ps: PracticeBattleState, side: Optional[SideType]) -> str:
    """행동 차례 안내용 진영 라벨을 "1팀 - 이름1, 이름2" 형식으로 만든다.

    팀 이름만 알리면 지금 누가 커맨드를 입력해야 하는지 각자 자기 팀을
    다시 확인해야 한다 — 특히 팀당 인원이 여럿이면 헷갈리므로 명단을
    함께 붙인다. 명단을 만들 수 없으면(전멸 직후 등) 팀 이름만 쓴다."""
    label = ps.side_label(side)
    if side is None:
        return label
    names = [char.id.name for char in ps.context.get_side_characters(side)]
    if not names:
        return label
    return f"{label} - {', '.join(names)}"


def _pending_actors_text(ps: PracticeBattleState) -> str:
    """커맨드 답글에 덧붙일 "아직 누구를 기다리는 중인지" 안내."""
    pending = ps.pending_actors()
    if not pending:
        return ""
    return "\n\n◊ 남은 선언: " + ", ".join(char_id.name for char_id in pending)


def _practice_round_end_text(ps: PracticeBattleState) -> str:
    """직전 ps.end_round()에서 일어난 라운드 종료 처리(DoT/HoT, 자동 탈락)를
    라운드 전환/종료 게시물에 실을 텍스트로 만든다. 발동한 게 없으면 빈 문자열.

    대련 계열 게시물에는 계산식을 접어 둘 CW 후속 게시물이 없으므로, 전투
    종료 정산과 같은 형식(format_log_entry_block)으로 계산식까지 본문에 함께
    담는다. 이 줄이 없으면 플레이어는 라운드가 넘어갈 때 체력이 줄어든 것만
    보고 이유를 알 수 없다."""
    blocks = [
        format_log_entry_block(
            ps.context,
            ps.manager.get_last_round_end_log_entries(),
            "라운드 종료 처리",
        ),
        format_eliminated_characters(ps.manager.get_last_eliminated_characters()),
    ]
    return "\n\n".join(block for block in blocks if block)


def _run_battle_end_hooks(
    state: "BotState",
    ps: PracticeBattleState,
    applied_to: Optional[CharacterId] = None,
) -> tuple[list[BattleLogEntry], list[str]]:
    """전투 종료 시점 버프 훅([잔여 대가] 등, BuffBase.on_battle_end())을 돌리고
    (엔트리, 안내 블록)을 반환한다. 결투면 그 결과를 실제 체력으로 옮긴다.
    양 팀이 모두 살아 있을 때는 **반드시 ps.winner() 호출보다 먼저 불러야
    한다** — 이 훅으로 바뀐 HP가 승패 판정에도 반영돼야 하기 때문이다. `applied_to`를 주면 그 캐릭터의 버프만
    처리한다(자진 기권)."""
    battle_end_entries = ps.context.on_battle_end(applied_to)
    if ps.is_duel_match:
        return _move_battle_end_hp_to_sheet(state, ps, battle_end_entries)
    return battle_end_entries, []


def _format_battle_end_block(
    ps: PracticeBattleState, entries: list[BattleLogEntry], notices: list[str]
) -> str:
    body, _calc = format_battle_end_log_entries(ps.context, entries)
    return "\n\n".join(block for block in [body, *notices] if block)


def _settle_retiree_battle_end(
    state: "BotState", ps: PracticeBattleState, char_id: CharacterId
) -> tuple[list[BattleLogEntry], list[str]]:
    """[탈락]으로 필드에서 내리기 직전에, 그 캐릭터의 전투 종료 처리([잔여
    대가] 등)를 치른다.

    필드에서 빠지면 그 캐릭터에게 걸린 버프도 함께 사라지므로, 여기서 치르지
    않으면 기권자만 전투 종료 처리를 피해 간다. 실제 체력이 걸린 결투/상시전투만
    대상이다 — 대련은 기권자의 임시 체력이 승패에도 쓰이지 않는다.

    결투는 기권 시점 피해를 `record_retirement()`로 남긴 **뒤에** 불러야 한다 —
    이 처리로 깎이는 양은 실제 체력으로 따로 옮기므로, 피해 정산에 다시 잡히면
    두 번 치른다. 상시전투는 바뀐 체력을 필드에서 빠지기 전에 시트에 쓴다
    (`sheet_hp_changes()`는 필드에 있는 캐릭터만 본다)."""
    if not ps.mode.stakes_sheet_hp:
        return [], []
    entries, notices = _run_battle_end_hooks(state, ps, char_id)
    if ps.mode.uses_sheet_hp:
        _write_back_sheet_hp(state, ps)
    return entries, notices


def _duel_death_notice(name: str) -> str:
    return (
        f"◊ {escape_markdown(name)}의 체력이 0이 되어 사망 처리됩니다."
        " 이후 운명간섭 키워드가 공지되기 전까지 일시적으로 활동할 수 없습니다."
        f" @{WORLD_MASTODON_ID}"
    )


def _move_battle_end_hp_to_sheet(
    state: "BotState", ps: PracticeBattleState, entries: list[BattleLogEntry]
) -> tuple[list[BattleLogEntry], list[str]]:
    """결투의 전투 종료 처리로 생긴 캐릭터별 대미지/회복을 실제 체력에
    반영하고, 해당 엔트리를 실제 체력 기준(`※`)으로 바꿔 (엔트리, 안내 블록)을
    반환한다.

    결투에서 전투 종료 처리는 이긴 쪽에게도 남는 대가라, 임시 체력에서만
    깎이면 전투가 끝나는 순간 흔적 없이 사라진다. 다만 결투의 다른 대가(피해
    정산)와 같이 duel_settlement_damage_percent%만 옮긴다 — 같은 결투 안에서
    전투 중 피해는 절반, 전투 종료 처리는 전부로 치르면 기준이 갈린다."""
    entries = _scale_battle_end_entries_for_duel(entries)
    amounts: dict[str, int] = {}
    for entry in entries:
        if entry.value is None:
            continue
        if entry.kind == BattleLogEntryKind.DAMAGE:
            sign = -1
        elif entry.kind == BattleLogEntryKind.HEAL:
            sign = 1
        else:
            continue
        amounts[entry.target_name] = (
            amounts.get(entry.target_name, 0) + sign * entry.value
        )
    if not amounts:
        return entries, []

    changes, failed = log_sheets.apply_persistent_hp_amounts(
        state.spreadsheet, amounts, cache=state.sheet_cache
    )
    change_by_name = {change.name: change for change in changes}
    # 한 캐릭터에게 효과가 여럿 붙었으면 줄마다 그 시점의 실제 체력을 보여준다.
    running_hp = {
        change.name: change.curr_hp - change.applied_delta for change in changes
    }
    moved: list[BattleLogEntry] = []
    for entry in entries:
        change = change_by_name.get(entry.target_name)
        if (
            change is None
            or entry.value is None
            or entry.kind
            not in (
                BattleLogEntryKind.DAMAGE,
                BattleLogEntryKind.HEAL,
            )
        ):
            moved.append(entry)
            continue
        sign = -1 if entry.kind == BattleLogEntryKind.DAMAGE else 1
        running_hp[change.name] = max(
            0, min(change.max_hp, running_hp[change.name] + sign * entry.value)
        )
        moved.append(
            dataclasses.replace(
                entry,
                hp_after=running_hp[change.name],
                max_hp=change.max_hp,
                hp_is_persistent=True,
            )
        )
        persistent = ps.context.persistent_hp.get(CharacterId(change.name))
        if persistent is not None:
            persistent.curr_hp = change.curr_hp

    notices = [
        _duel_death_notice(change.name) for change in changes if change.curr_hp == 0
    ]
    if failed:
        notices.append(
            "⚠️ 다음 캐릭터의 전투 종료 처리를 실제 체력에 반영하지 못했습니다."
            " 관리자가 직접 확인해 주세요: "
            + ", ".join(escape_markdown(name) for name in failed)
        )
    return moved, notices


def _scale_battle_end_entries_for_duel(
    entries: list[BattleLogEntry],
) -> list[BattleLogEntry]:
    """대미지/회복 엔트리의 수치를 duel_settlement_damage_percent%(내림)로
    줄인다."""
    percent = game_config().duel_settlement_damage_percent
    scaled: list[BattleLogEntry] = []
    for entry in entries:
        if entry.value is None or entry.kind not in (
            BattleLogEntryKind.DAMAGE,
            BattleLogEntryKind.HEAL,
        ):
            scaled.append(entry)
            continue
        value = entry.value * percent // 100
        if value <= 0:
            continue
        label = "대미지" if entry.kind == BattleLogEntryKind.DAMAGE else "회복"
        roll_display = (
            f"{entry.roll_display} × {percent}%"
            if entry.roll_display is not None
            else None
        )
        scaled.append(
            dataclasses.replace(
                entry,
                value=value,
                result=f"{label} {value}",
                roll_display=roll_display,
            )
        )
    return scaled


def _apply_duel_damage_settlement(
    state: "BotState", ps: PracticeBattleState, damage_taken: dict[str, int]
) -> str:
    """결투 참가자 전원(승패 무관)의 실제 체력을 각자 이 결투에서 받은 임시
    체력 피해의 duel_settlement_damage_percent%만큼 깎고, 그 결과를 전투 중
    결과 줄과 같은 형식의 블록으로 반환한다(받은 피해가 없으면 빈 문자열).

    `damage_taken`은 전투 종료 처리 **전에** 떠 둔 값이어야 한다 — 그 처리로
    깎인 임시 체력은 _move_battle_end_hp_to_sheet()가 이미 실제 체력으로
    옮겼으므로, 뒤에 뜨면 같은 피해를 두 번 치른다."""
    percent = game_config().duel_settlement_damage_percent
    amounts = {
        name: -(damage * percent // 100)
        for name, damage in damage_taken.items()
        if damage * percent // 100 > 0
    }
    changes, failed = log_sheets.apply_persistent_hp_amounts(
        state.spreadsheet, amounts, cache=state.sheet_cache
    )

    entries = []
    dead_names = []
    for change in changes:
        persistent = ps.context.persistent_hp.get(CharacterId(change.name))
        if persistent is not None:
            persistent.curr_hp = change.curr_hp
        entries.append(
            BattleLogEntry(
                target_name=change.name,
                kind=BattleLogEntryKind.DAMAGE,
                result=f"대미지 {-change.applied_delta}",
                value=-change.applied_delta,
                hp_after=change.curr_hp,
                max_hp=change.max_hp,
                hp_is_persistent=True,
            )
        )
        if change.curr_hp == 0:
            dead_names.append(change.name)

    blocks = [format_log_entry_block(ps.context, entries, "결투 피해 정산")]
    blocks += [_duel_death_notice(name) for name in dead_names]
    if failed:
        blocks.append(
            "⚠️ 다음 캐릭터의 실제 체력 반영에 실패했습니다. 관리자가 직접"
            " 확인해 주세요: " + ", ".join(escape_markdown(name) for name in failed)
        )
    return "\n\n".join(block for block in blocks if block)


def _start_investigation_battle(state: "BotState", ps: PracticeBattleState) -> str:
    """상시전투 포지션 선언 완료 후 아군을 배치하고 첫 라운드 게시 문자열을 반환한다."""
    errors = _place_declared_characters(state, ps)

    mover_label = _mover_label(ps, ps.first_mover)
    game_post = (
        f"◊ 상시전투 시작\n"
        f"{_round_limit_text(ps)}\n\n"
        f"[{ps.round_n}라운드] 선공: {mover_label}\n"
        f"{_PRACTICE_PHASE_GUIDE}\n\n"
        f"{_field_board(ps)}"
    )
    if errors:
        game_post += "\n\n⚠️ 오류:\n" + "\n".join(errors)
    return game_post


def _place_declared_characters(state: "BotState", ps: PracticeBattleState) -> list[str]:
    """선언된 포지션대로 배치하고 첫 라운드를 연다. 배치 오류 문구를 돌려준다.

    시작 공지 게시가 실패하면 세션은 준비 단계로 남아 다음 선언이 이 함수를
    다시 부른다. 그때는 이미 배치와 라운드 개시가 끝나 있으므로, 마지막 선언
    위치로 옮기기만 한다.
    """
    already_begun = ps.round_n > 0
    errors: list[str] = []
    for acct, (side, column) in ps.declared.items():
        data = state.char_dict.get(acct)
        if data is None:
            errors.append(f"{acct}의 캐릭터를 찾을 수 없습니다.")
            continue
        char_id = CharacterId(data.name)
        try:
            if char_id not in ps.context.characters:
                ps.context.add_character(data, side, column)
            elif ps.context.get_side(char_id) == side:
                # 다시 넣으면 "전투 시작" 트리거로 받은 효과가 사라진다.
                if ps.context.find_character_position(char_id) != column:
                    ps.context.move_character_to(char_id, column)
            else:
                ps.context.remove_character(char_id)
                ps.context.add_character(data, side, column)
        except CommandValidationError as e:
            errors.append(str(e))

    if already_begun:
        _upsert_practice_field_row(
            state, ps, phase_value=ps.phase.value if ps.phase else ""
        )
    else:
        _begin_practice_rounds(state, ps)
    return errors


def _round_limit_text(ps: PracticeBattleState) -> str:
    if ps.round_limit is None:
        return "라운드 상한: 없음"
    return f"라운드 상한: {ps.round_limit}라운드"


def _begin_practice_rounds(state: "BotState", ps: PracticeBattleState) -> None:
    """배치가 끝난 대련/상시전투/결투의 첫 라운드를 연다."""
    if ps.mode.has_round_limit:
        ps.round_limit = max(3, 1 + len(ps.context.characters))
    else:
        ps.round_limit = None
    ps.field_id = str(ps.prep_post_id)
    # 배치가 끝난 뒤에 불러야 "전투 시작" 트리거 패시브가 전장 전체를
    # 볼 수 있다.
    ps.context.on_battle_start()
    ps.snapshot_initial_max_hp()
    ps.snapshot_roster()
    ps.start_round()
    _upsert_practice_field_row(
        state, ps, phase_value=ps.phase.value if ps.phase else ""
    )


def _start_practice_battle(state: "BotState", ps: PracticeBattleState) -> str:
    """대련/결투 포지션 선언 완료 후 전투를 시작하고 첫 라운드 게시 문자열을
    반환한다."""
    errors = _place_declared_characters(state, ps)

    mover_label = _mover_label(ps, ps.first_mover)
    game_post = (
        f"◊ {ps.mode.value} 시작\n"
        f"{_round_limit_text(ps)}\n\n"
        f"[{ps.round_n}라운드] 선공: {mover_label}\n"
        f"{_PRACTICE_PHASE_GUIDE}\n\n"
        f"{_field_board(ps)}"
    )
    if errors:
        game_post += "\n\n⚠️ 오류:\n" + "\n".join(errors)
    return game_post


def _finish_practice_battle(
    state: "BotState",
    ps: PracticeBattleState,
    phase_value: str,
    round_end_text: str = "",
    retiree_battle_end: tuple[list[BattleLogEntry], list[str]] = ([], []),
) -> str:
    """대련/상시전투/결투를 종료하고 종료 게시물 텍스트를 만든다. ps는 이
    함수가 끝나면 state.practices에서 제거된 상태다.


    `round_end_text`는 이 전투가 정상적으로 라운드를 닫은 뒤(라운드 상한
    도달 등) 끝났을 때 그 라운드 종료 처리 결과다 — 종료 게시물이 마지막
    라운드의 정산을 삼켜 버리지 않도록 함께 싣는다.

    `retiree_battle_end`는 이 전투를 끝낸 [탈락]의 기권자가 필드에서 빠지기
    전에 치른 전투 종료 처리 결과다(`_settle_retiree_battle_end()`) — 나머지
    참가자의 처리와 한 블록에 싣는다."""
    assert ps.active_post_id is not None
    damage_taken, unknown_damage = (
        ps.temp_damage_taken() if ps.is_duel_match else ({}, [])
    )
    # 결투의 전투 종료 처리는 실제 체력에서 따로 치르고 결과 줄로 보여주므로,
    # 보드에는 그 처리로 깎이기 전의 임시 체력을 싣는다. 뒤에 그리면 실제
    # 체력에서는 절반만 빠지는 대가가 임시 체력에는 전부 빠진 채로 보인다.
    board = _field_board(ps) if ps.is_duel_match else None
    both_sides_alive = (
        ps.total_hp_by_side(SideType.SIDE_1) > 0
        and ps.total_hp_by_side(SideType.SIDE_2) > 0
    )
    retiree_entries, retiree_notices = retiree_battle_end
    if both_sides_alive:
        entries, notices = _run_battle_end_hooks(state, ps)
        winner = ps.winner()
    else:
        # 한쪽이 쓰러져 승부가 이미 났다. 승자는 전투 종료 처리 전에 정해
        # 둔다 — 뒤에 정하면 이긴 쪽이 남은 대가로 함께 쓰러져 무승부가 된다.
        winner = ps.winner()
        entries, notices = (
            _run_battle_end_hooks(state, ps) if ps.mode.stakes_sheet_hp else ([], [])
        )
    battle_end_body = _format_battle_end_block(
        ps, [*retiree_entries, *entries], [*retiree_notices, *notices]
    )
    settlement_body = _apply_duel_damage_settlement(state, ps, damage_taken)
    if unknown_damage:
        settlement_body = "\n\n".join(
            block
            for block in (
                settlement_body,
                "⚠️ 다음 캐릭터는 이 결투에서 받은 피해를 알 수 없어 실제 체력에"
                " 반영하지 못했습니다. 관리자가 직접 확인해 주세요: "
                + ", ".join(escape_markdown(name) for name in unknown_damage),
            )
            if block
        )
    result_line = (
        f"승자: {ps.side_label(winner)}{_winner_roster_text(ps, winner)}"
        if winner is not None
        else "결과: 무승부"
    )
    body_blocks = [
        block
        for block in (
            round_end_text,
            board if board is not None else _field_board(ps),
            battle_end_body,
            settlement_body,
        )
        if block
    ]
    game_post = (
        f"◊ {ps.mode.value} 종료 ({ps.round_n}라운드)\n\n"
        f"{result_line}\n\n" + "\n\n".join(body_blocks)
    )
    _upsert_practice_field_row(state, ps, phase_value=phase_value, ended=True)
    state.practices.pop(normalize_post_id(ps.active_post_id), None)
    return game_post


def _finalize_practice_phase(
    state: "BotState", ps: PracticeBattleState, current_phase: PracticeRoundPhase
) -> tuple[Optional[str], bool]:
    """_advance_practice_phase()로 페이즈를 넘긴 뒤, 상시전투라면 그
    커맨드와 라운드/전투 종료 처리로 바뀐 체력을 시트에 반영한다."""
    result = _advance_practice_phase(state, ps, current_phase)
    _write_back_sheet_hp(state, ps)
    return result


def _write_back_sheet_hp(state: "BotState", ps: PracticeBattleState) -> None:
    """상시전투 양 진영의 전장 체력을 "캐릭터"/"에너미" 시트에 쓴다."""
    names = ps.sheet_hp_changes()
    if not names:
        return
    written = log_sheets.write_back_character_hp(
        state.spreadsheet, ps.context, names, cache=state.sheet_cache
    )
    # 쓰지 못한 캐릭터는 기록하지 않고 남겨, 다음 커맨드 때 다시 시도한다.
    for name in written:
        char = ps.context.characters.get(CharacterId(name))
        # 필드에 없으면 체력 0으로 탈락한 것이다.
        ps.written_sheet_hp[name] = char.status.curr_hp if char is not None else 0


def _advance_practice_phase(
    state: "BotState", ps: PracticeBattleState, current_phase: PracticeRoundPhase
) -> tuple[Optional[str], bool]:
    """대련/상시전투에서 커맨드 하나(캐릭터 본인 답글 또는 admin/world
    프록시)가 처리된 직후 호출한다 — 다음 페이즈/라운드로 전환하거나
    전투를 종료하고, 그 안내 게시물 텍스트를 만든다.

    캐릭터 본인 경로(_handle_practice_command)와 프록시 경로
    (_handle_practice_proxy_command)가 완전히 동일한 전환 로직을
    공유해야 한다 — 그렇지 않으면 계정이 없어 프록시로만 조작 가능한
    에너미가 마지막으로 행동하는 페이즈에서 라운드가 영원히 멈춘다.

    반환값: (game_post_text_or_None, ended). game_post가 None이면 그 팀에
    아직 선언하지 않은 캐릭터가 남았다는 뜻 — 페이즈와 active_post_id를
    그대로 둬서 남은 캐릭터들이 같은 게시물에 이어 답글을 달게 한다.
    ended=True면 ps가 이미 state.practices에서 제거된 상태다."""
    assert ps.active_post_id is not None  # 호출측이 이미 확인함

    hp1 = ps.total_hp_by_side(SideType.SIDE_1)
    hp2 = ps.total_hp_by_side(SideType.SIDE_2)
    side_wiped = hp1 == 0 or hp2 == 0

    # 한쪽이 전멸했다면 남은 팀원의 선언을 기다릴 이유가 없다 — 그 자리에서
    # 라운드를 닫고 종료한다.
    if not side_wiped and ps.pending_actors():
        return None, False

    if current_phase == PracticeRoundPhase.FIRST_MOVER_ACTION:
        if side_wiped:
            # 한쪽이 쓰러져 끝난 라운드는 닫지 않는다 — end_round()를 돌리면
            # 이긴 쪽이 자기에게 걸린 DoT에 함께 쓰러져 무승부가 된다.
            return _finish_practice_battle(state, ps, current_phase.value), True

        ps.advance_to_second_mover()
        second_label = _mover_label(ps, ps.second_mover)
        game_post = (
            f"◊ [{ps.round_n}라운드] 후공: {second_label}\n"
            f"{_PRACTICE_PHASE_GUIDE}\n\n"
            f"{_field_board(ps)}"
        )
        return game_post, False

    # SECOND_MOVER_ACTION
    if side_wiped:
        # 선공 페이즈와 같은 이유로, 승부가 난 라운드는 닫지 않는다.
        return _finish_practice_battle(state, ps, current_phase.value), True

    ps.end_round()
    round_end_text = _practice_round_end_text(ps)
    # end_round()에서 DoT나 탈락이 일어날 수 있어 HP를 다시 계산한다 —
    # 그 전 값을 쓰면 라운드 종료 시점의 전멸을 놓친다.
    hp1 = ps.total_hp_by_side(SideType.SIDE_1)
    hp2 = ps.total_hp_by_side(SideType.SIDE_2)

    round_limit_reached = ps.round_limit is not None and ps.round_n >= ps.round_limit
    if hp1 == 0 or hp2 == 0 or round_limit_reached:
        return (
            _finish_practice_battle(state, ps, current_phase.value, round_end_text),
            True,
        )

    ps.start_round()
    mover_label = _mover_label(ps, ps.first_mover)
    game_post = (
        f"◊ [{ps.round_n}라운드] 선공: {mover_label}\n"
        f"{_PRACTICE_PHASE_GUIDE}\n\n"
        f"{_field_board(ps)}"
    )
    if round_end_text:
        # 지난 라운드의 정산을 먼저 보여준 뒤 다음 라운드를 연다.
        game_post = f"{round_end_text}\n\n{game_post}"
    return game_post, False


def _apply_practice_keyword_cost(
    state: "BotState",
    ps: PracticeBattleState,
    char_id: CharacterId,
    command: CharacterCommand,
) -> str:
    """결투/상시전투에서 키워드 보정을 쓴 커맨드의 대가와 사용 기록을 시트에
    반영한다(실패 안내 문구를 반환하며, 반영할 게 없거나 성공하면 빈 문자열).

    결투의 전장은 임시 체력 대신 실제 체력을 깎아 두기만 하므로
    (PracticeBattlefieldContext.pay_keyword_cost_hp), 그 값을 시트에 옮기는 것은
    봇 계층의 몫이다. 상시전투는 대가가 전장 체력(=실제 체력)에서 빠지고
    _write_back_sheet_hp()가 다른 체력 변동과 함께 시트에 쓰므로, 여기서는
    사용 기록만 남긴다. 이미 커맨드가 처리된 뒤라 실패를 위로 던지면 답글
    자체가 사라지므로, write_back_changed_hp()와 같이 흡수하고 알리기만
    한다."""
    if not any(part.keyword_boost for part in command.parts):
        return ""
    if ps.mode.uses_sheet_hp:
        mark_keyword_used_if_needed(state, char_id, command)
        return ""
    if not ps.is_duel_match:
        return ""
    persistent = ps.context.persistent_hp.get(char_id)
    if persistent is None:
        return ""
    try:
        update_character_curr_hp(
            state.spreadsheet,
            char_id.name,
            persistent.curr_hp,
            cache=state.sheet_cache,
        )
    except Exception:
        logger.exception("결투 키워드 보정 대가 반영 실패: %s", char_id.name)
        return (
            "⚠️ 키워드 보정 대가(실제 체력 소모) 반영에 실패했습니다."
            " 관리자에게 문의해 주세요."
        )
    mark_keyword_used_if_needed(state, char_id, command)
    return ""


def _handle_practice_proxy_command(
    text: str,
    state: "BotState",
    acct: str,
    *,
    session: Optional[PracticeBattleState],
) -> tuple[
    Optional[str],
    str,
    Optional[str],
    list[log_sheets.BattleCommandLog],
    bool,
    Optional[PracticeBattleState],
]:
    """대련/상시전투 중 admin/world가 계정이 없는 캐릭터(주로 에너미)의
    커맨드를 프록시로 대신 입력한다. text에서 "(◊ )이름 [커맨드]" 패턴을
    모두 찾아, `session`의 참가자로 해석되는 줄을 위에서부터 차례로
    처리한다 — 한 페이즈는 그 팀 전원이 선언해야 넘어가므로, 계정 없는
    에너미가 여럿이면 한 게시물에 줄을 나눠 한꺼번에 넣을 수 있어야 한다.

    `session`은 호출측이 **스레드로** 정해서 넘긴다
    (_resolve_practice_for_proxy). None이면 이 게시물이 어느 대련/상시전투
    스레드에도 속하지 않는다는 뜻이라 아무 줄도 처리하지 않는다 — 이름만으로
    세션을 고르면 종료되지 않은 세션이 다른 전장의 프록시를 조용히 가져간다.
    한 게시물이 서로 다른 세션을 동시에 진행시킬 수 없는 것도 같은 이유다
    (어느 쪽 active_post_id로 정산 게시물을 이을지 정할 수 없다).

    캐릭터 본인 답글 경로(_handle_practice_command)와 동일하게, 각 커맨드
    처리 직후 _finalize_practice_phase로 페이즈 전환을 판정한다(그 팀 전원이
    선언을 마쳤을 때만 실제로 넘어간다).

    반환값: (reply_text_or_None, calc_text, game_post_text_or_None,
    battle_logs, ended, ps_or_None). ps가 None이면 처리한 줄이 없다는 뜻 —
    호출측은 기존 admin 라우팅(본 전투 프록시 등)으로 넘어가야 한다. 여러
    줄을 처리한 경우 reply/calc는 빈 줄로 이어 붙이고 battle_logs에는
    줄마다 하나씩 담긴다."""
    ps: Optional[PracticeBattleState] = None
    reply_parts: list[str] = []
    calc_parts: list[str] = []
    battle_logs: list[log_sheets.BattleCommandLog] = []
    game_post: Optional[str] = None
    ended = False

    def _result() -> tuple[
        Optional[str],
        str,
        Optional[str],
        list[log_sheets.BattleCommandLog],
        bool,
        Optional[PracticeBattleState],
    ]:
        if ps is None:
            return None, "", None, [], False, None
        return (
            "\n\n".join(reply_parts),
            "\n\n".join(calc_parts),
            game_post,
            battle_logs,
            ended,
            ps,
        )

    if session is None:
        return _result()

    for m in admin_commands._RE_PROXY.finditer(text):
        char_name, cmd_str = m.group(1).strip(), m.group(2).strip()
        resolved = session.context.resolve_character_id(CharacterId(char_name))
        if resolved not in session.context.characters:
            # 이 스레드의 참가자가 아닌 이름은 이 세션의 커맨드가 아니다.
            continue
        ps, char_id = session, resolved
        if ended:
            # 앞선 줄에서 전투가 이미 끝났다 — 남은 줄은 처리할 대상이 없다.
            reply_parts.append(f"◊ {char_id.name}: 전투가 이미 종료되었습니다.")
            continue

        current_phase = ps.phase
        if current_phase is None:
            reply_parts.append("◊ 커맨드를 입력할 수 있는 타이밍이 아닙니다.")
            continue

        field_id = ps.field_id
        round_n = ps.round_n

        try:
            command = parse_character_command(char_id, cmd_str, ps.context)
            if command is None:
                reply_parts.append("◊ 커맨드 형식을 인식할 수 없습니다.")
                continue
            result = ps.manager.process_command(command)
            entries = [
                entry
                for part_result in result.part_results
                for entry in part_result.log_entries
            ]
            battle_logs.append(
                log_sheets.BattleCommandLog(
                    field_id=field_id,
                    round_n=round_n,
                    phase=current_phase.value,
                    battle_type=_practice_battle_type(ps),
                    command_text=cmd_str,
                    mastodon_id=acct,
                    entries=entries,
                )
            )
            reply_text, calc_text = format_battle_reply(
                ps.context, char_id, result.part_results
            )
            keyword_warning = _apply_practice_keyword_cost(state, ps, char_id, command)
            if keyword_warning:
                reply_text += f"\n{keyword_warning}"
        except CommandValidationError as e:
            battle_logs.append(
                log_sheets.BattleCommandLog(
                    field_id=field_id,
                    round_n=round_n,
                    phase=current_phase.value,
                    battle_type=_practice_battle_type(ps),
                    command_text=cmd_str,
                    mastodon_id=acct,
                    error_trace=traceback.format_exc(),
                )
            )
            reply_parts.append(f"◊ {e}")
            continue

        reply_parts.append(reply_text)
        if calc_text:
            calc_parts.append(calc_text)
        new_game_post, ended = _finalize_practice_phase(state, ps, current_phase)
        if new_game_post is not None:
            game_post = new_game_post

    # 페이즈가 넘어갔다면 pending_actors()는 다음 페이즈 명단이다.
    if ps is not None and not ended and game_post is None:
        pending_text = _pending_actors_text(ps).strip()
        if pending_text:
            reply_parts.append(pending_text)

    return _result()


def _handle_practice_command(
    acct: str, text: str, state: "BotState", ps: PracticeBattleState
) -> tuple[
    Optional[str], str, Optional[str], Optional[log_sheets.BattleCommandLog], bool
]:
    """
    대련/상시전투 중 캐릭터 커맨드를 처리한다.
    반환값: (reply_text_or_None, calc_text, game_post_text_or_None,
    battle_log_or_None, ended)

    reply_text가 None이면 대괄호 커맨드 자체가 없는 답글(사담 등)이었다는
    뜻이다 — 호출측은 아무 것도 게시하지 않고 조용히 무시해야 한다. calc_text가
    비어 있지 않으면 호출측이 spoiler_text="계산식" 후속 게시물로 이어 보낸다.
    ended가 True면 이 커맨드로 대련/상시전투가 종료되어 ps가 state.practices에서
    이미 제거되었다는 뜻이다 — 호출측은 game_post를 새 active_post_id로 다시
    등록하면 안 된다.
    """
    assert ps.active_post_id is not None  # 호출측이 이미 확인함

    if acct not in state.char_dict:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", "", None, None, False

    char_data = state.char_dict[acct]
    char_id = CharacterId(char_data.name)

    if char_id not in ps.context.characters:
        return "◊ 해당 캐릭터는 현재 필드에 배치되지 않았습니다.", "", None, None, False

    if _RE_PRACTICE_RETIRE.search(text):
        # 탈락은 턴 순서와 무관한 자진 기권 커맨드라, 선공/후공 페이즈
        # 검증(manager.process_command)을 거치지 않고 즉시 처리한다.
        retire_phase = ps.phase
        side = ps.context.get_side(char_id)
        ps.record_retirement(char_id)
        retiree_battle_end = _settle_retiree_battle_end(state, ps, char_id)
        removed = ps.context.force_remove_character(char_id)
        reply_text = format_eliminated_characters(removed)
        battle_log = log_sheets.BattleCommandLog(
            field_id=ps.field_id,
            round_n=ps.round_n,
            phase=retire_phase.value if retire_phase is not None else "",
            battle_type=_practice_battle_type(ps),
            command_text=text,
            mastodon_id=acct,
        )

        if ps.total_hp_by_side(side) > 0:
            # 같은 편에 남은 캐릭터가 있으면 전투는 계속된다. 다만 기권한
            # 캐릭터가 이번 페이즈의 마지막 미선언자였을 수 있으므로, 페이즈
            # 전환 판정을 한 번 태워야 라운드가 멈춰 서지 않는다.
            retiree_block = _format_battle_end_block(ps, *retiree_battle_end)
            if retiree_block:
                reply_text += f"\n\n{retiree_block}"
            if retire_phase is None:
                return reply_text, "", None, battle_log, False
            game_post, ended = _finalize_practice_phase(state, ps, retire_phase)
            if game_post is None:
                reply_text += _pending_actors_text(ps)
            return reply_text, "", game_post, battle_log, ended

        game_post = _finish_practice_battle(
            state,
            ps,
            retire_phase.value if retire_phase is not None else "",
            retiree_battle_end=retiree_battle_end,
        )
        # 상시전투는 남은 쪽의 전투 종료 처리로 바뀐 체력도 시트에 남아야
        # 한다 — 정상 종료 경로는 _finalize_practice_phase()가 쓴다.
        _write_back_sheet_hp(state, ps)
        return reply_text, "", game_post, battle_log, True

    current_phase = ps.phase
    if current_phase is None:
        return "◊ 커맨드를 입력할 수 있는 타이밍이 아닙니다.", "", None, None, False

    field_id = ps.field_id
    round_n = ps.round_n

    if count_bracket_groups(text) >= 2:
        return (
            "◊ 한 메시지에는 대괄호 커맨드를 하나만 입력할 수 있습니다. "
            "여러 스킬/아이템을 한 번에 쓰려면 '[스킬A/대상 - 스킬B]'처럼 "
            "하이픈으로 이어서 한 대괄호 안에 작성해 주세요.",
            "",
            None,
            None,
            False,
        )

    try:
        command = parse_character_command(char_id, text, ps.context)
        if command is None:
            # 대괄호 커맨드가 아예 없는 답글(사담 등) — 에러 없이 무시한다.
            return None, "", None, None, False
        result = ps.manager.process_command(command)
        entries = [
            entry
            for part_result in result.part_results
            for entry in part_result.log_entries
        ]
        battle_log = log_sheets.BattleCommandLog(
            field_id=field_id,
            round_n=round_n,
            phase=current_phase.value,
            battle_type=_practice_battle_type(ps),
            command_text=text,
            mastodon_id=acct,
            entries=entries,
        )
        reply_text, calc_text = format_battle_reply(
            ps.context, char_id, result.part_results
        )
        keyword_warning = _apply_practice_keyword_cost(state, ps, char_id, command)
        if keyword_warning:
            reply_text += f"\n{keyword_warning}"
    except CommandValidationError as e:
        battle_log = log_sheets.BattleCommandLog(
            field_id=field_id,
            round_n=round_n,
            phase=current_phase.value,
            battle_type=_practice_battle_type(ps),
            command_text=text,
            mastodon_id=acct,
            error_trace=traceback.format_exc(),
        )
        return f"◊ {e}", "", None, battle_log, False

    game_post, ended = _finalize_practice_phase(state, ps, current_phase)
    if game_post is None and not ended:
        # 페이즈가 아직 안 끝났다 — 같은 팀에서 누구를 더 기다리는지 알려준다.
        reply_text += _pending_actors_text(ps)
    return reply_text, calc_text, game_post, battle_log, ended


def _restore_daily_quest_mid_state(state: "BotState") -> int:
    """캐릭터 시트의 daily_quest_status_id 컬럼을 읽어, 봇 재기동으로
    사라진 NonCombatState.daily_quest_mid를 복원한다(finalize_daily_quest_mid
    참고 — 의뢰 판정 대기 중일 때만 이 컬럼이 채워져 있다). 반환값은
    복원된 건수.

    시트에서 읽은 문자열 id는 normalize_post_id()로 맞춘다 — 알림의
    in_reply_to_id도 같은 함수로 맞춰 비교하므로, 그대로 두면 라운드트립한
    값이 같은 게시물인데도 매칭에 실패한다."""
    restored = 0
    for acct, char_data in state.noncombat_char_dict.items():
        if not char_data.daily_quest_status_id:
            continue
        state.noncombat.daily_quest_mid[acct] = DailyQuestMidState(
            bot_reply_post_id=normalize_post_id(char_data.daily_quest_status_id)
        )
        restored += 1
    return restored


class _MarkdownMastodon(Mastodon):
    """봇 답글이 항상 마크다운으로 렌더링되도록 status_post()의 content_type
    기본값을 text/markdown으로 강제한다. Pleroma/Akkoma 계열이 아닌 인스턴스는
    이 파라미터를 무시하므로 안전하다."""

    def status_post(self, *args, **kwargs):
        kwargs.setdefault("content_type", "text/markdown")
        return super().status_post(*args, **kwargs)


def main() -> None:
    # 전투 데이터는 여기서 로드해도 금세 stale해지므로 세션 시작 시점에
    # load_battle_data()로 다시 읽는다. 다만 바로 아래 restore_all()이
    # 미종료 전투를 재구성할 때는 이 값이 곧 최신값이라 그대로 쓴다.
    (
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        inventory,
        char_dict,
        name_dict,
        noncombat_char_dict,
        spreadsheet,
        field_spreadsheet,
        log_spreadsheet,
    ) = load_all_data()
    state = BotState(
        char_dict=char_dict,
        name_dict=name_dict,
        noncombat_char_dict=noncombat_char_dict,
        spreadsheet=spreadsheet,
        field_spreadsheet=field_spreadsheet,
        log_spreadsheet=log_spreadsheet,
    )
    # 전투 복원보다 먼저 적용한다 — 복원이 이 수치로 배치 체력을 정한다.
    for problem in reload_game_config(state):
        logger.warning("config 시트: %s", problem)
    restored_daily_quest_count = _restore_daily_quest_mid_state(state)

    mastodon = _MarkdownMastodon(
        access_token=os.environ["MASTODON_ACCESS_TOKEN"],
        api_base_url=os.environ["MASTODON_API_BASE_URL"],
        # 기본값 300초는 알림 워커가 부르는 일반 API 요청에도 적용돼, 요청
        # 하나가 느리면 뒤에 쌓인 알림 처리가 그만큼 밀린다. 스트리밍 연결의
        # read timeout은 별도 상수라 이 값에 영향받지 않는다.
        request_timeout=30,
    )

    me = mastodon.me()
    logger.info("봇 시작: @%s", me["acct"])
    logger.info("등록된 캐릭터: %d명", len(char_dict))
    if restored_daily_quest_count:
        logger.info("일일 의뢰 진행 상태 복원: %d건", restored_daily_quest_count)

    try:
        restored_summaries = field_restore.restore_all(
            state, buff_dict, skill_dict, passive_skill_dict, item_dict, inventory
        )
    except Exception:
        logger.exception("전투 재기동 복원 중 오류가 발생했습니다")
        restored_summaries = []

    if restored_summaries:
        logger.info("재기동 복원: %d건", len(restored_summaries))
        summary_text = "\n".join(f"- {s}" for s in restored_summaries)
        try:
            mastodon.status_post(
                f"@{ADMIN_MASTODON_ID} ◊ 봇 재기동: 아래 전투를 이어서 진행합니다.\n{summary_text}",
                visibility="direct",
            )
        except Exception:
            logger.exception("재기동 복원 안내 DM 전송 실패")

    # run_async + reconnect_async를 켜면 연결이 끊겨도 백그라운드 스레드가
    # 재연결만 재시도하고 프로세스는 살아 있다. 기본값에는 재연결 로직이
    # 없어, 네트워크 순단 한 번에 프로세스가 죽고 시트 전체 재로드와
    # 미종료 전투 복원을 거치는 콜드 재시작을 한다.
    sheet_writer.install(sheet_writer.SheetWriter())
    admin_token = os.environ.get("MASTODON_ADMIN_ACCESS_TOKEN")
    if admin_token:
        bio_hp_sync.install(
            bio_hp_sync.BioHpSyncer(os.environ["MASTODON_API_BASE_URL"], admin_token)
        )
    listener = MastodonBotListener(mastodon, state, me["acct"])
    handle = mastodon.stream_user(
        listener,
        run_async=True,
        reconnect_async=True,
    )
    watchdog_thread = threading.Thread(
        target=listener.watchdog, args=(handle,), daemon=True
    )
    watchdog_thread.start()
    # 알림 처리를 스트리밍 읽기 스레드에서 분리하는 워커.
    notification_worker_thread = threading.Thread(
        target=listener._notification_worker, daemon=True
    )
    notification_worker_thread.start()
    while handle.is_alive():
        time.sleep(60)


if __name__ == "__main__":
    main()
