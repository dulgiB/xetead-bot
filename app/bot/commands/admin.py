import logging
import random
import re
import traceback
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Optional

from battle.core.command_calculator import build_buff_add_log_entry
from battle.core.commands.admin import (
    ADMIN_ID,
    ForceAddBuffByIdCommand,
    ForceRemoveBuffByIdCommand,
)
from battle.core.commands.define import RoundPhaseType
from battle.core.commands.models import (
    BattleLogEntry,
    BattleLogEntryKind,
    CommandPartProcessResult,
)
from battle.core.commands.parser import parse_character_command
from battle.core.joint_skill import dump_joint_state
from battle.exceptions import CommandValidationError
from battle.objects.buff.buff_base import BuffAddData
from battle.objects.define import (
    CHARACTER_PER_COLUMN,
    MAX_JOINT_MEMBER_COUNT,
    ActionType,
    BattlefieldColumnIndex,
    CombatStatType,
    FactionType,
)
from battle.core.charm_aura_container import charm_config_error
from battle.objects.field_effect.models import (
    FieldEffectSource,
    format_field_effect_turns,
)
from battle.objects.models import CharacterId
from battle.objects.passive_skill.models import (
    character_passive_config_error,
    field_effect_config_error,
)
from battle.objects.skill.models import keyword_config_error
from battle.practice.context import PracticeBattlefieldContext
from battle.practice.define import PracticeBattleMode, SideType
from battle.practice.round_manager import PracticeRoundManager
from spreadsheets.models.combat import resolve_sheet_character_name
from utils.name_matching import (
    normalize_name,
    same_character_name,
    whitespace_tolerant_literal,
)

from bot.battle_reply_text import (
    drop_intermediate_consecutive_moves,
    escape_markdown,
    format_battle_end_log_entries,
    format_battle_reply,
    format_eliminated_characters,
    format_final_hp_roster,
    format_round_end_log_entries,
    last_stackable_buff_add_entries,
    merge_damage_heal_lines,
    merge_stackable_buff_add_lines,
    with_persistent_hp_footnote,
)
from bot.commands.character import mark_keyword_used_if_needed
from bot.field_sheet_renderer import (
    CHARM_ROW_COUNT,
    render_public_field_sheet,
)
from bot.load_data import (
    find_unreachable_enemy_buffs,
    load_battle_data,
    load_character_skill_dict,
    load_enemy_skill_dict,
    reveal_declared_enemy_skills,
)
from bot.log_sheets import (
    BattleCommandLog,
    FieldBattleType,
    build_field_characters,
    sync_hp_from_sheet,
    upsert_field_row,
    write_back_changed_hp,
)
from bot.practice_state import PracticeBattleState
from bot.session import ATTACK_DICE_COUNT, BattleSession

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.objects.character.combat_character import CombatCharacter
    from bot.main import BotState
    from spreadsheets.models.combat import CombatCharacterDataFromSpreadsheet

logger = logging.getLogger(__name__)

# 내부 구현 detail이 담긴 예외 메시지는 그대로 노출하지 않고 이 문구로
# 통일한다. 전체 트레이스는 _log_system_error()가 서버 로그에만 남긴다.
_SYSTEM_ERROR_MESSAGE = "◊ 시스템 오류입니다."


def _log_system_error(action: str) -> None:
    """진행 중인 except 블록 안에서 호출해, action(예: '필드 시트 저장')이
    실패했다는 전체 트레이스를 서버 로그에 남긴다."""
    logger.exception("%s 실패", action)


_RE_BATTLE_PREP = re.compile(rf"\[{whitespace_tolerant_literal('전투준비')}]")
_RE_MANUAL_PLACE = re.compile(
    rf"\[{whitespace_tolerant_literal('배치')}\s*/\s*([^/\]]+?)\s*/\s*([^/\]]+)]"
)
_RE_FORCE_ELIMINATE = re.compile(
    rf"\[{whitespace_tolerant_literal('탈락')}\s*/\s*([^/\]]+?)]"
)
_RE_REFRESH_CHARACTER = re.compile(
    rf"\[{whitespace_tolerant_literal('스테이터스갱신')}\s*/\s*([^/\]]+?)\s*]"
)
_RE_FIELD_EFFECT_ADD = re.compile(
    rf"\[{whitespace_tolerant_literal('필드효과')}\s*/\s*([^/\]]+?)"
    r"(?:\s*/\s*([^/\]]+?))?\s*]"
)
_RE_FIELD_EFFECT_REMOVE = re.compile(
    rf"\[{whitespace_tolerant_literal('필드효과해제')}\s*/\s*([^/\]]+?)]"
)
_BUFF_ADD_KEYWORD = "버프부여"
_BUFF_REMOVE_KEYWORD = "버프해제"
_BUFF_KEYWORD_PATTERN = (
    rf"{whitespace_tolerant_literal(_BUFF_ADD_KEYWORD)}"
    rf"|{whitespace_tolerant_literal(_BUFF_REMOVE_KEYWORD)}"
)
# 캐릭터 커맨드처럼 "[버프부여/A/X - 버프해제/B/Y]"로 한 대괄호 안에 이어 쓴다.
_RE_FORCE_BUFF = re.compile(rf"\[\s*(?:{_BUFF_KEYWORD_PATTERN})\s*/[^\[\]]*]")
_RE_FORCE_BUFF_PART = re.compile(
    rf"^\s*(?P<keyword>{_BUFF_KEYWORD_PATTERN})\s*/\s*(?P<target>[^/]+?)"
    rf"\s*/\s*(?P<buff>[^/]+?)\s*(?:/\s*(?P<giver>[^/]+?)\s*)?$"
)
_RE_BATTLE_START = re.compile(rf"\[{whitespace_tolerant_literal('전투개시')}]")
_RE_BATTLE_NAME = re.compile(r"「(.+?)」")
_RE_PHASE = re.compile(rf"\[{whitespace_tolerant_literal('진행')}]")
_RE_CONTINUE = re.compile(rf"\[{whitespace_tolerant_literal('전투속행')}]")
_RE_END = re.compile(rf"\[{whitespace_tolerant_literal('전투종료')}]")
_RE_INVESTIGATION_BATTLE = re.compile(rf"\[{whitespace_tolerant_literal('상시전투')}]")
_RE_PRACTICE_PREP = re.compile(rf"\[{whitespace_tolerant_literal('대련')}]")
_RE_DUEL_PREP = re.compile(rf"\[{whitespace_tolerant_literal('결투')}]")
_RE_PROXY = re.compile(
    r"^\s*(?:◊\s*)?([^\[\]\n]+?)\s+(\[[^\[\]\n]+])\s*$", re.MULTILINE
)
# "[판정: 선착 1인, 55분까지]"처럼 콜론을 쓰는 안내문 표기. admin이 이 표기를
# 쓰면서 봇을 실수로 멘션해도 오류를 내지 않고 조용히 무시하기 위한 것이다.
_RE_JUDGE_ANNOUNCE = re.compile(rf"\[{whitespace_tolerant_literal('판정')}\s*:[^\]]*]")


_VALID_COLUMNS = [
    BattlefieldColumnIndex.COL1,
    BattlefieldColumnIndex.COL2,
    BattlefieldColumnIndex.COL3,
    BattlefieldColumnIndex.COL4,
    BattlefieldColumnIndex.COL5,
    BattlefieldColumnIndex.COL6,
    BattlefieldColumnIndex.COL7,
]


@dataclass
class AdminCommandResult:
    reply_text: str
    game_post_text: Optional[str] = None
    # True이면 reply 자체의 status_id를 preparation_status_id로 저장한다
    set_preparation_post: bool = False
    # True이면 game_post_text의 post_id를 practice.prep_post_id로 저장한다
    set_practice_prep_from_game_post: bool = False
    # 프록시 커맨드로 캐릭터 커맨드가 정산된 경우의 로그_전투 기록용 자료.
    battle_log: Optional[BattleCommandLog] = None
    # 한 메시지에 여러 프록시 커맨드가 실린 경우 battle_log 대신 여기에 담는다.
    battle_logs: list[BattleCommandLog] = field(default_factory=list)
    # reply_text에서 분리된 계산식. 비어 있지 않으면 접힌(CW) 후속 게시물로
    # 이어 보낸다.
    calc_text: str = ""
    # game_post_text에 공개 필드 시트 이미지를 첨부한다(라운드 시작/종료).
    attach_field_image: bool = False
    # reply_text를 답글이 아니라 타임라인의 새 게시물로 올린다(전투 준비 공지 등).
    post_as_new_status: bool = False
    # 새 세션을 곧바로 state에 꽂지 않고 이 필드로 넘기는 이유는, 등록 키인
    # 게시물 id가 게시 완료 시점에야 정해지기 때문이다.
    practice_to_register: Optional["PracticeBattleState"] = None
    # game_post_text에서 분리된 계산식. game_post_text 자체는 이미지와 함께
    # 바로 보이는 본문으로 남아야 해서, calc_text처럼 같은 게시물의
    # spoiler_text에 합치지 않고 별도 CW 게시물로 뗀다.
    game_post_calc_text: str = ""
    # admin에게만 DM으로 조용히 보낸다 — 시트 설정 오류처럼 플레이어에게
    # 노출하면 안 되지만 admin은 알아야 하는 내용용.
    admin_dm_text: Optional[str] = None


