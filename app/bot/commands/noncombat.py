import logging
import os
import random
import re
import time
import traceback
from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Callable, Optional

from battle.objects.define import (
    KEYWORD_BOOST_REQUIRED_REVIVAL_COUNT,
    ItemType,
    ValueSourceType,
)
from battle.objects.skill.effects import SkillEffectHeal
from spreadsheets.models.combat import resolve_sheet_character_name
from spreadsheets.models.noncombat import (
    NON_COMBAT_STATS,
    NoncombatCharacterDataFromSpreadsheet,
    NoncombatStatType,
)
from spreadsheets.models.quest import (
    DailyQuestContentData,
    DailyQuestResultMessageData,
    DailyQuestSuccessType,
)
from utils.game_config import current as game_config
from utils.name_matching import (
    find_matching_key,
    find_name_or_alias,
    resolve_matching_key,
    whitespace_tolerant_literal,
)

from bot.load_data import (
    deactivate_special_daily_quest_text,
    get_character_gold,
    load_daily_quest_pools,
    load_daily_quest_result_messages,
    load_general_quest_sheet,
    load_inventory,
    load_item_data,
    load_mysterious_potion_effects,
    update_character_curr_hp,
    update_character_daily_quest_status_id,
    update_character_keyword_date,
    update_character_quest_date,
    update_quest_taken_by,
)
from bot.log_sheets import (
    NoncombatLogInfo,
    append_ledger_row,
    upsert_investigation_session,
)
from bot.noncombat_state import DailyQuestMidState, InvestigationSession

if TYPE_CHECKING:
    from bot.main import BotState

logger = logging.getLogger(__name__)

# 키워드 보정이면 "판정" 뒤에 "+"가 붙는다: [판정+/육체]
_RE_ROLL = re.compile(
    rf"\[{whitespace_tolerant_literal('판정')}(?P<keyword>\+)?\s*/\s*(?P<stat>[^]]+)]"
)
_RE_BARE_BRACKET = re.compile(r"\[([^\]]+)]")
# [NdM] 독립 굴림. 대소문자·공백 무관이며 M 자리는 parse_dice_command() 참고.
_RE_DICE = re.compile(
    r"\[\s*(?P<count>\d+)\s*d\s*(?P<sides>[^\[\]/]*?)\s*]", re.IGNORECASE
)
# 답글 길이를 지키기 위한 상한일 뿐 게임 규칙상의 제한은 아니다.
MAX_DICE_COUNT = 20
MAX_DICE_SIDES = 1_000_000
# world/admin이 판정을 요구할 때 쓰는 표기: [판정: 최소 1인] [지식 7/기술 6, 실패 시 패널티]
# 대상 칸(": 최소 1인")은 생략될 수 있고, 특정 캐릭터만 목표치가 다르면
# [지식 7/「캐릭터」 지식 5]처럼 이름을 앞에 붙인다. 스탯 자리에 스탯이 아닌
# 텍스트를 쓰면 특수 판정이다: [판정] [「캐릭터」 판정_1 6]
_RE_ROLL_TARGET = re.compile(
    rf"\[{whitespace_tolerant_literal('판정')}\s*(?::\s*(?P<subject>[^\]]*))?]"
    r"\s*\*{0,2}\s*\[(?P<targets>[^\]]+)]"
)
# 특수 판정 이름을 견줄 때 무시하는 글자.
_RE_ROLL_NAME_IGNORED = re.compile(r"[\s「」]")
_RE_ROLL_SUBJECT_SEPARATOR = re.compile(r"[,/·]")
_RE_ROLL_TARGET_STAT = re.compile(
    r"^(?:「(?P<name>[^」]+)」\s*)?(?P<stat>.+?)\s*(?P<value>\d+)$"
)
_RE_TRANSFER_ITEM = re.compile(
    rf"\[{whitespace_tolerant_literal('양도')}\s*/\s*([^\]]+)]"
)

# 아이템명은 "사용/" 접두어 없이 인식하므로, 브래킷이 있는 모든 멘션마다
# 아이템 시트를 읽게 된다 — 등록이 자주 바뀌지 않으니 멘션 단위
# SheetCache와 별개로 TTL 캐싱한다.
_ITEM_NAME_CACHE_TTL_SEC = 300

# 뽑은 효과 텍스트 중 체력 회복을 뜻하는 것만 시트에 반영한다.
_RE_MYSTERIOUS_POTION_HEAL_EFFECT = re.compile(r"^체력이 (\d+) 회복된다\.$")
MYSTERIOUS_POTION_ITEM_NAME = "수상한 물약"

# [가방] 목록에서 설명 뒤에 덧붙일 안내 문구. "비전투 소모품"은 설명 자체로
# 자명해 생략하고, "부적"은 앞에 붙는 라벨이라 _BAG_DESCRIPTION_PREFIX에 있다.
_BAG_ITEM_TYPE_SUFFIX: dict[ItemType, str] = {
    ItemType.CONSUMABLE: " 비전투 상황에서도 사용 가능.",
}

# [가방] 목록에서 item_type별로 설명 앞에 붙일 라벨.
_BAG_DESCRIPTION_PREFIX: dict[ItemType, str] = {
    ItemType.CHARM: "부적. ",
}

# 사용하는 아이템이 아니라 [가방]에서 코스트·사거리를 생략한다. 부적의
# 사거리는 효과 범위라 값이 있지만, 사용 사거리로 읽히지 않도록 함께 뺀다.
_BAG_ITEM_TYPES_WITHOUT_COST_RANGE = (
    ItemType.ETC,
    ItemType.NONCOMBAT_CONSUMABLE,
    ItemType.CHARM,
)

# "소모품"은 target_rule에 따라 "(개체/1 · 코스트 N · 사거리 M)"처럼 대상
# 표기를 코스트/사거리와 함께 한 덩어리로 붙인다.
_ITEM_TARGET_RULE_LABELS: dict[str, str] = {
    "SkillTargetRuleSelf": "자신",
    "SkillTargetRuleNamed": "개체/1",
    "SkillTargetRuleNamedWithColumn": "개체+열/1",
    "SkillTargetRuleColumn": "열/1",
    "SkillTargetRuleAllyColumn": "열/1",
}

FREE_EXPLORE_LABEL = "자율 탐사"

# 특정 캐릭터에게만 보이는 상시조사 선택지(QuestData.special_for) 뒤에 붙는 표식.
SPECIAL_VENUE_MARK = "※"

# 한 의뢰에 함께 참여할 수 있는 최대 인원(수락한 캐릭터 포함).
MAX_QUEST_PARTICIPANTS = 4

# bot.main이 이 모듈을 import하므로 거기서 가져오지 못하고 따로 읽는다.
# 상시조사를 수동 진행으로 인계할 때 admin이 아니라 이 계정을 태그한다.
WORLD_MASTODON_ID: str = os.environ["WORLD_MASTODON_ID"]


def parse_roll_command(text: str) -> Optional[tuple[str, bool]]:
    """텍스트에서 [판정/스탯] 패턴을 찾아 (스탯 이름, 키워드 보정 여부)를 반환한다.

    키워드 보정은 "판정" 뒤에 "+"를 붙여 선언한다([판정+/육체]).
    """
    m = _RE_ROLL.search(text)
    if not m:
        return None
    return m.group("stat").strip(), bool(m.group("keyword"))