def _dispatch_proxy_commands(
    text: str,
    run: Callable[[str, str], tuple[str, str, Optional[BattleCommandLog]]],
) -> Optional[AdminCommandResult]:
    """text에서 줄 단위로 "(◊ )이름 [커맨드]" 형태와 매칭되는 모든 프록시
    커맨드를 찾아 run()으로 하나씩 처리하고, 결과를 답글/계산식은 빈 줄로
    이어붙이고 battle_log는 battle_logs 리스트로 모아 하나의
    AdminCommandResult로 합친다. 매칭되는 줄이 하나도 없으면 None을
    반환해 호출측이 다음 분기로 넘어가게 한다."""
    matches = list(_RE_PROXY.finditer(text))
    if not matches:
        return None
    reply_parts = []
    calc_parts = []
    battle_logs = []
    for m in matches:
        reply_text, calc_text, battle_log = run(m.group(1).strip(), m.group(2).strip())
        reply_parts.append(reply_text)
        if calc_text:
            calc_parts.append(calc_text)
        if battle_log is not None:
            battle_logs.append(battle_log)
    return AdminCommandResult(
        "\n\n".join(reply_parts),
        battle_logs=battle_logs,
        calc_text="\n\n".join(calc_parts),
    )


def handle_admin_command(
    text: str,
    state: "BotState",
    acct: str = "",
    mentions: list[str] | None = None,
    visibility: str = "public",
    in_reply_to_id: Optional[int] = None,
) -> AdminCommandResult:
    """
    어드민 커맨드 텍스트를 파싱해 처리하고 AdminCommandResult를 반환한다.
    game_post_text가 None이 아니면 호출측에서 퍼블릭 게시물로 게시한다.

    `acct`는 이 커맨드를 입력한(멘션을 보낸) mastodon 계정 핸들이다 —
    프록시 커맨드(대신 입력)는 캐릭터 본인이 아니라 이 admin 계정이
    입력했다는 의미이므로, 로그_전투에는 캐릭터가 아닌 이 값이 기록된다.
    """
    if _RE_BATTLE_PREP.search(text):
        return _cmd_battle_prep(state)

    # [상시전투]는 같은 메시지에 [배치/...]를 함께 실을 수 있고 그 토큰을
    # 스스로 파싱하므로, 아래 _RE_MANUAL_PLACE보다 먼저 와야 한다. 순서가
    # 바뀌면 정상 사용법이 본 전투용 수동 배치로 잘못 라우팅된다.
    if _RE_INVESTIGATION_BATTLE.search(text):
        return _cmd_investigation_battle(text, mentions or [], state, visibility)

    if manual_place_matches := list(_RE_MANUAL_PLACE.finditer(text)):
        outcomes = [
            _cmd_manual_place(m.group(1).strip(), m.group(2).strip(), state)
            for m in manual_place_matches
        ]
        placed = [o.label for o in outcomes if o.ok]
        errors = [o.label for o in outcomes if not o.ok]
        reply_parts = []
        if placed:
            reply_parts.append("◊ 수동 배치: " + ", ".join(placed))
        reply_parts.extend(errors)
        return AdminCommandResult("\n".join(reply_parts))

    if force_eliminate_matches := list(_RE_FORCE_ELIMINATE.finditer(text)):
        replies = [
            _cmd_force_eliminate(m.group(1).strip(), state)
            for m in force_eliminate_matches
        ]
        return AdminCommandResult("\n".join(replies))

    if refresh_matches := list(_RE_REFRESH_CHARACTER.finditer(text)):
        refresh_outcomes = [
            _cmd_refresh_character(m.group(1).strip(), state) for m in refresh_matches
        ]
        if any(refreshed for refreshed, _ in refresh_outcomes):
            _save_main_field(state)
        return AdminCommandResult("\n".join(reply for _, reply in refresh_outcomes))

    # "필드효과해제"는 "필드효과" 패턴에도 걸리므로 해제를 먼저 본다.
    if remove_matches := list(_RE_FIELD_EFFECT_REMOVE.finditer(text)):
        replies = [
            _cmd_field_effect(m.group(1).strip(), state, remove=True)
            for m in remove_matches
        ]
        return AdminCommandResult("\n".join(replies))

    if add_matches := list(_RE_FIELD_EFFECT_ADD.finditer(text)):
        replies = [
            _cmd_field_effect(m.group(1).strip(), state, remove=False, turns=m.group(2))
            for m in add_matches
        ]
        return AdminCommandResult("\n".join(replies))

    if force_buff_matches := list(_RE_FORCE_BUFF.finditer(text)):
        part_strs = [
            part
            for m in force_buff_matches
            for part in m.group(0).strip()[1:-1].split("-")
        ]
        return AdminCommandResult(_cmd_force_buffs(part_strs, state))

    if _RE_BATTLE_START.search(text):
        name_match = _RE_BATTLE_NAME.search(text)
        battle_name = name_match.group(1).strip() if name_match else None
        return _cmd_battle_start(state, battle_name)

    if _RE_PHASE.search(text):
        return _cmd_advance_phase(state)

    if _RE_CONTINUE.search(text):
        return _cmd_continue_battle(state)

    if _RE_END.search(text):
        end_reply, end_calc = _cmd_end(state)
        return AdminCommandResult(end_reply, calc_text=end_calc)

    if result := _dispatch_proxy_commands(
        text, lambda name, cmd: _cmd_proxy(name, cmd, state, acct)
    ):
        return result

    if _RE_JUDGE_ANNOUNCE.search(text):
        return AdminCommandResult("")

    return AdminCommandResult("◊ 알 수 없는 관리자 커맨드입니다.")


# ---------------------------------------------------------------------------
# 개별 커맨드 핸들러
# ---------------------------------------------------------------------------


def _cmd_battle_prep(state: "BotState") -> AdminCommandResult:
    if state.session is not None:
        return AdminCommandResult("◊ 이미 진행 중인 전투가 있습니다.")

    (
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        inventory,
        state.char_dict,
        state.name_dict,
        state.noncombat_char_dict,
    ) = load_battle_data(state.spreadsheet, cache=state.sheet_cache)
    state.session = BattleSession(
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        inventory,
    )
    state.session.context.summon_roster_source = lambda: state.name_dict
    reply = "◊ 전투 준비\n\n참여를 희망하는 인원은 이곳에 답글을 남겨주세요."
    return AdminCommandResult(reply, set_preparation_post=True, post_as_new_status=True)


@dataclass
class _ManualPlaceOutcome:
    ok: bool
    # ok=True: "이름(진영 N열)" 형태의 짧은 라벨 — 호출측이 여러 건을 한 줄로
    # 모아 "◊ 수동 배치: A(...), B(...)"로 조립한다.
    # ok=False: 그대로 답글에 실을 완결된 "◊ ..." 오류 메시지.
    label: str


# 전투 중 배치는 아군이 아직 행동하지 않은 페이즈에서만 받는다 — 들어온
# 캐릭터가 그 라운드의 아군 행동부터 그대로 참여할 수 있어야 하기 때문이다.
_MID_BATTLE_PLACEMENT_PHASES = frozenset(
    {
        RoundPhaseType.ENEMY_PRE_ACTION,
        RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY,
    }
)


def _cmd_manual_place(
    name: str, faction_col_str: str, state: "BotState"
) -> _ManualPlaceOutcome:
    if state.session is None:
        return _ManualPlaceOutcome(
            False, "◊ 진행 중인 전투가 없습니다. 먼저 [전투 준비]를 입력하세요."
        )
    mid_battle_allowed = (
        state.session.started
        and state.session.current_phase in _MID_BATTLE_PLACEMENT_PHASES
    )
    if state.session.started and not mid_battle_allowed:
        return _ManualPlaceOutcome(
            False,
            "◊ 전투 중에는 적군 행동 선언 단계나 라운드 종료(다음 라운드 대기)"
            " 단계에서만 캐릭터를 배치할 수 있습니다.",
        )
    name = resolve_sheet_character_name(name, state.name_dict)
    if name not in state.name_dict:
        return _ManualPlaceOutcome(
            False, f"◊ 지정된 캐릭터({name})를 찾을 수 없습니다."
        )

    parts = faction_col_str.split()
    if len(parts) < 2:
        return _ManualPlaceOutcome(
            False,
            "◊ 캐릭터 배치는 [배치/(캐릭터 이름)/(진영) 0열] 형식을 따라야 합니다."
            " (예시: [배치/늑대/적군 3열])",
        )

    faction_str = parts[0]
    col_str = parts[1]

    try:
        faction = FactionType(faction_str)
    except ValueError:
        return _ManualPlaceOutcome(
            False,
            f"◊ 입력된 진영({faction_str})을 인식할 수 없습니다."
            " 진영은 '아군' 또는 '적군'이어야 합니다.",
        )

    try:
        column = BattlefieldColumnIndex.from_str(col_str)
    except ValueError:
        return _ManualPlaceOutcome(
            False,
            f"◊ 입력된 열({col_str})을 인식할 수 없습니다."
            " '1' 등 숫자만 입력하거나, '2열' 등 '○열' 형식을 사용해 주세요.",
        )

    label = f"{name}({faction.value} {column}열)"

    if mid_battle_allowed:
        try:
            state.session.add_character(state.name_dict[name], faction, column)
        except CommandValidationError as e:
            return _ManualPlaceOutcome(False, f"◊ {e}")

        try:
            upsert_field_row(
                state.spreadsheet,
                str(state.preparation_status_id),
                battle_type=FieldBattleType.MAIN,
                round_n=state.session.round_n,
                phase=state.session.current_phase.value,
                characters=build_field_characters(
                    state.session.context, include_hp=False
                ),
                meta=build_field_meta(state),
                cache=state.sheet_cache,
            )
        except Exception:
            _log_system_error("필드 시트 저장")

        try:
            render_public_field_sheet(
                state.field_spreadsheet,
                state.session.context,
                round_n=state.session.round_n,
                phase=state.session.current_phase.value,
                enemy_declared=state.session.manager.get_enemy_declared_commands(),
                ally_declared=state.session.manager.get_ally_declared_commands(),
                battle_name=state.session.name,
                cache=state.field_sheet_cache,
            )
        except Exception:
            _log_system_error("공개 필드 시트 실시간 갱신")

        return _ManualPlaceOutcome(True, label)

    state.pending_placements.append((name, faction, column))
    return _ManualPlaceOutcome(True, label)


def _cmd_force_eliminate(name: str, state: "BotState") -> str:
    """`[탈락/이름]` — 아군은 체력이 0이 되어도 라운드 종료 시 자동으로는
    필드에서 제거되지 않으므로(`BattlefieldContext._remove_eliminated_characters()`
    참고), admin이 명시적으로 사망/이탈 처리할 때 쓴다. 진영 제한은 두지
    않는다 — 적군을 서사적으로 조기 퇴장시키는 용도로도 쓸 수 있다."""
    if state.session is None or not state.session.started:
        return "◊ 진행 중인 전투가 없습니다."

    char_id = state.session.context.resolve_character_id(CharacterId(name))
    if char_id not in state.session.context.characters:
        return f"◊ 지정한 캐릭터({name})는 전투에 참여하고 있지 않습니다."

    removed = state.session.context.force_remove_character(char_id)
    _save_main_field(state)
    return format_eliminated_characters(removed)


def _save_main_field(state: "BotState") -> None:
    """페이즈 전환 없이 전장이 바뀐 admin 커맨드 뒤에 필드 DB 행과 공개
    "필드" 시트를 갱신한다. 실패해도 커맨드 자체는 이미 적용됐으므로 로그만
    남긴다. 진행 중인 본 전투가 없으면 아무것도 하지 않는다."""
    if state.session is None or not state.session.started:
        return
    try:
        upsert_field_row(
            state.spreadsheet,
            str(state.preparation_status_id),
            battle_type=FieldBattleType.MAIN,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            characters=build_field_characters(state.session.context, include_hp=False),
            meta=build_field_meta(state),
            cache=state.sheet_cache,
        )
    except Exception:
        _log_system_error("필드 시트 저장")

    try:
        render_public_field_sheet(
            state.field_spreadsheet,
            state.session.context,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            enemy_declared=state.session.manager.get_enemy_declared_commands(),
            ally_declared=state.session.manager.get_ally_declared_commands(),
            battle_name=state.session.name,
            cache=state.field_sheet_cache,
        )
    except Exception:
        _log_system_error("공개 필드 시트 실시간 갱신")


def _cmd_refresh_character(name: str, state: "BotState") -> tuple[bool, str]:
    """`[스테이터스 갱신/이름]` — 배치 때 한 번 복사해 두는 스탯·스킬·패시브를 지금
    "캐릭터"/"에너미" 시트 값으로 다시 맞춘다. 시트는 멘션마다 새로 읽으므로
    (`reload_char_data()`) `state.name_dict`가 곧 최신 값이다.

    체력은 `sync_hp_from_sheet()`와 같은 기준으로 들인다 — 봇이 마지막으로
    읽거나 쓴 값과 시트가 다를 때만 채택한다. 전장 체력과 비교하면 시트
    쓰기가 실패해 낡은 값이 남은 캐릭터의 정산된 대미지가 되돌려진다.

    본 전투 전용이다 — 대련/결투는 임시 체력으로 싸워 시트 스탯을 그대로
    들이면 안 되고, 상시전투도 같은 세션 구조를 쓰지 않는다."""
    if state.session is None or not state.session.started:
        return False, "◊ 진행 중인 전투가 없습니다."

    context = state.session.context
    char_id = context.resolve_character_id(CharacterId(name))
    if char_id not in context.characters:
        return (
            False,
            f"◊ 지정한 캐릭터({escape_markdown(name)})는 전투에 참여하고 있지 않습니다.",
        )
    data = state.name_dict.get(char_id.name)
    if data is None:
        return (
            False,
            f"◊ 시트에서 캐릭터({escape_markdown(char_id.name)})를 찾을 수 없습니다.",
        )

    character = context.characters[char_id]
    before = _refresh_summary(character)
    try:
        context.refresh_character_data(char_id, data)
    except CommandValidationError as e:
        return (
            False,
            f"◊ {escape_markdown(char_id.name)}의 스테이터스를 갱신하지 못했습니다: {e}",
        )

    if data.curr_hp is not None:
        known_hp = state.session.sheet_hp.get(char_id.name)
        state.session.sheet_hp[char_id.name] = data.curr_hp
        if known_hp is not None and known_hp != data.curr_hp:
            character.status.curr_hp = max(
                0, min(data.curr_hp, character.status[CombatStatType.MAX_HP])
            )

    after = _refresh_summary(character)
    # 비교는 실제 값으로 하되, 갱신 후 체력 숨김이 켜져 있으면 표시만 가린다 —
    # admin 답글도 원 게시물의 공개 범위를 따르므로 공개될 수 있다. 숨김을
    # 막 켠 경우 갱신 전 값을 보여주면 그 자리에서 체력이 드러난다.
    shown_before, shown_after = dict(before), dict(after)
    if character.hide_hp:
        shown_before["체력"] = shown_after["체력"] = character.hp_text
    changes = [
        f"{label} {shown_before[label]} → {shown_after[label]}"
        + (" (다음 라운드부터)" if label == "턴당 코스트" else "")
        for label in after
        if before[label] != after[label]
    ]
    name = escape_markdown(char_id.name)
    if not changes:
        return True, f"◊ {name}의 스테이터스에 바뀐 값이 없습니다."
    return True, f"◊ {name}의 스테이터스를 다음과 같이 갱신합니다.\n" + "\n".join(
        f"▹ {escape_markdown(change)}" for change in changes
    )


def _refresh_summary(character: "CombatCharacter") -> dict[str, str]:
    """[스테이터스 갱신] 답글에 바뀐 항목만 보여주기 위한 전후 비교용 스냅샷."""
    status = character.status
    passive_ids = sorted(
        {wrapper.id for wrapper in character.field.passive_wrappers_of(character.id)}
    )
    return {
        "공격력": str(status[CombatStatType.ATK]),
        "체력": f"{status.curr_hp}/{status[CombatStatType.MAX_HP]}",
        "사거리": str(status[CombatStatType.RANGE]),
        "마법 저항": status.magic_resistance_type.value,
        "공격 형태": "마법" if status.is_magic_attacker else "물리",
        "턴당 코스트": str(status[CombatStatType.COST_PER_TURN]),
        "부활": str(status.revival_count),
        "스킬": ", ".join(skill.data.id for skill in character.skills) or "없음",
        "패시브": ", ".join(passive_ids) or "없음",
        "체력 숨김": "켜짐" if character.hide_hp else "꺼짐",
    }


def _cmd_field_effect(
    name: str, state: "BotState", *, remove: bool, turns: Optional[str] = None
) -> str:
    """`[필드효과/이름]` / `[필드효과/이름/턴수]` / `[필드효과해제/이름]` —
    전장 전체에 걸리는 효과를 admin이 직접 올리거나 걷는다. 이름은
    "스킬_패시브" 시트의 id다. 턴 수를 생략하면 해제 전까지 유지된다."""
    if state.session is None or not state.session.started:
        return "◊ 진행 중인 전투가 없습니다."

    turn_count: Optional[int] = None
    if turns is not None:
        turns = turns.strip()
        if not turns.isdigit() or int(turns) < 1:
            return f"◊ 필드 효과의 지속 턴 수는 1 이상의 정수여야 합니다: {escape_markdown(turns)}"
        turn_count = int(turns)

    context = state.session.context
    # 필드 효과 id에 밑줄이 섞이면 마크다운 답글에서 강조로 먹히므로
    # 화면에 내보내는 이름은 반드시 이스케이프한다(escape_markdown 참고).
    if remove:
        removed = context.remove_field_effect(name)
        if removed is None:
            return f"◊ 필드 효과({escape_markdown(name)})는 필드에 걸려 있지 않습니다."
        reply = f"◊ 필드 효과 **「{escape_markdown(removed.id)}」** 해제"
    else:
        try:
            added = context.add_field_effect(
                name, FieldEffectSource.ADMIN, turns=turn_count
            )
        except CommandValidationError as e:
            # 메시지에 사용자가 입력한 id가 그대로 들어 있다.
            return f"◊ {escape_markdown(str(e))}"
        if added is None:
            return f"◊ 필드 효과({escape_markdown(name)})는 이미 필드에 걸려 있습니다."
        turns_suffix = format_field_effect_turns(added.remaining_turns)
        reply = f"◊ 필드 효과 **「{escape_markdown(added.id)}」** 적용{turns_suffix}"
        if added.description:
            reply += f"\n\n▹ {escape_markdown(added.description)}"

    _sync_field_sheets(state)
    return reply


@dataclass(frozen=True)
class _ForceBuffPart:
    remove: bool
    target: CharacterId
    buff_id: str
    given_by: Optional[CharacterId]


@dataclass(frozen=True)
class _ForceBuffAddKey:
    target: CharacterId
    buff_id: str
    given_by: CharacterId


def _parse_force_buff_part(
    part_str: str, context: "BattlefieldContext"
) -> _ForceBuffPart | str:
    """파트 하나를 검증해 _ForceBuffPart로, 실패하면 사유 문자열로 돌려준다."""
    m = _RE_FORCE_BUFF_PART.match(part_str)
    if m is None:
        return "형식이 올바르지 않습니다."
    remove = normalize_name(m.group("keyword")) == _BUFF_REMOVE_KEYWORD

    target = context.resolve_character_id(CharacterId(m.group("target")))
    if target not in context.characters:
        return f"{target.name}은(는) 전투에 참여하고 있지 않습니다."

    buff_id = context.resolve_buff_id(m.group("buff"))
    buff_data = context.get_buff_data_by_id_or_none(buff_id)
    if buff_data is None:
        return f"[{buff_id}]은(는) 버프 시트에 없습니다."

    given_by: Optional[CharacterId] = None
    if m.group("giver"):
        given_by = context.resolve_character_id(CharacterId(m.group("giver")))
        if given_by not in context.characters:
            return f"부여자 {given_by.name}은(는) 전투에 참여하고 있지 않습니다."

    if remove:
        if not any(
            buff.id == buff_id and (given_by is None or buff.given_by == given_by)
            for buff in context.buff_container.get_buffs_by(target, None)
        ):
            return f"{target.name}에게 [{buff_id}]이(가) 걸려 있지 않습니다."
    elif given_by is None and buff_data.get_buff_class().REQUIRES_GIVER_CHARACTER:
        return (
            f"[{buff_id}]은(는) 부여자가 있어야 동작합니다 — "
            f"[{_BUFF_ADD_KEYWORD}/대상/{buff_id}/부여자]로 지정해 주세요."
        )
    return _ForceBuffPart(remove, target, buff_id, given_by)