@dataclass(frozen=True)
class RollTarget:
    """world/admin 게시물이 요구한 판정 목표치.

    스탯 자리에는 비전투 스탯 이름이나 특수 판정 이름이 들어간다. 특수 판정은
    스탯 보정 없이 1d6만으로 목표치와 견준다.
    """

    thresholds: dict[str, int]
    # (world/admin이 부른 캐릭터 이름, 스탯, 목표치). thresholds보다 우선한다.
    character_thresholds: tuple[tuple[str, str, int], ...]
    # 대상 칸 원문("최소 1인", 캐릭터 이름 등). 생략하면 빈 문자열이다.
    subject: str
    penalty: bool


def parse_roll_target(text: str) -> Optional[RollTarget]:
    """world/admin 게시물에서 [판정: 대상] [스탯 N/스탯 N] 표기를 찾는다."""
    m = _RE_ROLL_TARGET.search(text)
    if not m:
        return None
    thresholds: dict[str, int] = {}
    character_thresholds: list[tuple[str, str, int]] = []
    penalty = False
    for chunk in m.group("targets").split(","):
        for item in chunk.split("/"):
            item = item.strip()
            stat_match = _RE_ROLL_TARGET_STAT.match(item)
            # 스탯 이름이면 늘 일반 판정이다. 그 밖의 텍스트는 패널티 표기가
            # 아닐 때만 특수 판정 이름으로 읽는다("실패 시 패널티 1" 등).
            if stat_match and (
                stat_match.group("stat") in NON_COMBAT_STATS or "패널티" not in item
            ):
                stat = stat_match.group("stat").strip()
                value = int(stat_match.group("value"))
                if stat_match.group("name"):
                    name = stat_match.group("name").strip()
                    character_thresholds.append((name, stat, value))
                else:
                    thresholds[stat] = value
            elif "패널티" in item:
                penalty = True
    if not thresholds and not character_thresholds:
        return None
    return RollTarget(
        thresholds=thresholds,
        character_thresholds=tuple(character_thresholds),
        subject=(m.group("subject") or "").strip(),
        penalty=penalty,
    )


def _roll_threshold(
    target: RollTarget, stat_name: str, char_name: str, state: "BotState"
) -> Optional[tuple[str, int]]:
    """이 캐릭터가 굴린 판정에 적용할 (판정 이름, 목표치). 없으면 일반 판정이다.

    대상 칸이 캐릭터를 지목했다면 그 캐릭터의 판정에만 적용한다. 등록된
    캐릭터 이름이 하나도 없는 대상 칸("최소 1인" 등)은 누구나 굴릴 수 있는
    판정이다.

    특수 판정 이름은 공백과 「」를 무시하고 견준다. 「이름」이 등록된 캐릭터가
    아니면 그 캐릭터 전용 목표치가 아니라 「이름」까지 판정 이름의 일부로 본다
    — 캐릭터가 아닌 대상을 판정 이름에 넣는 표기를 그 캐릭터 전용 목표치로
    읽으면 아무도 굴릴 수 없는 판정이 된다.

    대상 칸과 「이름」은 캐릭터 별명("name_alias")으로도 받는다.
    """
    # 판정은 "캐릭터" 시트 캐릭터만 굴리므로 별명도 그 캐릭터끼리만 견준다.
    aliases_by_name = {
        c.name: (data.name_aliases if (data := state.name_dict.get(c.name)) else ())
        for c in state.noncombat_char_dict.values()
    }
    named = {
        found
        for label in _RE_ROLL_SUBJECT_SEPARATOR.split(target.subject)
        if (found := find_name_or_alias(label.strip(), aliases_by_name)) is not None
    }
    if named and char_name not in named:
        return None
    thresholds = dict(target.thresholds)
    for label, stat, value in target.character_thresholds:
        if (owner := find_name_or_alias(label, aliases_by_name)) is not None:
            if owner == char_name and _same_roll_name(stat, stat_name):
                return stat, value
        elif stat not in NON_COMBAT_STATS:
            thresholds.setdefault(f"「{label}」 {stat}", value)
    for stat, value in thresholds.items():
        if _same_roll_name(stat, stat_name):
            return stat, value
    return None


def _same_roll_name(a: str, b: str) -> bool:
    """판정 이름을 공백과 「」 차이 없이 견준다."""
    return _RE_ROLL_NAME_IGNORED.sub("", a) == _RE_ROLL_NAME_IGNORED.sub("", b)


def get_cached_item_names(state: "BotState") -> frozenset[str]:
    """등록된 아이템 id 목록을 TTL 캐싱해 반환한다.

    브래킷이 있는 멘션마다 아이템 시트를 새로 읽지 않도록, 멘션마다 갱신되는
    SheetCache와 별개로 state에 직접 캐싱해 둔다(만료 전까지는 여러 멘션에
    걸쳐 재사용됨).
    """
    now = time.monotonic()
    if (
        state.item_name_cache is None
        or now - state.item_name_cache_loaded_at > _ITEM_NAME_CACHE_TTL_SEC
    ):
        item_dict = load_item_data(state.spreadsheet, cache=state.sheet_cache)
        state.item_name_cache = frozenset(item_dict.keys())
        state.item_name_cache_loaded_at = now
    return state.item_name_cache


def parse_bare_item_command(
    text: str, state: "BotState"
) -> Optional[tuple[str, Optional[str], int]]:
    """텍스트에서 [아이템명(/대상)(/개수)] 패턴을 찾아 (등록된 표기의 아이템명,
    대상 또는 None, 개수)를 반환한다. 전투 중과 동일하게 "사용/" 같은 접두어
    없이 아이템명으로 바로 시작한다 — 첫 토큰이 실제 등록된 아이템명과
    일치할 때만 아이템 사용으로 인식하고, 그 외 대괄호 텍스트(다른 커맨드,
    사담 등)는 조용히 무시한다(아이템명이 다른 커맨드 키워드와 겹치지
    않는다는 전제).
    """
    m = _RE_BARE_BRACKET.search(text)
    if not m:
        return None
    item_name, target, count = _parse_item_args(m.group(1))
    if not item_name:
        return None
    resolved_name = find_matching_key(item_name, get_cached_item_names(state))
    if resolved_name is None:
        return None
    return resolved_name, target, count


def parse_transfer_item_args(text: str) -> Optional[tuple[str, Optional[str], int]]:
    """텍스트에서 [양도/아이템/대상(/개수)] 패턴을 찾아 (아이템명, 대상 또는 None, 개수)를 반환한다."""
    m = _RE_TRANSFER_ITEM.search(text)
    if not m:
        return None
    return _parse_item_args(m.group(1))


def _parse_item_args(raw: str) -> tuple[str, Optional[str], int]:
    """'아이템명(/대상)(/개수)' 형태를 파싱한다. 대상·개수는 순서 무관하게 인식한다."""
    tokens = [t.strip() for t in raw.split("/") if t.strip()]
    item_name = tokens[0] if tokens else ""
    target: Optional[str] = None
    count = 1
    for token in tokens[1:]:
        count_match = re.fullmatch(r"(\d+)\s*개?", token)
        if count_match:
            count = int(count_match.group(1))
        else:
            target = token
    return item_name, target, count