def _cmd_force_buffs(part_strs: list[str], state: "BotState") -> str:
    """`[버프부여/대상/버프(/부여자)]` / `[버프해제/대상/버프(/부여자)]` —
    admin이 버프를 직접 걸거나 걷는다. 버프 이름은 "버프" 시트의 id다.

    파트를 모두 검증한 뒤에야 적용한다 — 연쇄 중 일부만 들어가면 admin이
    어디까지 반영됐는지 필드를 보고 맞춰야 하기 때문이다."""
    if state.session is None or not state.session.started:
        return "◊ 진행 중인 전투가 없습니다."
    context = state.session.context

    parsed: list[_ForceBuffPart] = []
    errors: list[str] = []
    for part_str in part_strs:
        result = _parse_force_buff_part(part_str, context)
        if isinstance(result, str):
            errors.append(
                f"▹ {escape_markdown(part_str.strip())}: {escape_markdown(result)}"
            )
        else:
            parsed.append(result)
    if errors:
        return "\n".join(["◊ 버프 커맨드를 적용하지 않았습니다.", *errors])

    # 같은 대상·버프·부여자에게 거듭 건 부여는 처음 나온 자리에 한 줄로
    # 합친다. 스택을 쌓으려고 같은 파트를 여러 번 쓰는 게 이 커맨드의 흔한
    # 쓰임이라, 줄마다 중간 스택을 보여 주면 최종값만 묻히기 때문이다.
    lines: list[str | _ForceBuffAddKey] = []
    add_counts: dict[_ForceBuffAddKey, int] = {}
    for part in parsed:
        if part.remove:
            removed_labels = [
                buff.display_id_label()
                for buff in context.buff_container.get_buffs_by(part.target, None)
                if buff.id == part.buff_id
                and (part.given_by is None or buff.given_by == part.given_by)
            ]
            state.session.manager.process_command(
                ForceRemoveBuffByIdCommand(
                    type_=ActionType.ADMIN,
                    targets=[part.target],
                    buff_id=part.buff_id,
                    given_by=part.given_by,
                )
            )
            lines.extend(
                _format_force_buff_line(part.target, f"[{label}] 해제")
                for label in removed_labels
            )
        else:
            state.session.manager.process_command(
                ForceAddBuffByIdCommand(
                    type_=ActionType.ADMIN,
                    targets=[part.target],
                    buff_id=part.buff_id,
                    given_by=part.given_by,
                )
            )
            key = _ForceBuffAddKey(part.target, part.buff_id, part.given_by or ADMIN_ID)
            if key not in add_counts:
                lines.append(key)
                add_counts[key] = 0
            add_counts[key] += 1

    rendered = [
        line
        if isinstance(line, str)
        else _format_force_buff_line(
            line.target,
            build_buff_add_log_entry(
                context,
                BuffAddData(
                    given_by=line.given_by,
                    applied_to=line.target,
                    buff_id=line.buff_id,
                    stack_value=add_counts[line],
                ),
            ).result,
        )
        for line in lines
    ]

    _sync_field_sheets(state)
    header = "◊ 버프 해제" if all(part.remove for part in parsed) else "◊ 버프 적용"
    return "\n".join([header, "", *rendered])


def _format_force_buff_line(target: CharacterId, result: str) -> str:
    return f"▹ {escape_markdown(target.name)} | {escape_markdown(result)}"


def _sync_field_sheets(state: "BotState") -> None:
    """필드 상태를 바꾼 admin 커맨드가 공통으로 하는 시트 반영. 실패해도
    전투 진행을 막지 않도록 각각 따로 감싼다."""
    assert state.session is not None
    try:
        upsert_field_row(
            state.spreadsheet,
            str(state.preparation_status_id),
            battle_type=FieldBattleType.MAIN,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            characters=build_field_characters(state.session.context, include_hp=False),
            meta=build_field_meta(state),
            cache=state.sheet_cache,
        )
    except Exception:
        _log_system_error("필드 시트 저장")

    try:
        render_public_field_sheet(
            state.field_spreadsheet,
            state.session.context,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            enemy_declared=state.session.manager.get_enemy_declared_commands(),
            ally_declared=state.session.manager.get_ally_declared_commands(),
            battle_name=state.session.name,
            cache=state.field_sheet_cache,
        )
    except Exception:
        _log_system_error("공개 필드 시트 실시간 갱신")


def build_field_meta(state: "BotState") -> dict:
    """ "필드" 시트 meta_json에 실을 본 전투 부가 상태.

    필드 효과와 이번 라운드의 이동 기록은 전용 컬럼 없이 여기에 실린다 —
    봇이 재기동해도 전장에 걸려 있던 효과와 그 효과가 읽는 기록이 살아남아야
    하기 때문이다."""
    assert state.session is not None
    return {
        "name": state.session.name,
        "field_effects": [
            {
                "id": effect.id,
                "source": effect.source.value,
                "source_detail": effect.source_detail,
                "remaining_turns": effect.remaining_turns,
            }
            for effect in state.session.context.field_effects.as_list()
        ],
        # 라운드 종료 때 "이번 라운드에 이동했는가"를 읽는 효과가 있어, 라운드
        # 도중 재기동해도 이동 기록이 남아야 한다.
        "moved_this_round": sorted(
            char_id.name for char_id in state.session.context.moved_this_round
        ),
        "move_declared_this_round": sorted(
            char_id.name for char_id in state.session.context.move_declared_this_round
        ),
        "joint_skills": dump_joint_state(state.session.context),
    }


def _check_enemy_skill_timing_config(state: "BotState") -> Optional[str]:
    """'스킬_에너미' 시트에 어느 페이즈에서도 절대 부여될 수 없는 버프 부여
    효과(apply_timing/buff_add_timing이 모두 비어 있는 조합, 원인은
    find_unreachable_enemy_buffs() 참고)가 있으면 admin에게만 보낼 경고
    문구를 만든다. 반환값이 None이 아니면 _cmd_battle_start()가 전투 시작
    자체를 막는다 — 이 상태로 전투가 시작되면 그 버프가 실전에서 조용히
    빠진 채로 진행되고, 이미 배치·시작된 전투는 되돌릴 수 없어 admin이
    시트를 고쳐도 재시도가 안 되기 때문이다. 스프레드시트 데이터 오타
    문제라 공개 답글에 노출하면 안 되고(플레이어에게 내부 설정 문제를
    드러내는 셈), admin의 DM으로만 조용히 전달해야 한다 — 그래서 여기서는
    문구만 만들고 AdminCommandResult.admin_dm_text에 담아 반환한다.

    스프레드시트 접근 자체가 실패하면(네트워크 오류 등) 검증을 아예 할 수
    없다는 뜻이라, 이 실패로 전투 개시 자체를 막지는 않는다 — 예외를
    삼키고 서버 로그에만 남긴다."""
    try:
        enemy_skill_dict = load_enemy_skill_dict(
            state.spreadsheet, cache=state.sheet_cache
        )
    except Exception:
        _log_system_error("에너미 스킬 버프 타이밍 검증")
        return None

    broken = find_unreachable_enemy_buffs(enemy_skill_dict)
    if not broken:
        return None

    lines = "\n".join(f"- {skill_id}: [{buff_id}]" for skill_id, buff_id in broken)
    return (
        "◊ '스킬_에너미' 시트에 buff_add_timing이 비어 있어 어느 페이즈에도 "
        "적용되지 않는 버프 부여 효과가 있습니다. 해당 스킬의 "
        "buff_add_timing_N 컬럼을 '적 행동 선언' 또는 '적 공격 정산'으로 "
        f"채워주세요.\n{lines}"
    )


def _check_keyword_boost_config(state: "BotState") -> Optional[str]:
    """'스킬_캐릭터' 시트의 키워드 보정 설정(keyword_mode/keyword_value/keyword_effect_index)
    중 조용히 무시될 조합이 있으면 admin에게만 보낼 경고 문구를 만든다.

    _check_enemy_skill_timing_config()와 같은 이유로 전투 개시 전에 확인하지만,
    이쪽은 전투 시작을 막지는 않는다 — 잘못 설정된 스킬은 "+"를 붙였을 때
    보정만 빠질 뿐 스킬 자체는 정상 동작하므로, 전투 전체를 세우는 것보다
    admin에게 알리고 진행하는 편이 손해가 적다."""
    try:
        skill_dict = load_character_skill_dict(
            state.spreadsheet, cache=state.sheet_cache
        )
    except Exception:
        _log_system_error("스킬 키워드 보정 설정 검증")
        return None

    problems = [
        error
        for skill_data in skill_dict.values()
        if (error := keyword_config_error(skill_data)) is not None
    ]
    if not problems:
        return None

    lines = "\n".join(f"- {problem}" for problem in problems)
    return (
        "◊ '스킬_캐릭터' 시트의 키워드 보정(keyword_mode) 설정에 문제가 있어 해당 "
        f"스킬에는 보정이 적용되지 않습니다.\n{lines}"
    )


def _check_field_effect_config(state: "BotState") -> Optional[str]:
    """ "스킬_패시브" 시트에서 필드 효과와 캐릭터 패시브가 서로의 자리에 잘못
    들어간 조합을 찾아 admin에게만 보낼 경고를 만든다.

    _check_keyword_boost_config()와 같은 이유로 전투를 세우지는 않는다 — 어긋난
    행 하나가 빠질 뿐인데 전투 전체를 막으면 손해가 크다. 다만 그 어긋남은
    전투 중에 "아무 일도 일어나지 않음"으로 드러나 원인을 짚기 어려우므로,
    개시 시점에 알려 둔다.
    """
    if state.session is None:
        return None
    context = state.session.context

    problems = [
        error
        for data in context.all_passive_skill_data()
        if (error := field_effect_config_error(data)) is not None
    ]

    # 이 전투에 실제로 배치된 캐릭터가 필드 효과 행을 패시브로 달고 있는 경우.
    placed_passive_ids = {
        character_data.passive_skill_id
        for name, _, _ in state.pending_placements
        if (character_data := state.name_dict.get(name)) is not None
        and character_data.passive_skill_id
    }
    for passive_id in sorted(placed_passive_ids):
        data = context.get_passive_skill_data_by_id(passive_id)
        if data is not None and (error := character_passive_config_error(data)):
            problems.append(error)

    if not problems:
        return None

    lines = "\n".join(f"- {problem}" for problem in problems)
    return f"◊ '스킬_패시브' 시트의 필드 효과 설정에 문제가 있습니다.\n{lines}"


def _check_joint_skill_config(state: "BotState") -> Optional[str]:
    """합동 스킬 행의 짝 이름이 "캐릭터" 시트에 없거나 짝이 하나뿐인 경우를
    admin에게만 알린다. 그런 스킬은 아무도 쓸 수 없게 될 뿐이라 전투는 세우지
    않는다."""
    if state.session is None:
        return None
    problems: list[str] = []
    for data in state.session.context.all_skill_data():
        if not data.is_joint:
            continue
        if len(data.paired_characters) < MAX_JOINT_MEMBER_COUNT:
            problems.append(f"{data.id}: 짝이 {len(data.paired_characters)}명뿐입니다.")
        unknown = [
            name
            for name in data.paired_characters
            if not any(same_character_name(name, known) for known in state.name_dict)
        ]
        if unknown:
            problems.append(
                f"{data.id}: '캐릭터' 시트에 없는 이름({', '.join(unknown)})"
            )
    if not problems:
        return None
    lines = "\n".join(f"- {problem}" for problem in problems)
    return f"◊ '스킬_캐릭터' 시트의 합동 스킬 짝 설정에 문제가 있습니다.\n{lines}"


def _check_charm_config(state: "BotState") -> Optional[str]:
    """ "아이템" 시트의 부적 중 효과가 조용히 빠질 설정을 찾아 admin에게만
    보낼 경고를 만든다. _check_field_effect_config()와 같은 이유로 전투를
    세우지는 않는다."""
    if state.session is None:
        return None
    context = state.session.context

    problems = [
        error
        for item in context.charm_items()
        if (
            error := charm_config_error(
                item, context.get_passive_skill_data_by_id(item.passive_skill_id)
            )
        )
        is not None
    ]
    if not problems:
        return None

    lines = "\n".join(f"- {problem}" for problem in problems)
    return f"◊ '아이템' 시트의 부적 설정에 문제가 있습니다.\n{lines}"


def _check_charm_row_capacity(state: "BotState") -> Optional[str]:
    """이 전투에 배치된 아군 소지자의 부적이 공개 "필드" 시트의 부적 행 수를
    넘으면 넘친 부적은 시트에 보이지 않는다. 효과는 그대로 걸리므로 경고만
    한다."""
    assert state.session is not None
    context = state.session.context
    labels = [
        f"{aura.item.id}[{aura.holder.name}]"
        for aura in context.charm_auras.as_list()
        if context.characters[aura.holder].faction == FactionType.ALLY
    ]
    if len(labels) <= CHARM_ROW_COUNT:
        return None
    return (
        f"◊ 이 전투의 부적 {len(labels)}개({', '.join(labels)}) 중 공개 '필드'"
        f" 시트에는 {CHARM_ROW_COUNT}개만 표시됩니다. 효과는 모두 적용됩니다."
        " 템플릿의 부적 행과 코드의 CHARM_ROW_COUNT를 함께 늘려 주세요."
    )


def _check_name_alias_config(state: "BotState") -> Optional[str]:
    """이 전투에 배치된 캐릭터의 "name_alias" 중 대상 지정에 쓸 수 없는 것을
    admin에게 알린다. 해당 별명이 "찾을 수 없음"이 될 뿐이라 전투는 세우지
    않는다."""
    assert state.session is not None
    problems = state.session.context.name_alias_problems()
    if not problems:
        return None
    lines = "\n".join(f"- {problem}" for problem in problems)
    return f"◊ 캐릭터 별명(name_alias) 설정에 문제가 있습니다.\n{lines}"


def _cmd_battle_start(
    state: "BotState", battle_name: Optional[str] = None
) -> AdminCommandResult:
    if state.session is None:
        return AdminCommandResult(
            "◊ 진행 중인 전투가 없습니다. 먼저 [전투 준비]를 입력하세요."
        )
    if state.session.started:
        return AdminCommandResult("◊ 전투가 이미 시작되었습니다.")
    if not state.pending_participants and not state.pending_placements:
        return AdminCommandResult(
            "◊ 배치된 캐릭터가 없습니다. 참전 신청이나 [배치/...] 커맨드를 먼저 입력하세요."
        )

    # 시트 설정 검증은 pending_*을 비우기 전에 끝내야 한다 — 배치와 start()를
    # 마친 뒤에 막으면 되돌릴 수 없어 시트를 고쳐도 재시도가 안 된다.
    # reply_text=""면 공개 게시물을 아예 남기지 않는다(admin DM만으로 충분).
    admin_dm_text = _check_enemy_skill_timing_config(state)
    if admin_dm_text is not None:
        return AdminCommandResult("", admin_dm_text=admin_dm_text)

    # 키워드 보정 설정 오류는 전투를 세우지 않고, 아래에서 개시 결과와 함께
    # admin DM으로만 보낸다.
    keyword_config_warning = _check_keyword_boost_config(state)
    field_effect_warning = _check_field_effect_config(state)
    charm_warning = _check_charm_config(state)
    joint_warning = _check_joint_skill_config(state)

    # 1. 수동 배치 처리 (pending_placements)
    errors: list[str] = []
    for name, faction, column in state.pending_placements:
        data = state.name_dict.get(name)
        if data is None:
            errors.append(f"지정된 캐릭터({name})를 찾을 수 없습니다.")
            continue
        try:
            state.session.add_character(data, faction, column)
        except CommandValidationError as e:
            errors.append(str(e))

    # 2. 아군 랜덤 배치 (pending_participants)
    # 참전 신청과 수동 배치는 독립적인 목록이라 같은 캐릭터가 양쪽에 있을 수
    # 있다. add_character()는 중복을 확인하지 않고 새 슬롯에 넣으므로, 위에서
    # 이미 배치한 캐릭터를 빼지 않으면 한 캐릭터가 두 칸을 차지한다.
    already_placed = set(state.session.context.characters.keys())
    ally_data_list = [
        state.char_dict[acct]
        for acct in state.pending_participants
        if acct in state.char_dict
        and CharacterId(state.char_dict[acct].name) not in already_placed
    ]
    errors.extend(
        _assign_random_positions(state.session, ally_data_list, FactionType.ALLY)
    )

    state.pending_placements.clear()
    state.pending_participants.clear()

    if not state.session.context.characters:
        reply_parts = ["◊ 배치에 모두 실패하여 전투를 시작하지 못했습니다."]
        if errors:
            reply_parts.append("⚠️ 오류:\n" + "\n".join(errors))
        return AdminCommandResult("\n".join(reply_parts))

    # 3. 전투 시작
    state.session.start()
    charm_row_warning = _check_charm_row_capacity(state)
    name_alias_warning = _check_name_alias_config(state)
    state.session.name = battle_name

    # 4. 필드 시트 저장
    system_error = False
    try:
        upsert_field_row(
            state.spreadsheet,
            str(state.preparation_status_id),
            battle_type=FieldBattleType.MAIN,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            characters=build_field_characters(state.session.context, include_hp=False),
            meta=build_field_meta(state),
            cache=state.sheet_cache,
        )
    except Exception:
        _log_system_error("필드 시트 저장")
        system_error = True

    try:
        render_public_field_sheet(
            state.field_spreadsheet,
            state.session.context,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            enemy_declared=state.session.manager.get_enemy_declared_commands(),
            ally_declared=state.session.manager.get_ally_declared_commands(),
            battle_name=state.session.name,
            cache=state.field_sheet_cache,
            ensure_merged=True,
        )
    except Exception:
        _log_system_error("공개 필드 시트 렌더링")
        system_error = True

    reply_parts = ["◊ 전투 시작"]
    if errors:
        reply_parts.append("⚠️ 오류:\n" + "\n".join(errors))
    if system_error:
        reply_parts.append(_SYSTEM_ERROR_MESSAGE)
    reply_text = "\n".join(reply_parts)

    game_post, game_post_calc = _make_phase_post_text(
        RoundPhaseType.ENEMY_PRE_ACTION,
        state.session.round_n,
        state.session,
        state.name_dict,
    )
    return AdminCommandResult(
        reply_text,
        game_post,
        attach_field_image=True,
        game_post_calc_text=game_post_calc,
        admin_dm_text="\n\n".join(
            warning
            for warning in (
                keyword_config_warning,
                field_effect_warning,
                charm_warning,
                charm_row_warning,
                name_alias_warning,
                joint_warning,
            )
            if warning
        )
        or None,
    )