def _main_battle_participants(state: "BotState") -> set[str]:
    """본 전투에 배치된 캐릭터 이름.

    본 전투는 GM이 고친 시트 체력을 페이즈 전환 때 전장으로 들이므로, 전투
    밖에서 시트 체력을 바꾸면 코스트 없이 회복하는 구멍이 된다. 상시전투는
    비실시간으로 며칠씩 이어지므로 그동안 아이템을 묶어 두지 않는다.
    """
    if state.session is None:
        return set()
    return {char_id.name for char_id in state.session.context.characters}


_IN_BATTLE_ITEM_USE_MESSAGE = (
    "◊ 전투 도중에는 전투 커맨드로만 아이템을 사용할 수 있습니다."
)
_IN_BATTLE_TRANSFER_MESSAGE = "◊ 전투 도중에는 아이템을 양도할 수 없습니다."


# ---------------------------------------------------------------------------
# 판정
# ---------------------------------------------------------------------------


def handle_roll(
    acct: str,
    stat_name: str,
    state: "BotState",
    *,
    keyword_boost: bool = False,
    target: Optional[RollTarget] = None,
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """[판정/스탯] → 1d6 + 스탯값 계산 후 결과 텍스트 반환.

    스탯 자리가 스탯 이름이 아니면 특수 판정이다. 스레드의 world/admin
    게시물이 그 이름으로 목표치를 요구했을 때만 받고, 스탯 보정 없이 1d6
    그대로 목표치와 견준다. 요구가 없으면 오타일 수 있으므로 알 수 없는
    스탯으로 거부한다.

    `keyword_boost`(=[판정+/스탯])면 굴리지 않고 자동 성공으로 처리하며 체력을
    소모한다.
    조건(부활 횟수·이번 진행 미사용·체력)을 만족하지 못하면 판정 자체를 하지
    않고 오류를 반환한다 — 체력만 깎이고 성공 처리가 빠지는 상태를 만들지 않기
    위함이다.
    """
    command_text = f"[판정{'+' if keyword_boost else ''}/{stat_name}]"
    unknown_stat_msg = (
        f"◊ 알 수 없는 스탯입니다. 사용 가능한 스탯: {'·'.join(NON_COMBAT_STATS)}"
    )
    is_special = stat_name not in NON_COMBAT_STATS
    if is_special and target is None:
        return unknown_stat_msg, NoncombatLogInfo(
            command_text=command_text, result=unknown_stat_msg
        )

    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", None

    threshold_info = (
        _roll_threshold(target, stat_name, char_data.name, state)
        if target is not None
        else None
    )
    if is_special and threshold_info is None:
        return unknown_stat_msg, NoncombatLogInfo(
            command_text=command_text, result=unknown_stat_msg
        )
    # 목표치 줄과 키워드 보정 줄에는 게시물이 적은 표기로 판정 이름을 쓴다.
    roll_name, threshold = threshold_info or (stat_name, None)

    today = date.today().isoformat()
    if keyword_boost:
        error = _check_noncombat_keyword_available(char_data, today)
        if error is not None:
            return error, NoncombatLogInfo(command_text=command_text, result=error)

    if keyword_boost:
        reply = f"◊ 판정: {roll_name} — 키워드 보정 사용"
        dice_roll = ""
        result = "「자동 성공」"
        if threshold is not None:
            reply += f"\n↳ 목표치: {roll_name} {threshold} — **성공**"
            result += f" 목표치 {threshold} 성공"
    else:
        dice = random.randint(1, 6)
        if is_special:
            total = dice
            reply = f"◊ 판정: {dice}[1d6] → 「{total}」"
            dice_roll = f"{dice}"
        else:
            stat_val = char_data.get_noncombat_stat(NoncombatStatType(stat_name))
            total = dice + stat_val
            reply = f"◊ 판정: {stat_val}[{stat_name}] + {dice}[1d6] → 「{total}」"
            dice_roll = f"{dice}+{stat_val}"
        result = f"「{total}」"
        if target is not None and threshold is not None:
            verdict = "성공" if total >= threshold else "실패"
            penalty_note = (
                " (패널티 적용)" if verdict == "실패" and target.penalty else ""
            )
            reply += (
                f"\n↳ 목표치: {roll_name} {threshold} — **{verdict}**{penalty_note}"
            )
            result += f" 목표치 {threshold} {verdict}{penalty_note}"

    if keyword_boost:
        reply += "\n" + _consume_noncombat_keyword(acct, char_data, today, state)

    return reply, NoncombatLogInfo(
        command_text=command_text,
        dice_roll=dice_roll,
        result=result,
    )


def _check_noncombat_keyword_available(
    char_data: "NoncombatCharacterDataFromSpreadsheet", today: str
) -> Optional[str]:
    """비전투 키워드 보정 사용 조건을 확인하고, 못 쓰면 오류 문구를 반환한다."""
    if char_data.revival_count < KEYWORD_BOOST_REQUIRED_REVIVAL_COUNT:
        return (
            f"◊ 키워드 보정은 부활 횟수가"
            f" {KEYWORD_BOOST_REQUIRED_REVIVAL_COUNT}회 이상인 캐릭터만"
            " 사용할 수 있습니다."
        )
    if char_data.keyword_date == today:
        return "◊ 키워드 보정은 오늘 이미 사용했습니다."
    if char_data.curr_hp <= game_config().keyword_boost_hp_cost:
        return (
            f"◊ 키워드 보정은 체력 {game_config().keyword_boost_hp_cost}을 소모하므로"
            " 체력이 그보다 많아야 합니다."
            + ("" if char_data.hide_hp else f" (현재 체력: {char_data.curr_hp})")
        )
    return None


def _consume_noncombat_keyword(
    acct: str,
    char_data: "NoncombatCharacterDataFromSpreadsheet",
    today: str,
    state: "BotState",
) -> str:
    """비전투 키워드 보정의 대가(체력 소모 + 사용 날짜)를 시트에 반영하고 안내
    문구를 반환한다.

    이미 굴림 결과를 만든 뒤라 여기서 예외를 위로 던지면 판정 답글 자체가
    사라진다 — 실패는 흡수하고 로깅한 뒤, admin이 수동으로 맞출 수 있도록
    답글에 실패 사실만 밝힌다.
    """
    new_hp = char_data.curr_hp - game_config().keyword_boost_hp_cost
    try:
        update_character_curr_hp(
            state.spreadsheet, char_data.name, new_hp, cache=state.sheet_cache
        )
        update_character_keyword_date(
            state.spreadsheet, char_data.name, today, cache=state.sheet_cache
        )
    except Exception:
        logger.exception("비전투 키워드 보정 대가 반영 실패: %s", char_data.name)
        return (
            "⚠️ 키워드 보정 대가(체력 소모) 반영에 실패했습니다."
            " 관리자에게 문의해 주세요."
        )

    # 같은 멘션 처리 중 다시 조회될 수 있으므로 인메모리 값도 맞춰 둔다.
    state.noncombat_char_dict[acct] = replace(
        char_data, curr_hp=new_hp, keyword_date=today
    )
    return (
        f"↳ 키워드 보정 사용: 체력 {game_config().keyword_boost_hp_cost} 소모"
        f" (→ {_hp_fraction(new_hp, char_data.max_hp, char_data.hide_hp)})"
    )


def parse_dice_command(text: str) -> Optional[tuple[int, str]]:
    """텍스트에서 [NdM] 패턴을 찾아 (주사위 개수, M 자리의 원문)을 반환한다.

    개수는 숫자로 시작해야 매칭한다 — 그래야 "d"가 들어간 다른 대괄호를 주사위로
    오인하지 않는다. M 자리는 느슨하게 캡처한다 — [1d0]·[1dx]처럼 잘못된 입력도
    일단 매칭해야 오류 답글을 보낼 수 있다. 엄격하게 숫자만 받으면 무응답이
    되어 사용자가 무엇이 잘못됐는지 알 수 없다.
    """
    m = _RE_DICE.search(text)
    if not m:
        return None
    return int(m.group("count")), m.group("sides")


def handle_dice(
    acct: str, count: int, sides_text: str, state: "BotState"
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """[NdM] → 1~M 주사위 N개의 굴림 결과를 반환한다.

    1개면 기존 [1d100]과 같은 `◊ 1d20 → 「13」`, 여러 개면 각 눈을 보이도록
    `◊ 2d6: 1 + 1 → 「2」`로 답한다.
    """
    command_text = f"[{count}D{sides_text}]"
    sides = int(sides_text) if sides_text.isascii() and sides_text.isdigit() else 0
    if not 1 <= count <= MAX_DICE_COUNT:
        msg = f"◊ 주사위 개수는 1개 이상 {MAX_DICE_COUNT}개 이하로 적어 주세요. (예: [2d6])"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)
    if not 1 <= sides <= MAX_DICE_SIDES:
        msg = (
            "◊ 주사위 면 수는 1 이상"
            f" {MAX_DICE_SIDES:,} 이하의 정수로 적어 주세요. (예: [1d100])"
        )
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", None

    rolls = [random.randint(1, sides) for _ in range(count)]
    total = sum(rolls)
    dice_roll = " + ".join(str(roll) for roll in rolls)
    if count == 1:
        reply = f"◊ 1d{sides} → 「{total}」"
    else:
        reply = f"◊ {count}d{sides}: {dice_roll} → 「{total}」"
    return reply, NoncombatLogInfo(
        command_text=f"[{count}D{sides}]", dice_roll=dice_roll, result=f"「{total}」"
    )


# ---------------------------------------------------------------------------
# 비전투 아이템 사용/양도
# ---------------------------------------------------------------------------


def _compute_heal_amount(
    effect: SkillEffectHeal, target_max_hp: int, count: int
) -> Optional[int]:
    """비전투에서 지원하는 value_source(고정값/최대 체력 %)에 한해 회복량을 계산한다."""
    if effect.value_source == ValueSourceType.FIXED:
        return (effect.value or 0) * count
    if effect.value_source == ValueSourceType.STAT_MAX_HP:
        return (target_max_hp * (effect.value or 0) // 100) * count
    return None


def _hp_fraction(curr_hp: int, max_hp: int, hidden: bool) -> str:
    """답글의 "현재/최대" 체력. 시트의 hide_hp가 켜진 캐릭터는 "?/?"로 가린다."""
    return "?/?" if hidden else f"{curr_hp}/{max_hp}"


def _format_noncombat_result_line(
    target_name: str, delta: int, current_value: int, max_value: int, hidden: bool
) -> str:
    """전투 중 결과 표시(battle_reply_text.py의 merge_damage_heal_lines가 만드는
    "▹ 대상 | ±값 → 현재/최대")와 동일한 형식으로 한 줄을 만든다. 회복/피해 등
    효과 종류별로 문구를 새로 짓지 않고 이 한 형식만 재사용한다.
    """
    sign = "+" if delta >= 0 else ""
    return (
        f"▹ {target_name} | {sign}{delta}"
        f" → {_hp_fraction(current_value, max_value, hidden)}"
    )


def handle_use_item(
    acct: str,
    item_name: str,
    target_name: Optional[str],
    count: int,
    state: "BotState",
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """[아이템명(/대상)(/개수)] → 비전투 상황에서 즉시 아이템 효과를 적용한다.
    전투 중과 동일하게 "사용/" 같은 접두어 없이 아이템명으로 바로 시작한다.

    "소모품"(item_type)은 전투용 스테이터스를 그대로 재사용해 회복(Heal) 효과만
    지원한다. "비전투 소모품"은 effect가 없고 자신만을 대상으로 아이템별
    전용 로직(_NONCOMBAT_ITEM_HANDLERS)으로 처리된다.
    """
    command_text = (
        f"[{item_name}" + (f"/{target_name}" if target_name else "") + f"/{count}개]"
    )

    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", None

    user_name = char_data.name
    target_char_name = target_name or user_name
    in_battle = _main_battle_participants(state)
    if user_name in in_battle:
        return _IN_BATTLE_ITEM_USE_MESSAGE, NoncombatLogInfo(
            command_text=command_text, result=_IN_BATTLE_ITEM_USE_MESSAGE
        )

    try:
        item_dict = load_item_data(state.spreadsheet, cache=state.sheet_cache)
        inventory = load_inventory(state.spreadsheet, cache=state.sheet_cache)
        inventory.cache = state.sheet_cache
    except Exception as e:
        msg = f"◊ 아이템 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    item_name = resolve_matching_key(item_name, item_dict.keys())
    item = item_dict.get(item_name)
    if item is None:
        msg = "◊ 등록되지 않은 아이템입니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)
    if item.item_type not in (ItemType.CONSUMABLE, ItemType.NONCOMBAT_CONSUMABLE):
        msg = "◊ 사용할 수 없는 아이템입니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    if item.item_type == ItemType.NONCOMBAT_CONSUMABLE:
        resolved_target = resolve_sheet_character_name(
            target_char_name, state.name_dict
        )
        if resolved_target != user_name:
            msg = "◊ 자신에게만 사용할 수 있는 아이템입니다."
            return msg, NoncombatLogInfo(command_text=command_text, result=msg)
        # 플레이어에게 미구현은 미등록과 다를 바 없으므로 같은 메시지로
        # 거절한다. 소비 전에 확인해야 아이템이 헛되이 사라지지 않는다.
        if item_name not in _NONCOMBAT_ITEM_HANDLERS:
            msg = "◊ 등록되지 않은 아이템입니다."
            return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    owned = inventory.get_count(user_name, item_name)
    if owned < count:
        msg = f"◊ 보유한 「{item_name}」의 수가 부족합니다. (현재 {owned}개)"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    if item.item_type == ItemType.NONCOMBAT_CONSUMABLE:
        try:
            inventory.consume(user_name, item_name, count)
        except Exception as e:
            msg = f"◊ 아이템 사용 처리 중 오류가 발생했습니다: {e}"
            return msg, NoncombatLogInfo(
                command_text=command_text,
                result=msg,
                error_trace=traceback.format_exc(),
            )
        return _NONCOMBAT_ITEM_HANDLERS[item_name](
            user_name, count, state, command_text
        )

    if not isinstance(item.effect, SkillEffectHeal):
        msg = f"◊ '{item_name}'은(는) 비전투 상황에서 지원하지 않는 효과입니다. (회복 아이템만 사용 가능)"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    target_char_name = resolve_sheet_character_name(target_char_name, state.name_dict)
    target_data = state.name_dict.get(target_char_name)
    if target_data is None:
        msg = f"◊ 대상 캐릭터('{target_char_name}')를 찾을 수 없습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)
    if target_char_name in in_battle:
        return _IN_BATTLE_ITEM_USE_MESSAGE, NoncombatLogInfo(
            command_text=command_text, result=_IN_BATTLE_ITEM_USE_MESSAGE
        )

    heal_amount = _compute_heal_amount(item.effect, target_data.max_hp, count)
    if heal_amount is None:
        msg = f"◊ '{item_name}'의 회복 방식은 비전투 상황에서 지원하지 않습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)
    # heal_amount가 not None이면 _compute_heal_amount()가 FIXED/STAT_MAX_HP
    # 분기를 탔다는 뜻이므로 value_source도 이미 채워져 있다.
    assert item.effect.value_source is not None

    prev_hp = target_data.curr_hp or 0
    new_hp = min(target_data.max_hp, prev_hp + heal_amount)

    try:
        update_character_curr_hp(
            state.spreadsheet, target_char_name, new_hp, cache=state.sheet_cache
        )
        inventory.consume(user_name, item_name, count)
    except Exception as e:
        msg = f"◊ 아이템 사용 처리 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    result_line = _format_noncombat_result_line(
        target_char_name, heal_amount, new_hp, target_data.max_hp, target_data.hide_hp
    )
    reply = f"◊ {item_name} {count}개를 사용했습니다.\n\n{result_line}"
    return reply, NoncombatLogInfo(
        command_text=command_text,
        dice_roll=f"{item.effect.value_source.value}×{count}",
        result=result_line,
    )


_MYSTERIOUS_POTION_EFFECT_JOINER = " 그리고…… "


def _handle_mysterious_potion(
    user_name: str, count: int, state: "BotState", command_text: str
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """ "수상한 물약" 사용 → "수상한 효과" 시트에서 무작위 효과 텍스트를
    count개 뽑아(중복 허용) " 그리고…… "로 이어붙여 답글로 낸다. 체력
    회복을 뜻하는 텍스트("체력이 N 회복된다.")가 여러 개 뽑히면 회복량을
    합산해 캐릭터 스프레드시트에 한 번만 반영한다.
    """
    try:
        effects = load_mysterious_potion_effects(
            state.spreadsheet, cache=state.sheet_cache
        )
    except Exception as e:
        msg = f"◊ 수상한 효과 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )
    if not effects:
        msg = "◊ '수상한 물약'의 효과 목록이 비어 있습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    effect_texts = random.choices(effects, k=count)
    combined_effects = _MYSTERIOUS_POTION_EFFECT_JOINER.join(effect_texts)
    first_line = f"수상한 물약을 마셨다. ……어라? {combined_effects}"
    lines = [first_line]

    total_heal = sum(
        int(heal_match.group(1))
        for heal_match in (
            _RE_MYSTERIOUS_POTION_HEAL_EFFECT.match(text) for text in effect_texts
        )
        if heal_match is not None
    )
    target_data = state.name_dict.get(user_name)
    if total_heal > 0 and target_data is not None:
        prev_hp = target_data.curr_hp or 0
        new_hp = min(target_data.max_hp, prev_hp + total_heal)
        try:
            update_character_curr_hp(
                state.spreadsheet, user_name, new_hp, cache=state.sheet_cache
            )
            lines[0] += (
                f" ({_hp_fraction(new_hp, target_data.max_hp, target_data.hide_hp)})"
            )
        except Exception as e:
            lines.append(f"◊ 체력 반영 중 오류가 발생했습니다: {e}")

    lines += [
        "",
        "◊ 효과는 자정 혹은 스토리 진행 전까지 지속됩니다. 기존에 진행 중이던 대화에는 반영되지 않습니다.",
    ]
    reply = "\n".join(lines)
    return reply, NoncombatLogInfo(command_text=command_text, result=combined_effects)


# "비전투 소모품" 아이템명 → 전용 처리 함수. 여기 없는 아이템은
# handle_use_item()이 소비 전에 "등록되지 않은 아이템"으로 거절한다.
_NONCOMBAT_ITEM_HANDLERS: dict[
    str, Callable[[str, int, "BotState", str], tuple[str, Optional[NoncombatLogInfo]]]
] = {
    MYSTERIOUS_POTION_ITEM_NAME: _handle_mysterious_potion,
}


def handle_transfer_item(
    acct: str,
    item_name: str,
    target_name: Optional[str],
    count: int,
    state: "BotState",
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """[양도/아이템/대상(/개수)] → 대상에게 아이템을 양도하고 인벤토리를 갱신한다."""
    command_text = f"[양도/{item_name}/{target_name}/{count}개]"

    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", None

    user_name = char_data.name

    if not target_name:
        msg = "◊ 양도할 대상을 지정해 주세요. 예: [양도/포션/동료]"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    target_name = resolve_sheet_character_name(target_name, state.name_dict)
    if target_name not in state.name_dict:
        msg = f"◊ 대상 캐릭터('{target_name}')를 찾을 수 없습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    if {user_name, target_name} & _main_battle_participants(state):
        return _IN_BATTLE_TRANSFER_MESSAGE, NoncombatLogInfo(
            command_text=command_text, result=_IN_BATTLE_TRANSFER_MESSAGE
        )

    try:
        item_dict = load_item_data(state.spreadsheet, cache=state.sheet_cache)
        inventory = load_inventory(state.spreadsheet, cache=state.sheet_cache)
        inventory.cache = state.sheet_cache
    except Exception as e:
        msg = f"◊ 아이템 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    item_name = resolve_matching_key(item_name, item_dict.keys())
    if item_name not in item_dict:
        msg = "◊ 등록되지 않은 아이템입니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    owned = inventory.get_count(user_name, item_name)
    if owned < count:
        msg = f"◊ 보유한 「{item_name}」의 수가 부족합니다. (현재 {owned}개)"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    try:
        inventory.consume(user_name, item_name, count)
        inventory.grant(target_name, item_name, count)
    except Exception as e:
        msg = f"◊ 아이템 양도 처리 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    result_text = f"{user_name} → {target_name}에게 '{item_name}' {count}개 양도"
    reply = f"◊ {target_name}에게 「{item_name}」 {count}개를 양도했습니다."
    return reply, NoncombatLogInfo(command_text=command_text, result=result_text)


def handle_bag(acct: str, state: "BotState") -> tuple[str, Optional[NoncombatLogInfo]]:
    """[가방] → 소지금과 보유 아이템 목록을 출력한다. 어떤 맥락에서도 사용 가능."""
    command_text = "[가방]"
    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", None

    try:
        item_dict = load_item_data(state.spreadsheet, cache=state.sheet_cache)
        inventory = load_inventory(state.spreadsheet, cache=state.sheet_cache)
    except Exception as e:
        msg = f"◊ 소지품 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    owned = inventory.items_for_character(char_data.name)
    lines = [f"◊ {char_data.name}의 소지품", "", f"▹ 소지금: {char_data.gold}G"]
    for item_name, count in owned.items():
        item = item_dict.get(item_name)
        if item is None:
            lines.append(f"▹ {item_name}×{count}: (아이템 정보를 찾을 수 없습니다)")
            continue
        usable_suffix = _BAG_ITEM_TYPE_SUFFIX.get(item.item_type, "")
        description_prefix = _BAG_DESCRIPTION_PREFIX.get(item.item_type, "")

        info_parts = []
        if item.item_type == ItemType.CONSUMABLE:
            target_label = _ITEM_TARGET_RULE_LABELS.get(
                item.target_rule, item.target_rule
            )
            info_parts.append(target_label)
        if item.item_type not in _BAG_ITEM_TYPES_WITHOUT_COST_RANGE:
            info_parts.append(f"코스트 {item.cost}")
            info_parts.append(f"사거리 {item.attack_range}")
        info_prefix = f"({' · '.join(info_parts)}) " if info_parts else ""

        lines.append(
            f"▹ {item_name}×{count}: {info_prefix}{description_prefix}"
            f"{item.description}{usable_suffix}"
        )

    reply = "\n".join(lines)
    return reply, NoncombatLogInfo(
        command_text=command_text, result=f"소지품 조회: {char_data.name}"
    )


# ---------------------------------------------------------------------------
# 일일 의뢰
# ---------------------------------------------------------------------------


def _choose_daily_quest_pool[T: (DailyQuestContentData, DailyQuestResultMessageData)](
    entries: list[T], acct: str
) -> list[T]:
    """전용과 일반 중 이번에 뽑을 쪽의 항목들을 돌려준다. acct가 받을 항목이
    하나도 없으면 빈 목록이다."""
    general = [e for e in entries if not e.special_for]
    special = [e for e in entries if acct in e.special_for]
    chance = game_config().daily_quest_special_chance_percent / 100
    if special and (not general or random.random() < chance):
        return special
    return general


def handle_daily_quest_start(
    acct: str, state: "BotState"
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """[의뢰] → 오늘 이미 했으면 거절 / 아니면 랜덤 의뢰 내용 반환."""
    command_text = "[의뢰]"
    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", None

    today = date.today().isoformat()
    if char_data.daily_quest_date == today:
        msg = "오늘은 이미 의뢰 하나를 해결했다. 의욕 넘치는 모험가에게도 휴식은 필요한 법이니 이만 쉬도록 하자."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    try:
        pools = load_daily_quest_pools(state.spreadsheet, cache=state.sheet_cache)
    except Exception as e:
        msg = f"◊ 의뢰 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    quests = _choose_daily_quest_pool(pools.quest_contents, acct)
    if not (pools.client_categories and pools.client_names and quests):
        msg = "◊ 현재 받을 수 있는 의뢰가 없습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    client_category = random.choice(pools.client_categories)
    client_name = random.choice(pools.client_names)
    quest = random.choices(quests, weights=[q.weight for q in quests])[0]
    quest_content = quest.text
    deactivate_special_daily_quest_text(
        state.spreadsheet, quest, cache=state.sheet_cache
    )

    state.noncombat.daily_quest_mid[acct] = DailyQuestMidState(bot_reply_post_id=0)

    reply = (
        f"{client_category} {client_name} {quest_content}. 어떻게 할까?\n"
        "\n◊ [판정/(육체·지식·인간·마법·기술 중 택1)] 형식으로 답글을 달아 의뢰를 수행할 수 있습니다."
    )
    return reply, NoncombatLogInfo(
        command_text=command_text,
        result=f"의뢰 배정: {client_category} {client_name} {quest_content}",
    )


def finalize_daily_quest_mid(acct: str, post_id: int, state: "BotState") -> None:
    """봇이 의뢰 안내 게시물을 올린 뒤, 해당 포스트 ID를 mid_state에 기록한다.

    스프레드시트에도 함께 기록해 둔다 — 봇이 재기동되면 인메모리 mid_state는
    사라지지만(main()의 재기동 복원이 대상으로 삼지 않음), 이 판정 대기
    포스트 ID를 캐릭터 시트에서 다시 읽어 복원할 수 있다. 저장에 실패해도
    사용자에게는 이미 의뢰 안내 게시물이 정상적으로 전달된 뒤라 진행 자체를
    막지 않는다 — 재기동 복원만 안 될 뿐, 지금 이 프로세스가 살아있는 동안은
    인메모리 mid_state로 정상 진행된다.
    """
    mid = state.noncombat.daily_quest_mid.get(acct)
    if mid is None:
        return
    mid.bot_reply_post_id = post_id

    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return
    try:
        update_character_daily_quest_status_id(
            state.spreadsheet, char_data.name, str(post_id), cache=state.sheet_cache
        )
    except Exception:
        logger.exception("일일 의뢰 진행 상태 저장 실패(재기동 복원용)")


def handle_daily_quest_roll(
    acct: str, stat_name: str, state: "BotState"
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """일일 의뢰 판정 답글 → 굴림 결과 + 1G 지급 + 스프레드시트 업데이트."""
    command_text = f"[판정/{stat_name}] (일일 의뢰)"
    if stat_name not in NON_COMBAT_STATS:
        msg = f"◊ 알 수 없는 스탯입니다. 사용 가능한 스탯: {'·'.join(NON_COMBAT_STATS)}"
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    char_data = state.noncombat_char_dict.get(acct)
    if char_data is None:
        return "◊ 등록된 캐릭터를 찾을 수 없습니다.", None

    mid = state.noncombat.daily_quest_mid.get(acct)
    if mid is None:
        msg = "◊ 진행 중인 의뢰가 없습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    stat_type = NoncombatStatType(stat_name)
    stat_val = char_data.get_noncombat_stat(stat_type)
    dice = random.randint(1, 6)
    total = dice + stat_val

    if total >= 7:
        success_type = DailyQuestSuccessType.GREAT_SUCCESS
    elif total >= 5:
        success_type = DailyQuestSuccessType.SUCCESS
    else:
        success_type = DailyQuestSuccessType.CLOSE_SUCCESS

    result_message: Optional[DailyQuestResultMessageData] = None
    try:
        result_messages = load_daily_quest_result_messages(
            state.spreadsheet, cache=state.sheet_cache
        )
        pool = _choose_daily_quest_pool(
            [m for m in result_messages if m.success_type == success_type], acct
        )
        if pool:
            result_message = random.choice(pool)
    except Exception:
        logger.exception("일일 의뢰 결과 메시지 로드 실패")

    judgment = f"{success_type.value}!"
    if result_message is not None:
        judgment += f" {result_message.message}"

    # gold 컬럼은 봇이 직접 갱신하지 않는다 — "가계부" 시트 기록을 근거로
    # 시트 수식이 계산한다. 이 값은 가계부 기록·재조회가 실패했을 때만 쓰이는
    # 예상치이고, 정상 경로에서는 아래에서 실제 값으로 덮어써진다.
    new_gold = char_data.gold + 1
    today = date.today().isoformat()

    errors: list[str] = []
    save_succeeded = True
    save_error_trace: Optional[str] = None
    try:
        update_character_quest_date(
            state.spreadsheet, char_data.name, today, cache=state.sheet_cache
        )
    except Exception as e:
        save_succeeded = False
        save_error_trace = traceback.format_exc()
        errors.append(f"스프레드시트 저장 실패: {e}")

    # 저장에 실패하면 mid 상태를 남겨 두어 같은 게시물에 재시도할 수 있게 한다.
    if save_succeeded:
        del state.noncombat.daily_quest_mid[acct]
        if result_message is not None:
            deactivate_special_daily_quest_text(
                state.spreadsheet, result_message, cache=state.sheet_cache
            )
        ledger_appended = False
        try:
            append_ledger_row(
                state.spreadsheet,
                today,
                char_data.name,
                "일일 의뢰",
                1,
                cache=state.sheet_cache,
            )
            ledger_appended = True
        except Exception:
            logger.exception("가계부 기록 실패")

        if ledger_appended:
            # 로컬 계산으로 대신하면 가계부에 이미 있던 다른 변동(수동 지급
            # 등)을 놓치므로, 수식이 반영된 값을 다시 읽는다.
            try:
                if state.sheet_cache is not None:
                    state.sheet_cache.invalidate("캐릭터")
                new_gold = get_character_gold(
                    state.spreadsheet, char_data.name, cache=state.sheet_cache
                )
            except Exception:
                logger.exception("소지금 재조회 실패")

    result = (
        f"◊ 판정: {stat_val}[{stat_name}] + {dice}[1d6] → 「{total}」\n{judgment}\n"
    )
    if save_succeeded:
        result += f"\n의뢰를 완수했다. 사례로 1G를 획득했다. (소지금: {new_gold}G)"
    else:
        result += (
            "의뢰 결과 저장에 실패했습니다. 이 답글에 다시 답글로 재시도해 주세요."
        )
    if errors:
        result += "\n◊ " + "; ".join(errors)
    return result, NoncombatLogInfo(
        command_text=command_text,
        dice_roll=f"{dice}+{stat_val}",
        result=f"「{total}」 {judgment}" + ("" if save_succeeded else " (저장 실패)"),
        error_trace=save_error_trace,
    )


# ---------------------------------------------------------------------------
# 상시조사
# ---------------------------------------------------------------------------


def handle_investigation_start(
    accts: list[str], state: "BotState"
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """[상시조사] → '일반 의뢰' 시트의 활성 장소를 읽어 선택지 메뉴 반환.

    accts는 발신자와 함께 멘션된 참여자 전원이다. 활성 의뢰가 하나도 없어도
    [자율 탐사]는 남는다. special_for가 채워진 의뢰는 참여자 중 한 명이라도
    그 목록에 있을 때만 "[장소]※"로 나오고, 그 의뢰의 special_description이
    장소 소개 뒤에 공백 하나로 붙는다."""
    command_text = "[상시조사]"

    try:
        location, quests = load_general_quest_sheet(
            state.spreadsheet, cache=state.sheet_cache
        )
    except Exception as e:
        msg = f"◊ 조사 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    if location is None:
        msg = "◊ 현재 상시조사를 진행할 수 없는 구간입니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    # 특수 선택지는 일반 선택지와 [자율 탐사] 사이에 둔다.
    normal = [q for q in quests if not q.is_special]
    special = [q for q in quests if q.is_special and q.is_visible_to(accts)]
    # 보이는 특수 선택지의 고유 문장은 줄을 나누지 않고 소개 뒤에 잇는다.
    intro = " ".join(
        [location.description_quest]
        + [
            q.special_description.strip()
            for q in special
            if q.special_description.strip()
        ]
    )
    lines = [intro, ""]
    for quest in normal:
        lines.append(f"▸ [{quest.location}]")
    for quest in special:
        lines.append(f"▸ [{quest.location}]{SPECIAL_VENUE_MARK}")
    lines.append(f"▸ [{FREE_EXPLORE_LABEL}]")
    reply = "\n".join(lines)
    venues = (
        [q.location for q in normal]
        + [f"{q.location}{SPECIAL_VENUE_MARK}" for q in special]
        + [FREE_EXPLORE_LABEL]
    )
    return reply, NoncombatLogInfo(
        command_text=command_text,
        result=f"메뉴 제공: {', '.join(venues)}",
    )


def finalize_investigation_menu_post(
    accts: list[str], post_id: int, state: "BotState"
) -> InvestigationSession:
    """새 상시조사 메뉴 게시물로 accts 전원이 참여하는 세션을 시작한다."""
    session = InvestigationSession(
        field_id=str(post_id), accts=list(accts), menu_post_id=post_id
    )
    state.noncombat.investigations[session.field_id] = session
    upsert_investigation_session(state.spreadsheet, session, cache=state.sheet_cache)
    return session


def handle_investigation_venue_choice(
    session: InvestigationSession, venue_name: str, state: "BotState"
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """장소 선택 → '일반 의뢰' 시트를 읽어 개요 반환."""
    command_text = f"[상시조사/{venue_name}]"

    try:
        location, quests = load_general_quest_sheet(
            state.spreadsheet, cache=state.sheet_cache
        )
    except Exception as e:
        msg = f"◊ 의뢰 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    if location is None:
        msg = "◊ 등록되지 않은 장소입니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    if resolve_matching_key(venue_name, [FREE_EXPLORE_LABEL]) == FREE_EXPLORE_LABEL:
        session.ended = True
        upsert_investigation_session(
            state.spreadsheet, session, cache=state.sheet_cache
        )
        msg = (
            "다른 곳에 가보기로 했다. 자유롭게 일대를 돌아다니며 "
            f"정보를 수집할 수 있다. @{WORLD_MASTODON_ID}"
        )
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    # 메뉴에 보인 선택지만 고를 수 있다 — 특수 선택지는 세션 참여자 기준으로
    # 보였으므로 같은 기준으로 거른다. 표식을 장소 이름 안에 넣어
    # "[장소※]"로 답해도 받아 준다.
    venue_lookup = {q.location: q for q in quests if q.is_visible_to(session.accts)}
    matched_venue = resolve_matching_key(
        venue_name.removesuffix(SPECIAL_VENUE_MARK).strip(), venue_lookup.keys()
    )
    quest = venue_lookup.get(matched_venue)
    if quest is None:
        # 남아 있는 quest_id를 지우지 않으면, 이 답글이 옛 의뢰의 개요로
        # 등록되어 [수락] 시 엉뚱한 의뢰가 수주된다.
        session.quest_id = None
        msg = "◊ 등록되지 않은 장소입니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    if quest.is_explore_only:
        # 수락할 의뢰가 없으므로 [자율 탐사]처럼 바로 world에 넘기고 끝낸다.
        session.quest_id = None
        session.ended = True
        upsert_investigation_session(
            state.spreadsheet, session, cache=state.sheet_cache
        )
        msg = (
            f"[{quest.location}](으)로 이동했다.\n\n"
            f"{quest.description_normal.strip()} @{WORLD_MASTODON_ID}"
        )
        return msg, NoncombatLogInfo(
            command_text=command_text, result=f"자율 탐사 전용 장소: {quest.location}"
        )

    session.quest_id = quest.id
    upsert_investigation_session(state.spreadsheet, session, cache=state.sheet_cache)

    if quest.taken_by_list():
        lines = [
            f"[{quest.location}](으)로 이동했다.",
            "",
            quest.current_description(),
            "",
            "◊ 이 장소의 의뢰는 이미 누군가에 의해 수주되었습니다. 커맨드가 없는 "
            "답글을 보내 자율 탐사를 시작하거나, 커맨드를 입력해 다른 장소로 "
            "이동할 수 있습니다.",
        ]
        reply = "\n".join(lines)
        return reply, NoncombatLogInfo(
            command_text=command_text, result=f"이미 수주된 의뢰 안내: {quest.name}"
        )

    reward_desc = quest.reward if quest.reward else "미정"
    lines = [
        f"[{quest.location}](으)로 이동했다.",
        "",
        quest.current_description(),
        "",
        f"**[일반 의뢰] {quest.name}**",
        f"▸ 계열: {quest.type}",
        f"▸ 클리어 가능 기간: {quest.available_until}",
        f"▸ 보상: {reward_desc}",
        "",
        "이 의뢰를 수락할까?",
        "",
        "◊ 의뢰를 받으려면 답글로 [수락]을 입력해 주세요. 그 시점까지 이 "
        "스레드에 참여한 인원 전원이 함께 의뢰를 받습니다. 의뢰를 받는 대신 이 "
        "장소에서 자율 탐사를 진행하려면 키워드가 없는 답글을 보내 주세요.",
    ]
    reply = "\n".join(lines)
    return reply, NoncombatLogInfo(
        command_text=command_text, result=f"의뢰 개요 제공: {quest.name}"
    )


def finalize_investigation_overview_post(
    session: InvestigationSession, post_id: int, state: "BotState"
) -> None:
    """의뢰 개요 답글이 실제로 게시된 뒤, 그 게시물 id를 세션에 기록한다.

    handle_investigation_venue_choice가 유효한 의뢰를 찾지 못했거나(장소
    오류) 자율 탐사로 세션을 이미 종료한 경우엔 session.quest_id가 비어
    있으므로 아무 것도 하지 않는다."""
    if session.quest_id is None:
        return
    session.overview_post_id = post_id
    upsert_investigation_session(state.spreadsheet, session, cache=state.sheet_cache)


def handle_investigation_accept(
    session: InvestigationSession,
    participants: list[str],
    state: "BotState",
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """[수락] → participants 전원을 참여자로 등록하고 '일반 의뢰' 시트의
    taken_by에 기록한다. participants는 [수락] 시점에 그 스레드에 참여한
    캐릭터 전원이다(main.py의 _quest_accept_participants, 발신자가 맨 앞).

    같은 장소의 의뢰 3개(운반/탐사/전투)는 서로 다른 인원이 각각 독립적으로
    수주할 수 있다 — 다만 한 캐릭터가 그중 이미 하나를 수주한 채 다른 의뢰를
    또 수주할 수는 없다(taken_by 기준으로 확인).
    """
    command_text = "[수락]"
    quest_id = session.quest_id
    if quest_id is None:
        msg = "◊ 수락할 의뢰가 없습니다. 먼저 [상시조사]로 의뢰를 확인해 주세요."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    try:
        _, quests = load_general_quest_sheet(state.spreadsheet, cache=state.sheet_cache)
    except Exception as e:
        msg = f"◊ 의뢰 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    quest = next((q for q in quests if q.id == quest_id), None)
    if quest is None:
        msg = "◊ 의뢰 정보를 찾을 수 없습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    if quest.taken_by_list():
        msg = "◊ 이미 다른 인원이 수주한 의뢰입니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    if not participants:
        msg = "◊ 의뢰에 참여할 캐릭터를 찾을 수 없습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)
    if len(participants) > MAX_QUEST_PARTICIPANTS:
        msg = (
            f"◊ 의뢰 하나에는 최대 {MAX_QUEST_PARTICIPANTS}명까지 참여할 수"
            f" 있습니다. (현재 {len(participants)}명: "
            + ", ".join(f"@{p}" for p in participants)
            + ")"
        )
        return msg, NoncombatLogInfo(
            command_text=command_text, result=f"인원 초과: {len(participants)}명"
        )

    already_busy = {a for q in quests for a in q.taken_by_list()}
    conflicts = [p for p in participants if p in already_busy]
    if conflicts:
        msg = (
            "◊ 이미 다른 의뢰를 수주한 캐릭터가 있어 수락할 수 없습니다: "
            + ", ".join(f"@{c}" for c in conflicts)
        )
        return msg, NoncombatLogInfo(
            command_text=command_text, result=f"수주 중복: {', '.join(conflicts)}"
        )

    try:
        update_quest_taken_by(
            state.spreadsheet,
            quest_id,
            # 다중 선택 드롭다운(칩)도 공백 없이 "a,b"로 읽히므로 그 형식에 맞춘다.
            ",".join(participants),
            cache=state.sheet_cache,
        )
    except Exception as e:
        msg = f"◊ 의뢰 수주 처리 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    session.ended = True
    upsert_investigation_session(state.spreadsheet, session, cache=state.sheet_cache)

    reply = (
        f"「{quest.name}」 의뢰를 받았다!\n\n"
        f"◊ 의뢰를 수락했습니다. 이후는 수동으로 진행됩니다. @{WORLD_MASTODON_ID}"
    )
    return reply, NoncombatLogInfo(
        command_text=command_text,
        result=f"의뢰 수주: {quest.name} ({', '.join(participants)})",
    )


def handle_investigation_decline(
    session: InvestigationSession,
    state: "BotState",
) -> tuple[str, Optional[NoncombatLogInfo]]:
    """의뢰 개요 게시물에 [수락]도 다른 인식 가능한 커맨드도 아닌 답글이
    달리면 → 의뢰를 받지 않고 자리를 떠난 것으로 안내하고, GM이 이어서
    서술할 수 있도록 world를 태그한다. world가 태그되는 순간이므로 세션은
    여기서 종료된다."""
    command_text = "(의뢰 개요 답글, 미수락)"
    quest_id = session.quest_id
    if quest_id is None:
        msg = "◊ 의뢰 정보를 찾을 수 없습니다."
        return msg, NoncombatLogInfo(command_text=command_text, result=msg)

    try:
        _, quests = load_general_quest_sheet(state.spreadsheet, cache=state.sheet_cache)
    except Exception as e:
        msg = f"◊ 의뢰 정보를 불러오는 중 오류가 발생했습니다: {e}"
        return msg, NoncombatLogInfo(
            command_text=command_text, result=msg, error_trace=traceback.format_exc()
        )

    quest = next((q for q in quests if q.id == quest_id), None)
    location = quest.location if quest else ""

    session.ended = True
    upsert_investigation_session(state.spreadsheet, session, cache=state.sheet_cache)

    msg = (
        f"의뢰는 수락하지 않고 {location} 일대를 둘러보기로 했다. @{WORLD_MASTODON_ID}"
    )
    return msg, NoncombatLogInfo(command_text=command_text, result="의뢰 미수락")