def _sync_hp_from_sheet(state: "BotState") -> str:
    """GM이 시트에서 고친 체력을 페이즈 전환 전에 전장에 들이고, 바뀐
    내역을 admin 답글에 덧붙일 문구로 돌려준다. 전환보다 먼저 해야 이번
    전환의 정산(적 후행 공격, 라운드 종료 DoT 등)이 고친 체력 위에서 돈다."""
    assert state.session is not None
    changes = sync_hp_from_sheet(
        state.spreadsheet,
        state.session.context,
        state.session.sheet_hp,
        cache=state.sheet_cache,
    )
    hidden = state.session.context.hp_hidden_ids
    return "".join(
        f"\n◊ 시트 체력 반영: {change.name}"
        + (
            " ?/? → ?/?"
            if CharacterId(change.name) in hidden
            else f" {change.before} → {change.after}"
        )
        for change in changes
    )


def _cmd_advance_phase(state: "BotState") -> AdminCommandResult:
    if state.session is None or not state.session.started:
        return AdminCommandResult("◊ 진행 중인 전투가 없습니다.")

    hp_sync_notice = _sync_hp_from_sheet(state)
    new_phase = state.session.advance_phase()

    # 필드 시트 저장 (커맨드 수신 없는 페이즈에서도)
    system_error = False
    try:
        upsert_field_row(
            state.spreadsheet,
            str(state.preparation_status_id),
            battle_type=FieldBattleType.MAIN,
            round_n=state.session.round_n,
            phase=new_phase.value,
            characters=build_field_characters(state.session.context, include_hp=False),
            meta=build_field_meta(state),
            cache=state.sheet_cache,
        )
    except Exception:
        _log_system_error("필드 시트 저장")
        system_error = True

    try:
        render_public_field_sheet(
            state.field_spreadsheet,
            state.session.context,
            round_n=state.session.round_n,
            phase=new_phase.value,
            enemy_declared=state.session.manager.get_enemy_declared_commands(),
            ally_declared=state.session.manager.get_ally_declared_commands(),
            battle_name=state.session.name,
            cache=state.field_sheet_cache,
        )
    except Exception:
        _log_system_error("공개 필드 시트 렌더링")
        system_error = True

    post_action_results = (
        state.session.manager.get_last_post_action_results()
        if new_phase == RoundPhaseType.ENEMY_POST_ACTION
        else None
    )
    if post_action_results is not None:
        # 적의 POST_ACTION 정산으로 발생한 대미지/힐도 시트에 반영한다.
        post_action_entries = [
            entry
            for part_results in post_action_results.values()
            for part_result in part_results
            for entry in part_result.log_entries
        ]
        write_back_changed_hp(
            state.spreadsheet,
            state.session.context,
            post_action_entries,
            cache=state.sheet_cache,
            written_hp=state.session.sheet_hp,
        )

    round_end_log_entries = (
        state.session.manager.get_last_round_end_log_entries()
        if new_phase == RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY
        else None
    )
    if round_end_log_entries:
        # 라운드 종료 시 발동한 DoT/HoT 등도 "캐릭터"/"에너미" 시트에 반영한다.
        write_back_changed_hp(
            state.spreadsheet,
            state.session.context,
            round_end_log_entries,
            cache=state.sheet_cache,
            written_hp=state.session.sheet_hp,
        )

    eliminated_characters = (
        state.session.manager.get_last_eliminated_characters()
        if new_phase == RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY
        else None
    )

    game_post, game_post_calc = _make_phase_post_text(
        new_phase,
        state.session.round_n,
        state.session,
        state.name_dict,
        post_action_results,
        round_end_log_entries,
        eliminated_characters,
    )

    error_suffix = f"\n{_SYSTEM_ERROR_MESSAGE}" if system_error else ""
    reply = f"◊ 페이즈 전환: {new_phase.value}{hp_sync_notice}{error_suffix}"

    # 커맨드를 받지 않는 POST_ACTION·STANDBY도 게시물은 올리되
    # active_phase_post_id는 None이어야 한다 — 그 처리는 main.py에서 한다.
    return AdminCommandResult(
        reply,
        game_post,
        attach_field_image=True,
        game_post_calc_text=game_post_calc,
    )


def _cmd_continue_battle(state: "BotState") -> AdminCommandResult:
    if state.session is None or not state.session.started:
        return AdminCommandResult("◊ 진행 중인 전투가 없습니다.")
    if state.session.current_phase != RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY:
        return AdminCommandResult(
            "◊ 라운드 종료 단계에서만 [전투 속행]을 입력할 수 있습니다."
        )

    hp_sync_notice = _sync_hp_from_sheet(state)
    new_phase = state.session.advance_phase()  # → ENEMY_PRE_ACTION

    system_error = False
    try:
        upsert_field_row(
            state.spreadsheet,
            str(state.preparation_status_id),
            battle_type=FieldBattleType.MAIN,
            round_n=state.session.round_n,
            phase=new_phase.value,
            characters=build_field_characters(state.session.context, include_hp=False),
            meta=build_field_meta(state),
            cache=state.sheet_cache,
        )
    except Exception:
        _log_system_error("필드 시트 저장")
        system_error = True

    try:
        render_public_field_sheet(
            state.field_spreadsheet,
            state.session.context,
            round_n=state.session.round_n,
            phase=new_phase.value,
            enemy_declared=state.session.manager.get_enemy_declared_commands(),
            ally_declared=state.session.manager.get_ally_declared_commands(),
            battle_name=state.session.name,
            cache=state.field_sheet_cache,
        )
    except Exception:
        _log_system_error("공개 필드 시트 렌더링")
        system_error = True

    game_post, game_post_calc = _make_phase_post_text(
        new_phase, state.session.round_n, state.session, state.name_dict
    )

    error_suffix = f"\n{_SYSTEM_ERROR_MESSAGE}" if system_error else ""
    reply = f"◊ 라운드 {state.session.round_n} 시작{hp_sync_notice}{error_suffix}"
    return AdminCommandResult(
        reply,
        game_post,
        attach_field_image=True,
        game_post_calc_text=game_post_calc,
    )


def _reset_main_battle_state(state: "BotState") -> None:
    """본 전투 세션과 그에 딸린 게시물 id/대기 목록을 모두 비운다 —
    [전투 종료]가 어느 단계에서 들어오든 남는 상태가 없어야 다음
    [전투 준비]가 "이미 진행 중인 전투가 있습니다"로 막히지 않는다."""
    state.session = None
    state.preparation_status_id = None
    state.active_phase_post_id = None
    state.pending_participants.clear()
    state.pending_placements.clear()


def _cmd_end(state: "BotState") -> tuple[str, str]:
    """반환값: (reply_text, calc_text).

    페이즈와 무관하게 언제 입력해도 동작해야 하므로, [전투 개시] 전
    (준비 단계)에도 받아 준비 상태를 취소한다 — 이 단계에서는 아직
    전장에 캐릭터도, "필드" 시트 행도 없어 정산할 대상 자체가 없으므로
    버프 훅/시트 기록 없이 상태만 되돌린다."""
    if state.session is None:
        return "◊ 진행 중인 전투가 없습니다.", ""

    if not state.session.started:
        _reset_main_battle_state(state)
        return "◊ 전투 종료 (전투 준비 취소)", ""

    context = state.session.context
    system_error = False

    # 전투 종료 시점 버프 훅([잔여 대가] 등) 처리 후, 변경된 HP를 스프레드시트에 반영한다.
    battle_end_entries = context.on_battle_end()
    if battle_end_entries:
        try:
            write_back_changed_hp(
                state.spreadsheet,
                context,
                battle_end_entries,
                cache=state.sheet_cache,
            )
        except Exception:
            _log_system_error("전투 종료 처리 HP 반영")
            system_error = True

    try:
        upsert_field_row(
            state.spreadsheet,
            str(state.preparation_status_id),
            battle_type=FieldBattleType.MAIN,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            characters=build_field_characters(context, include_hp=False),
            ended=True,
            meta=build_field_meta(state),
            cache=state.sheet_cache,
        )
    except Exception:
        _log_system_error("필드 시트 저장")
        system_error = True

    try:
        render_public_field_sheet(
            state.field_spreadsheet,
            context,
            round_n=state.session.round_n,
            phase=state.session.current_phase.value,
            enemy_declared=state.session.manager.get_enemy_declared_commands(),
            ally_declared=state.session.manager.get_ally_declared_commands(),
            battle_name=state.session.name,
            cache=state.field_sheet_cache,
        )
    except Exception:
        _log_system_error("공개 필드 시트 렌더링")
        system_error = True

    _reset_main_battle_state(state)

    battle_end_body, battle_end_calc = format_battle_end_log_entries(
        context, battle_end_entries
    )
    body_blocks = [
        block for block in (format_final_hp_roster(context), battle_end_body) if block
    ]
    result = "◊ 전투 종료"
    if body_blocks:
        result += "\n\n" + "\n\n".join(body_blocks)
    if system_error:
        result += f"\n{_SYSTEM_ERROR_MESSAGE}"
    return result, battle_end_calc


def _participant_names(accts: list[str], state: "BotState") -> str:
    """준비 게시물의 참여 대상 줄. 계정은 봇이 게시물 맨 앞에 멘션하므로
    여기서는 시트의 캐릭터 이름을 적는다."""
    if not accts:
        return "(없음)"
    return ", ".join(
        state.char_dict[a].name if a in state.char_dict else a for a in accts
    )


def _cmd_practice_prep(
    expected_accts: list[str],
    state: "BotState",
    visibility: str = "public",
    mode: PracticeBattleMode = PracticeBattleMode.PRACTICE,
) -> AdminCommandResult:
    (
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        _inventory,
        state.char_dict,
        state.name_dict,
        state.noncombat_char_dict,
    ) = load_battle_data(state.spreadsheet, cache=state.sheet_cache)
    context = PracticeBattlefieldContext(
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        mode=mode,
        milestone_n=ATTACK_DICE_COUNT,
    )
    manager = PracticeRoundManager(context)
    ps = PracticeBattleState(
        context=context,
        manager=manager,
        mode=mode,
        expected_accts=list(expected_accts),
        visibility=visibility,
    )

    game_post = (
        f"◊ {mode.value} 준비\n참여 대상: {_participant_names(expected_accts, state)}\n\n"
        "이 게시물에 이어 타래로 각자 포지션을 선언해 주세요.\n"
        "예: [1팀/3열] 또는 [2팀/5열]"
    )
    return AdminCommandResult(
        "", game_post, set_practice_prep_from_game_post=True, practice_to_register=ps
    )


def _cmd_proxy(
    char_name: str, cmd_str: str, state: "BotState", acct: str = ""
) -> tuple[str, str, Optional[BattleCommandLog]]:
    """반환값: (reply_text, calc_text, battle_log_or_None). calc_text가
    비어 있지 않으면 호출측이 spoiler_text="계산식" 후속 게시물로 이어
    보낸다.

    대련/상시전투 참가자 대상 프록시는 main.py의 __dispatch()가
    _handle_practice_proxy_command()로 이 함수보다 먼저 가로채 처리한다
    (처리 직후 자동으로 다음 페이즈/라운드로 전환해야 하는데, 이 함수는
    본 전투 전용이라 그 전환 로직이 없다) — 그래서 여기 도달하는 시점엔
    이미 본 전투(state.session) 대상이라고 봐도 된다."""
    if state.session is None or not state.session.started:
        return "◊ 진행 중인 전투가 없습니다.", "", None

    char_id = state.session.context.resolve_character_id(CharacterId(char_name))
    if char_id not in state.session.context.characters:
        return (
            f"◊ 지정한 캐릭터({char_name})는 전투에 참여하고 있지 않습니다.",
            "",
            None,
        )

    field_id = str(state.preparation_status_id)
    round_n = state.session.round_n
    phase = state.session.current_phase
    is_enemy_declare = (
        state.session.context.characters[char_id].faction == FactionType.ENEMY
    )

    try:
        command = parse_character_command(char_id, cmd_str, state.session.context)
        if command is None:
            return "◊ 커맨드 형식을 인식할 수 없습니다.", "", None

        before = len(state.session.context.results)
        state.session.context.inventory.cache = state.sheet_cache
        state.session.process_command(command)
        new_results = state.session.context.results[before:]
        entries = [entry for result in new_results for entry in result.log_entries]
        write_back_changed_hp(
            state.spreadsheet,
            state.session.context,
            entries,
            cache=state.sheet_cache,
            written_hp=state.session.sheet_hp,
        )
        mark_keyword_used_if_needed(state, char_id, command)

        try:
            render_public_field_sheet(
                state.field_spreadsheet,
                state.session.context,
                round_n=round_n,
                phase=phase.value,
                enemy_declared=state.session.manager.get_enemy_declared_commands(),
                ally_declared=state.session.manager.get_ally_declared_commands(),
                battle_name=state.session.name,
                cache=state.field_sheet_cache,
            )
        except Exception:
            _log_system_error("공개 필드 시트 실시간 갱신")

        battle_log = BattleCommandLog(
            field_id=field_id,
            round_n=round_n,
            phase=phase.value,
            battle_type=FieldBattleType.MAIN,
            command_text=cmd_str,
            mastodon_id=acct,
            entries=entries,
        )
        reply_text, calc_text = _format_named_reply(
            state.session.context,
            char_id,
            new_results,
            state.name_dict,
            show_skill_preview=is_enemy_declare,
        )
        if is_enemy_declare:
            reveal_declared_enemy_skills(
                state.spreadsheet,
                state.session.context,
                command,
                cache=state.sheet_cache,
            )
        return reply_text, calc_text, battle_log
    except CommandValidationError as e:
        battle_log = BattleCommandLog(
            field_id=field_id,
            round_n=round_n,
            phase=phase.value,
            battle_type=FieldBattleType.MAIN,
            command_text=cmd_str,
            mastodon_id=acct,
            error_trace=traceback.format_exc(),
        )
        return f"◊ {e}", "", battle_log


# ---------------------------------------------------------------------------
# 헬퍼 함수
# ---------------------------------------------------------------------------


def _assign_random_positions(
    session: "BattleSession",
    ally_data_list: list,
    faction: FactionType,
) -> list[str]:
    """라운드 로빈 + 무작위 방식으로 아군을 열에 배치한다.

    배치에 실패한 캐릭터(체력 0으로 배치 거부된 경우 등)는 조용히
    건너뛰지 않고 오류 메시지로 반환한다 — 호출측이 이를 답글에 포함시켜
    관리자가 문제를 바로 알 수 있게 하고, 원인을 고쳐 [배치/...]로
    재시도할 수 있게 한다."""
    if not ally_data_list:
        return []

    ctx = session.context
    remaining = list(ally_data_list)
    random.shuffle(remaining)

    counts = {col: len(ctx.position_map[faction][col]) for col in _VALID_COLUMNS}
    errors: list[str] = []

    while remaining:
        min_count = min(counts.values())
        eligible = [
            col
            for col in _VALID_COLUMNS
            if counts[col] == min_count and counts[col] < CHARACTER_PER_COLUMN
        ]
        if not eligible:
            break
        random.shuffle(eligible)
        for col in eligible:
            if not remaining:
                break
            data = remaining.pop()
            try:
                session.add_character(data, faction, col)
                counts[col] += 1
            except CommandValidationError as e:
                errors.append(f"{data.name}: {e}")

    return errors


def _make_phase_post_text(
    phase: RoundPhaseType,
    round_n: int,
    session: "BattleSession",
    name_dict: dict[str, "CombatCharacterDataFromSpreadsheet"],
    post_action_results: Optional[
        dict[CharacterId, list[CommandPartProcessResult]]
    ] = None,
    round_end_log_entries: Optional[list[BattleLogEntry]] = None,
    eliminated_characters: Optional[list[CharacterId]] = None,
) -> tuple[str, str]:
    """(본문, 계산식) 튜플을 반환한다. 계산식이 없으면 두 번째 값은 빈
    문자열이다 — 호출측이 본문(+필드 시트 이미지)을 먼저 올리고, 계산식이
    있으면 그 게시물에 CW(spoiler_text="계산식") 후속 게시물로 이어 붙인다.

    필드 현황은 게시물에 첨부되는 공개 필드 시트 이미지로 표시하므로, 이
    텍스트에는 str(session.context) 보드를 중복으로 넣지 않는다."""
    if phase == RoundPhaseType.ENEMY_PRE_ACTION:
        return f"◊ [라운드 {round_n}] 적군 행동 선언", ""

    if phase == RoundPhaseType.ALLY_ACTION:
        return (
            f"◊ [라운드 {round_n}] 아군 행동\n\n"
            "이 게시물에 답글로 커맨드를 입력해 주세요."
        ), ""

    if phase == RoundPhaseType.ENEMY_POST_ACTION:
        body, calc = _format_enemy_post_action_results(
            session.context, post_action_results or {}, name_dict
        )
        return f"◊ [라운드 {round_n}] 적군 행동 정산 완료\n\n{body}", calc

    if phase == RoundPhaseType.BUFF_UPDATE_AND_NEXT_ROUND_STANDBY:
        header = f"◊ [라운드 {round_n} 종료]"
        tail = "버프/디버프 갱신 완료. [전투 속행] 또는 [전투 종료]를 입력하세요."
        round_end_body, round_end_calc = format_round_end_log_entries(
            session.context, round_end_log_entries or []
        )
        body_blocks = [
            block
            for block in (
                round_end_body,
                format_eliminated_characters(eliminated_characters or []),
            )
            if block
        ]
        if body_blocks:
            body = f"{header}\n\n{'\n\n'.join(body_blocks)}\n\n{tail}"
        else:
            body = f"{header}\n\n{tail}"
        return body, round_end_calc

    return "", ""


def _damaged_target_mentions(
    part_result: CommandPartProcessResult,
    name_dict: dict[str, "CombatCharacterDataFromSpreadsheet"],
) -> str:
    """part_result의 대미지 로그가 가리키는 대상들 중 mastodon 계정이 있는
    대상들을 멘션 문자열로 만든다."""
    target_names = dict.fromkeys(
        entry.target_name
        for entry in part_result.log_entries
        if entry.kind == BattleLogEntryKind.DAMAGE
    )
    accts = [
        data.mastodon_id
        for name in target_names
        if (data := name_dict.get(name)) is not None and data.mastodon_id
    ]
    return " ".join(f"@{acct}" for acct in accts)


def _prefix_named_block(
    char_id: CharacterId,
    block: str,
    part_result: CommandPartProcessResult,
    name_dict: dict[str, "CombatCharacterDataFromSpreadsheet"],
    *,
    include_name_prefix: bool = True,
) -> str:
    """프록시(관리자 대행) 답글은 실제로 행동한 캐릭터가 누구인지 답글 자체만
    보고는 알 수 없으므로(직접 답글과 달리 caster에게 보내는 답글이 아님),
    헤더 앞에 이름을 붙인다. 공격/스킬로 대미지를 입은 대상이 있으면 그
    계정을 헤더 줄에 멘션해 당사자에게 알린다.

    `include_name_prefix=False`면 이름 접두어를 붙이지 않는다 — 라운드
    정산처럼 여러 캐릭터의 결과를 한 게시물에 모아 보여줄 때는, 계산식
    (CW 후속 게시물)을 펼치면 어차피 캐릭터 이름이 나오므로 본문에까지
    중복해서 붙일 필요가 없다는 판단이다. 멘션은 이름 표시 여부와 무관하게
    항상 붙인다."""
    mentions = _damaged_target_mentions(part_result, name_dict)
    header_line, sep, rest = block.partition("\n")
    if mentions:
        header_line = f"{header_line} {mentions}"
    block = header_line + sep + rest
    if not include_name_prefix:
        return block
    escaped_name = escape_markdown(char_id.name)
    if header_line.startswith(f"▹ {escaped_name} |"):
        # 첫 줄이 이미 시전자 이름을 보여주고 있으면 접두어를 붙이는 순간
        # "이름 ▹ 이름 | ..."처럼 중복된다.
        return block
    return f"{escaped_name} {block}"


def _format_named_reply(
    context: "BattlefieldContext",
    char_id: CharacterId,
    part_results: list[CommandPartProcessResult],
    name_dict: dict[str, "CombatCharacterDataFromSpreadsheet"],
    *,
    show_skill_preview: bool = False,
    include_name_prefix: bool = True,
) -> tuple[str, str]:
    """part_results를 커맨드(파트) 하나당 "{이름} 【헤더】" 블록으로 조립한
    (본문, 계산식) 튜플을 반환한다. 여러 파트가 있으면 각각 별도 블록으로
    빈 줄(\\n\\n)로 구분한다. 계산식 블록도 같은 방식으로 캐릭터 이름을
    붙여 어느 행동에 대한 계산식인지 구분할 수 있게 한다(이름 표시 여부와
    무관하게 계산식에는 항상 붙인다 — 펼쳐 봤을 때는 누구 것인지 알아야
    하므로).

    같은 대상의 대미지/회복이 여러 파트에 걸쳐 나와도 본문에는 합산된
    한 줄로만 보이게 하려고, 파트 전체 기준으로 미리 계산한 합산 결과
    (`merged_lines`)와 "이미 본문에 낸 (종류, 대상)" 기록(`emitted`)을
    `format_battle_reply()` 호출마다 공유한다 — 이 함수는 파트를 하나씩
    잘라 개별 블록으로 조립하므로, 공유하지 않으면 각 호출이 자기
    파트만 보고 따로 계산해 합산이 되지 않는다."""
    parts = drop_intermediate_consecutive_moves(part_results)
    merged_lines = {
        **merge_damage_heal_lines(context, parts),
        **merge_stackable_buff_add_lines(parts),
    }
    emitted: set[tuple[BattleLogEntryKind, str]] = set()
    last_buff_adds = last_stackable_buff_add_entries(parts)
    body_blocks = []
    calc_blocks = []
    for part_result in parts:
        body, calc = format_battle_reply(
            context,
            char_id,
            [part_result],
            show_skill_preview=show_skill_preview,
            _merged_lines=merged_lines,
            _emitted=emitted,
            _last_buff_adds=last_buff_adds,
        )
        if body:
            body_blocks.append(
                _prefix_named_block(
                    char_id,
                    body,
                    part_result,
                    name_dict,
                    include_name_prefix=include_name_prefix,
                )
            )
        if calc:
            calc_blocks.append(f"{escape_markdown(char_id.name)} {calc}")
    body = with_persistent_hp_footnote("\n\n".join(body_blocks), parts)
    return body, "\n\n".join(calc_blocks)


def _format_enemy_post_action_results(
    context: "BattlefieldContext",
    post_action_results: dict[CharacterId, list[CommandPartProcessResult]],
    name_dict: dict[str, "CombatCharacterDataFromSpreadsheet"],
) -> tuple[str, str]:
    """ENEMY_POST_ACTION 정산 결과의 (본문, 계산식) 튜플을 반환한다.

    본문은 개별 적 커맨드별로 나누지 않고 전체를 캐릭터(대상)별로 합산한
    한 줄씩으로 조립한다 — 서로 다른 적 여러 기가 같은 아군을 각각 공격해도
    "▹ 대상 | -합계 → hp/max" 한 줄로 합쳐서 보여준다(개별 커맨드 답글의
    spoiler_text 요약과 동일한 방식). 대상 이름/버프 부여 등은 처음 등장한
    순서를 유지한다.

    계산식은 여전히 적 하나당 블록으로 나눠 어느 적의 어느 굴림인지 알 수
    있게 한다(본문과 달리 합산하지 않는다).

    이동은 PRE 선언 시점에 이미 답글로 안내되었으므로 여기서는 제외한다
    (POST 재전개 시 move_list가 빈 채로 남아 헤더만 중복 출력되는 것을 막는다)."""
    all_non_move_results: list[CommandPartProcessResult] = []
    calc_blocks = []
    for user_id, part_results in post_action_results.items():
        non_move_results = [
            r
            for r in part_results
            if r.expanded_part.original_part is None
            or r.expanded_part.original_part.type_ != ActionType.MOVE
        ]
        all_non_move_results.extend(non_move_results)
        _, calc = _format_named_reply(
            context, user_id, non_move_results, name_dict, include_name_prefix=False
        )
        if calc:
            calc_blocks.append(calc)

    # caster_id는 헤더 조립에만 쓰이는데 이 경로에는 헤더가 나오지 않으므로
    # (log_entries가 항상 채워져 있다) 빈 id로 충분하다.
    body_text, _ = format_battle_reply(context, CharacterId(""), all_non_move_results)
    if not body_text:
        body_text = "변동 없음"
    buff_info = _format_granted_buffs_info(context, post_action_results)
    if buff_info:
        body_text = f"{body_text}\n\n{buff_info}"
    return body_text, "\n\n".join(calc_blocks)


def _format_granted_buffs_info(
    context: "BattlefieldContext",
    post_action_results: dict[CharacterId, list[CommandPartProcessResult]],
) -> str:
    """이번 정산에서 새로 부여된 버프들의 설명을 "【버프 정보】\n▹ [{버프
    이름}]: {설명}" 블록으로 모은다. 본문에는 어느 적이 부여했는지, 누구에게
    적용됐는지 나오지 않으므로, 처음 보는 버프가 뭘 하는 버프인지 설명해
    준다. 같은 버프(buff_id)가 여러 명에게 적용돼도 설명은 한 번만
    보여준다.

    설명은 버프 인스턴스의 get_description()으로 얻는다 —
    context.get_buff_data_by_id()로 "버프" 시트를 직접 조회하면 패시브
    스킬이 부여한 버프(스킬_패시브 시트 출신)에서 KeyError가 난다."""
    descriptions: dict[str, str] = {}
    for part_results in post_action_results.values():
        for part_result in part_results:
            for entry in part_result.log_entries:
                if entry.kind != BattleLogEntryKind.BUFF_ADD or entry.buff_id is None:
                    continue
                if entry.buff_id in descriptions:
                    continue
                buff = context.get_buff_instance(
                    CharacterId(entry.target_name), entry.buff_id
                )
                if buff is None:
                    continue
                descriptions[entry.buff_id] = buff.get_description(context)
    if not descriptions:
        return ""
    lines = "\n".join(
        f"▹ [{escape_markdown(buff_id)}]: {escape_markdown(description)}"
        for buff_id, description in descriptions.items()
    )
    return f"**【버프 정보】**\n{lines}"


# ---------------------------------------------------------------------------
# 상시전투 핸들러
# ---------------------------------------------------------------------------


def _cmd_investigation_battle(
    text: str, mentions: list[str], state: "BotState", visibility: str = "public"
) -> AdminCommandResult:
    """[상시전투] 커맨드: 적군을 즉시 배치하고 아군 포지션 선언 대기 안내를 게시한다."""
    (
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        _inventory,
        state.char_dict,
        state.name_dict,
        state.noncombat_char_dict,
    ) = load_battle_data(state.spreadsheet, cache=state.sheet_cache)
    context = PracticeBattlefieldContext(
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        mode=PracticeBattleMode.INVESTIGATION,
        milestone_n=ATTACK_DICE_COUNT,
    )
    manager = PracticeRoundManager(context)
    ps = PracticeBattleState(
        context=context,
        manager=manager,
        mode=PracticeBattleMode.INVESTIGATION,
        expected_accts=list(mentions),
        visibility=visibility,
    )

    errors: list[str] = []

    # 같은 메시지에 포함된 [배치/이름/진영 열]을 파싱해 즉시 등록
    for m in _RE_MANUAL_PLACE.finditer(text):
        name = m.group(1).strip()
        faction_col_str = m.group(2).strip()
        parts = faction_col_str.split()
        if len(parts) < 2:
            errors.append(
                "◊ 캐릭터 배치는 [배치/(캐릭터 이름)/(진영) 0열] 형식을 따라야 합니다. (예시: [배치/늑대/적군 3열])"
            )
            continue
        faction_str, col_str = parts[0], parts[1]
        name = resolve_sheet_character_name(name, state.name_dict)
        data = state.name_dict.get(name)
        if data is None:
            errors.append(f"캐릭터({name})를 찾을 수 없습니다.")
            continue
        try:
            faction = FactionType(faction_str)
            side = SideType.SIDE_1 if faction == FactionType.ALLY else SideType.SIDE_2
            column = BattlefieldColumnIndex.from_str(col_str)
            context.add_character(data, side, column)
        except (ValueError, CommandValidationError) as e:
            errors.append(str(e))

    game_post = (
        f"◊ 상시전투 준비\n참여 대상: {_participant_names(mentions, state)}\n\n"
        "이 게시물에 이어 타래로 각자 포지션을 선언해 주세요.\n"
        "예: [3열]"
    )
    if errors:
        game_post += "\n\n⚠️ 오류:\n" + "\n".join(errors)

    return AdminCommandResult(
        "", game_post, set_practice_prep_from_game_post=True, practice_to_register=ps
    )


def find_practice_by_field_id(
    state: "BotState", field_id: str
) -> Optional[PracticeBattleState]:
    """field_id(전투 개시 게시물 id 고정 값)로 진행 중인 PracticeBattleState를
    찾는다. state.practices는 진행 게시물(tip) id(페이즈 전환마다 바뀜)를
    키로 쓰므로, 안정적인 field_id로 찾으려면 값들을 선형 탐색해야 한다."""
    return next(
        (ps for ps in state.practices.values() if ps.field_id == field_id), None
    )
