import json
import logging
import os
from dataclasses import replace
from typing import TYPE_CHECKING, Optional

import gspread
from battle.objects.buff.models import BuffData, PassiveBuffData
from battle.objects.define import ActionType
from battle.objects.item.models import ItemData
from battle.objects.passive_skill.models import PassiveSkillData
from battle.objects.skill.models import SkillData
from gspread.utils import ValueRenderOption
from spreadsheets.inventory import Inventory
from spreadsheets.models.combat import CombatCharacterDataFromSpreadsheet
from spreadsheets.models.noncombat import NoncombatCharacterDataFromSpreadsheet
from spreadsheets.models.quest import (
    DailyQuestContentData,
    DailyQuestPools,
    DailyQuestResultMessageData,
    QuestData,
    QuestLocationData,
    parse_acct_list,
    parse_weight,
)
from utils.game_config import GameConfig, parse_config_rows
from utils.spreadsheet_bool import parse_spreadsheet_bool

from bot import bio_hp_sync
from bot.instance import is_test_instance
from bot.log_sheets import PendingCellWrite, write_cells
from bot.sheet_cache import SheetCache

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext
    from battle.core.commands.models import CharacterCommand

logger = logging.getLogger(__name__)

_UNFORMATTED = ValueRenderOption.unformatted
_CONFIG_SHEET = "config"
_DAILY_QUEST_SHEET = "일일 의뢰"
_DAILY_QUEST_RESULT_SHEET = "일일 의뢰 결과 메시지"


def _worksheet(
    spreadsheet: gspread.Spreadsheet, name: str, cache: Optional[SheetCache]
) -> gspread.Worksheet:
    """cache가 주어지면 그 인스턴스가 공유하는 시트 메타데이터를 재사용해
    spreadsheet.worksheet(name)의 매번 새로운 메타데이터 조회를 피한다."""
    return cache.worksheet(name) if cache is not None else spreadsheet.worksheet(name)


def load_battle_data(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> tuple[
    dict[str, BuffData],
    dict[str, SkillData],
    dict[str, PassiveSkillData],
    dict[str, ItemData],
    Inventory,
    dict[str, CombatCharacterDataFromSpreadsheet],
    dict[str, CombatCharacterDataFromSpreadsheet],
    dict[str, NoncombatCharacterDataFromSpreadsheet],
]:
    """
    스프레드시트에서 버프·스킬·패시브 스킬·아이템·인벤토리·캐릭터 데이터를 로드한다.
    전투 세션(본 전투/대련/상시전투)을 새로 시작할 때마다 호출해 최신 데이터를 반영한다.
    반환값: (buff_dict, skill_dict, passive_skill_dict, item_dict, inventory,
             char_dict, name_dict, noncombat_char_dict)
      - buff_dict:           버프 id → BuffData
      - skill_dict:          스킬 id → SkillData
      - passive_skill_dict:  패시브 스킬 id → PassiveSkillData
      - item_dict:           아이템 id → ItemData
      - inventory:           (캐릭터 이름, 아이템 이름) → 보유 개수 (시트 write-back 포함)
      - char_dict:           mastodon_id → CombatCharacterDataFromSpreadsheet (mastodon_id 있는 것만)
      - name_dict:           name → CombatCharacterDataFromSpreadsheet (전체)
      - noncombat_char_dict: mastodon_id → NoncombatCharacterDataFromSpreadsheet (mastodon_id 있는 것만)

    `cache`가 주어지면(멘션 하나 처리 범위의 SheetCache) "버프"/"스킬_캐릭터"/
    "스킬_에너미"/"스킬_패시브"/"버프_패시브"/"아이템"/"인벤토리"/"캐릭터"/"에너미"
    9개 시트 조회가 시트 메타데이터를 인스턴스당 1회만 공유해서 쓴다 — 캐시가
    없으면 gspread가 이름마다 매번 전체 메타데이터를 새로 읽어온다.
    """
    db = spreadsheet

    buff_raw = _worksheet(db, "버프", cache).get_all_records(
        value_render_option=_UNFORMATTED
    )
    buff_dict: dict[str, BuffData] = {
        str(r["id"]): BuffData.from_dict(r) for r in buff_raw if r.get("id")
    }

    char_skill_raw = _worksheet(db, "스킬_캐릭터", cache).get_all_records(
        value_render_option=_UNFORMATTED
    )
    skill_dict: dict[str, SkillData] = {
        str(r["id"]): SkillData.from_dict(r) for r in char_skill_raw if r.get("id")
    }
    skill_dict.update(load_enemy_skill_dict(db, cache=cache))

    passive_buff_dict = load_passive_buff_data(db, cache=cache)

    passive_skill_dict: dict[str, PassiveSkillData] = {}
    try:
        passive_skill_raw = _worksheet(db, "스킬_패시브", cache).get_all_records(
            value_render_option=_UNFORMATTED
        )
        passive_skill_dict = {
            str(r["id"]): PassiveSkillData.from_dict(r, passive_buff_dict)
            for r in passive_skill_raw
            if r.get("id")
        }
    except gspread.exceptions.WorksheetNotFound:
        logger.warning(
            "'스킬_패시브' 시트를 찾을 수 없습니다. 패시브 스킬 없이 로드합니다."
        )

    item_dict = load_item_data(db, cache=cache)
    inventory = load_inventory(db, cache=cache)

    char_dict, name_dict, noncombat_char_dict = load_char_data(db, cache=cache)

    return (
        buff_dict,
        skill_dict,
        passive_skill_dict,
        item_dict,
        inventory,
        char_dict,
        name_dict,
        noncombat_char_dict,
    )


def load_enemy_skill_dict(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> dict[str, SkillData]:
    """'스킬_에너미' 시트만 읽어 스킬 id → SkillData dict를 반환한다.

    load_battle_data()의 skill_dict는 '스킬_캐릭터'와 병합되어 어느 스킬이
    '스킬_에너미' 출신인지 구분할 수 없다. 에너미 스킬만 따로 검사해야 하는
    곳(예: find_unreachable_enemy_buffs())에서 이 함수를 쓴다.
    """
    try:
        enemy_skill_raw = _worksheet(spreadsheet, "스킬_에너미", cache).get_all_records(
            value_render_option=_UNFORMATTED
        )
    except gspread.exceptions.WorksheetNotFound:
        logger.warning(
            "'스킬_에너미' 시트를 찾을 수 없습니다. 에너미 스킬 없이 로드합니다."
        )
        return {}
    return {
        str(r["id"]): SkillData.from_dict(r) for r in enemy_skill_raw if r.get("id")
    }


def load_character_skill_dict(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> dict[str, SkillData]:
    """'스킬_캐릭터' 시트만 읽어 스킬 id → SkillData dict를 반환한다.

    load_enemy_skill_dict()와 같은 이유로 존재한다 — 캐릭터 스킬에만 있는
    설정(키워드 보정 keyword_mode 등)을 따로 검사해야 하는 곳에서 쓴다.
    """
    char_skill_raw = _worksheet(spreadsheet, "스킬_캐릭터", cache).get_all_records(
        value_render_option=_UNFORMATTED
    )
    return {str(r["id"]): SkillData.from_dict(r) for r in char_skill_raw if r.get("id")}


def find_unreachable_enemy_buffs(
    enemy_skill_dict: dict[str, SkillData],
) -> list[tuple[str, str]]:
    """어느 페이즈에서도 절대 부여되지 못하는 버프 부여 효과를 가진 에너미
    스킬을 찾는다. (스킬 id, 버프 id) 쌍의 리스트를 반환한다.

    에너미가 선언한 커맨드의 effect는 apply_timing이 None이면
    CommandPartCalculator._process_buff_add()가 PRE/POST 페이즈 각각에서
    BuffAddData.add_timing이 정확히 그 페이즈와 같을 때만 버프를 추가한다
    (command_calculator.py 참고). 그래서 apply_timing도 buff_add_timing도
    모두 비어 있는 효과는 PRE에서도 POST에서도 조건을 만족하지 못해 버프가
    조용히 드롭된다 — 아군 스킬(ALLY_ACTION)은 add_timing을 검사하지 않아
    이 문제가 없으므로, 반드시 '스킬_에너미' 출신 스킬만 검사해야 한다.
    """
    broken: list[tuple[str, str]] = []
    for skill in enemy_skill_dict.values():
        for effect in skill.effects:
            if (
                effect.buff_id is not None
                and effect.apply_timing is None
                and effect.buff_add_timing is None
            ):
                broken.append((skill.id, effect.buff_id))
    return broken


def load_all_data() -> tuple[
    dict[str, BuffData],
    dict[str, SkillData],
    dict[str, PassiveSkillData],
    dict[str, ItemData],
    Inventory,
    dict[str, CombatCharacterDataFromSpreadsheet],
    dict[str, CombatCharacterDataFromSpreadsheet],
    dict[str, NoncombatCharacterDataFromSpreadsheet],
    gspread.Spreadsheet,
    gspread.Spreadsheet,
    gspread.Spreadsheet,
]:
    """
    봇 시작 시 1회 호출한다. gspread 연결을 새로 맺고 `load_battle_data()`로 위임한 뒤
    spreadsheet 핸들을 덧붙여 반환한다. 전투 세션 시작 시점의 재로드는
    `load_battle_data(state.spreadsheet)`를 직접 사용한다 (연결 재인증 불필요).

    `field_spreadsheet`는 관중에게 공개하는 실시간 전투 UI 전용 스프레드시트로,
    `log_spreadsheet`는 "로그_전투"/"로그_비전투" 기록 전용 스프레드시트로,
    둘 다 `db`(내부용 자동화 DB)와는 별도다.
    """
    gc = gspread.service_account_from_dict(
        json.loads(os.environ["GOOGLE_SPREADSHEET_CREDENTIALS"])
    )
    db = gc.open_by_key(os.environ["DB_SPREADSHEET_KEY"])
    field_spreadsheet = gc.open_by_key(os.environ["FIELD_SPREADSHEET_KEY"])
    log_spreadsheet = gc.open_by_key(os.environ["LOG_SPREADSHEET_KEY"])

    return (*load_battle_data(db), db, field_spreadsheet, log_spreadsheet)


def load_passive_buff_data(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> dict[str, PassiveBuffData]:
    """'버프_패시브' 시트를 읽어 id → PassiveBuffData dict를 반환한다.

    패시브 스킬이 기존 버프 이벤트를 그대로 재사용하는 "버프 모디파이어 경로"
    전용 데이터로, 지속시간/적층 등이 없는 '버프' 시트의 축소판이다.
    """
    try:
        passive_buff_raw = _worksheet(
            spreadsheet, "버프_패시브", cache
        ).get_all_records(value_render_option=_UNFORMATTED)
    except gspread.exceptions.WorksheetNotFound:
        logger.warning(
            "'버프_패시브' 시트를 찾을 수 없습니다. 버프 모디파이어 없이 로드합니다."
        )
        return {}

    return {
        str(r["id"]): PassiveBuffData.from_dict(r)
        for r in passive_buff_raw
        if r.get("id")
    }


def load_item_data(
    spreadsheet: gspread.Spreadsheet, cache: Optional[SheetCache] = None
) -> dict[str, ItemData]:
    """'아이템' 시트를 읽어 아이템 id → ItemData dict를 반환한다."""
    try:
        item_raw = _worksheet(spreadsheet, "아이템", cache).get_all_records(
            value_render_option=_UNFORMATTED
        )
    except gspread.exceptions.WorksheetNotFound:
        logger.warning("'아이템' 시트를 찾을 수 없습니다. 아이템 없이 로드합니다.")
        return {}

    return {str(r["id"]): ItemData.from_dict(r) for r in item_raw if r.get("id")}


def load_inventory(
    spreadsheet: gspread.Spreadsheet, cache: Optional[SheetCache] = None
) -> Inventory:
    """'인벤토리' 시트를 읽어 (캐릭터 이름, 아이템 이름) → 개수 Inventory를 반환한다.

    반환하는 Inventory는 이후 소비/지급 시 write-back을 위해 spreadsheet를 직접
    들고 있다. 이 함수가 받은 `cache`는 여기서 딱 한 번의 초기 로드에만
    쓰인다 — Inventory는 전투 세션 내내 유지되는 객체라 멘션 하나 범위의
    SheetCache를 생성자에서 붙박이로 들고 있으면 다음 멘션부터 낡은
    캐시(과거 스냅샷)를 계속 재사용하는 문제가 생긴다. 그래서 Inventory는
    별도의 `cache` 속성을 두고, 실제로 그 인벤토리를 다루는 호출측이 매
    멘션마다 최신 SheetCache로 갱신한다(handle_character_command,
    handle_use_item 등 — `inventory.cache = state.sheet_cache`).
    """
    try:
        inventory_raw = _worksheet(spreadsheet, "인벤토리", cache).get_all_records(
            value_render_option=_UNFORMATTED
        )
    except gspread.exceptions.WorksheetNotFound:
        logger.warning("'인벤토리' 시트를 찾을 수 없습니다. 인벤토리 없이 로드합니다.")
        return Inventory({}, spreadsheet)

    counts: dict[tuple[str, str], int] = {
        (str(r["character_name"]), str(r["item_id"])): int(r["count"] or 0)
        for r in inventory_raw
        if r.get("character_name") and r.get("item_id")
    }
    return Inventory(counts, spreadsheet)


def load_char_data(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> tuple[
    dict[str, CombatCharacterDataFromSpreadsheet],
    dict[str, CombatCharacterDataFromSpreadsheet],
    dict[str, NoncombatCharacterDataFromSpreadsheet],
]:
    """
    스프레드시트에서 캐릭터·에너미 데이터를 로드한다. 캐릭터 관련 커맨드가 들어올 때마다
    호출해 최신 데이터를 반영한다. 파싱에 실패하는 행(수정 중이라 일시적으로
    형식이 깨진 행 등)은 조용히 건너뛴다.

    "에너미" 시트는 "캐릭터" 시트와 달리 비전투 스테이터스·골드·일일 의뢰 컬럼이 없으므로
    NoncombatCharacterDataFromSpreadsheet/noncombat_char_dict의 대상이 되지 않는다.
    mastodon_id가 있는 에너미(계정을 가진 에너미)는 char_dict에도 등록되어 본인 계정으로
    전투 커맨드를 입력할 수 있다.

    `cache`가 주어지면(멘션 하나 처리 범위의 SheetCache) 실제 네트워크 읽기 대신
    캐시된 값을 우선 사용한다 — 같은 멘션 처리 중 write_back_changed_hp() 등이
    같은 시트를 또 읽어도 재사용된다.

    반환값: (char_dict, name_dict, noncombat_char_dict)
      - char_dict:           mastodon_id → CombatCharacterDataFromSpreadsheet (mastodon_id 있는 것만, 캐릭터+에너미)
      - name_dict:           name → CombatCharacterDataFromSpreadsheet (전체, 캐릭터+에너미)
      - noncombat_char_dict: mastodon_id → NoncombatCharacterDataFromSpreadsheet (mastodon_id 있는 것만, 캐릭터만)
    """
    if cache is not None:
        # config까지 한 요청에 묶는다 — load_game_config()가 이 값을 쓴다.
        cache.prefetch_values(
            ("캐릭터", "에너미", _CONFIG_SHEET), value_render_option=_UNFORMATTED
        )
        char_raw = cache.get_all_records("캐릭터", value_render_option=_UNFORMATTED)
    else:
        char_raw = spreadsheet.worksheet("캐릭터").get_all_records(
            value_render_option=_UNFORMATTED
        )
    char_dict: dict[str, CombatCharacterDataFromSpreadsheet] = {}
    name_dict: dict[str, CombatCharacterDataFromSpreadsheet] = {}
    noncombat_char_dict: dict[str, NoncombatCharacterDataFromSpreadsheet] = {}

    for r in char_raw:
        name = r.get("name")
        mastodon_id = r.get("mastodon_id")
        if not name and not mastodon_id:
            continue
        try:
            combat_data = CombatCharacterDataFromSpreadsheet.from_dict(r)
            noncombat_data = NoncombatCharacterDataFromSpreadsheet.from_dict(r)
        except Exception:
            logger.warning(
                "'캐릭터' 시트 행을 읽는 중 오류가 발생해 건너뜁니다: name=%s, mastodon_id=%s",
                name,
                mastodon_id,
                exc_info=True,
            )
            continue
        if mastodon_id:
            char_dict[mastodon_id] = combat_data
            noncombat_char_dict[mastodon_id] = noncombat_data
        if name:
            name_dict[name] = combat_data

    try:
        if cache is not None:
            enemy_raw = cache.get_all_records(
                "에너미", value_render_option=_UNFORMATTED
            )
        else:
            enemy_raw = spreadsheet.worksheet("에너미").get_all_records(
                value_render_option=_UNFORMATTED
            )
    except gspread.exceptions.WorksheetNotFound:
        logger.warning("'에너미' 시트를 찾을 수 없습니다. 에너미 없이 로드합니다.")
        enemy_raw = []

    for r in enemy_raw:
        name = r.get("name")
        mastodon_id = r.get("mastodon_id")
        if not name and not mastodon_id:
            continue
        try:
            combat_data = replace(
                CombatCharacterDataFromSpreadsheet.from_dict(r), is_enemy=True
            )
        except Exception:
            logger.warning(
                "'에너미' 시트 행을 읽는 중 오류가 발생해 건너뜁니다: name=%s, mastodon_id=%s",
                name,
                mastodon_id,
                exc_info=True,
            )
            continue
        if mastodon_id:
            char_dict[mastodon_id] = combat_data
        if name:
            name_dict[name] = combat_data

    return char_dict, name_dict, noncombat_char_dict


def load_game_config(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> tuple[GameConfig, list[str]]:
    """'config' 시트를 읽어 (GameConfig, admin에게 알릴 문제 목록)을 반환한다.

    테스트 배포는 `value_test`가 채워진 항목에 한해 그 값을 쓴다. 멘션 처리
    중에는 load_char_data()가 같은 요청으로 미리 읽어 둔 값을 쓰므로 추가
    호출이 없다."""
    try:
        if cache is not None:
            rows = cache.get_all_records(
                _CONFIG_SHEET, value_render_option=_UNFORMATTED
            )
        else:
            rows = spreadsheet.worksheet(_CONFIG_SHEET).get_all_records(
                value_render_option=_UNFORMATTED
            )
    except gspread.exceptions.WorksheetNotFound:
        return GameConfig(), [
            f"'{_CONFIG_SHEET}' 시트를 찾을 수 없어 모든 값이 기본값입니다."
        ]
    return parse_config_rows(rows, use_test_values=is_test_instance())


# ---------------------------------------------------------------------------
# 비전투 시스템 동적 로드 함수 (요청마다 호출)
# ---------------------------------------------------------------------------


def load_daily_quest_pools(
    spreadsheet: gspread.Spreadsheet, cache: Optional[SheetCache] = None
) -> DailyQuestPools:
    """'일일 의뢰' 시트를 읽어 DailyQuestPools를 반환한다.

    `client_category`/`client_name`/`quest_content` 세 컬럼 쌍은 각각
    `xxx`(값), `xxx_active`(TRUE/FALSE) 쌍으로만 유효하며, 서로 다른
    컬럼 쌍끼리는 같은 행에 있어도 대응 관계가 없다 — 값이 있고
    `xxx_active`가 TRUE인 행만 각자의 풀에 담는다.
    `quest_content_special_for`/`quest_content_weight`(선택 컬럼)는 같은 행의
    quest_content에만 걸리고, 비중이 0인 의뢰는 담지 않는다.
    """
    ws = _worksheet(spreadsheet, _DAILY_QUEST_SHEET, cache)
    records = ws.get_all_records(value_render_option=_UNFORMATTED)

    def _active_rows(value_col: str) -> list[tuple[int, dict]]:
        return [
            (row, r)
            for row, r in enumerate(records, start=2)
            if str(r.get(value_col, "") or "")
            and parse_spreadsheet_bool(r.get(f"{value_col}_active", False))
        ]

    return DailyQuestPools(
        client_categories=[
            str(r["client_category"]) for _, r in _active_rows("client_category")
        ],
        client_names=[str(r["client_name"]) for _, r in _active_rows("client_name")],
        quest_contents=[
            DailyQuestContentData(
                text=str(r["quest_content"]),
                special_for=parse_acct_list(r.get("quest_content_special_for")),
                weight=weight,
                row=row,
            )
            for row, r in _active_rows("quest_content")
            if (weight := parse_weight(r.get("quest_content_weight"))) > 0
        ],
    )


def load_daily_quest_result_messages(
    spreadsheet: gspread.Spreadsheet, cache: Optional[SheetCache] = None
) -> list[DailyQuestResultMessageData]:
    """'일일 의뢰 결과 메시지' 시트를 읽어 `active`가 체크된 행만
    DailyQuestResultMessageData 리스트로 반환한다."""
    ws = _worksheet(spreadsheet, _DAILY_QUEST_RESULT_SHEET, cache)
    records = ws.get_all_records(value_render_option=_UNFORMATTED)
    return [
        DailyQuestResultMessageData.from_dict(r, row)
        for row, r in enumerate(records, start=2)
        if r.get("message") and parse_spreadsheet_bool(r.get("active", False))
    ]


def deactivate_special_daily_quest_text(
    spreadsheet: gspread.Spreadsheet,
    entry: DailyQuestContentData | DailyQuestResultMessageData,
    cache: Optional[SheetCache] = None,
) -> None:
    """방금 출력한 문구가 한 캐릭터만의 전용이면 active를 꺼서 다시 나오지 않게
    한다. 여러 캐릭터가 적힌 전용은 그대로 둔다 — 끄면 아직 못 본 캐릭터에게도
    나오지 않는다. 실패해도 예외를 내지 않는다 — 답글은 그대로 나가야 한다.

    테스트 배포에서는 끄지 않는다. 시트를 운영과 공유하므로 테스트에서 끄면
    운영에서는 한 번도 나오지 못한다.
    """
    if len(entry.special_for) != 1 or entry.row is None or is_test_instance():
        return
    if isinstance(entry, DailyQuestContentData):
        sheet, column = _DAILY_QUEST_SHEET, "quest_content_active"
    else:
        sheet, column = _DAILY_QUEST_RESULT_SHEET, "active"

    try:
        header = (
            cache.get_all_values(sheet, value_render_option=_UNFORMATTED)[0]
            if cache is not None
            else spreadsheet.worksheet(sheet).row_values(1)
        )
        col = header.index(column) + 1
    except Exception:
        logger.exception("전용 문구의 active 컬럼을 찾지 못했습니다: %s", sheet)
        return
    write_cells(
        spreadsheet,
        [PendingCellWrite(worksheet_title=sheet, row=entry.row, col=col, value=False)],
        cache,
        "전용 문구 끄기",
    )


def load_general_quest_sheet(
    spreadsheet: gspread.Spreadsheet, cache: Optional[SheetCache] = None
) -> tuple[Optional[QuestLocationData], list[QuestData]]:
    """'일반 의뢰' 시트를 읽어 (활성 장소, 활성 의뢰 목록)을 반환한다.

    시트의 각 행은 `name`과 `location`이 모두 비어 있으면 장소 행, 둘 중
    하나라도 채워져 있으면 의뢰 행이다 — 자율 탐사 전용 선택지
    (QuestData.is_explore_only)는 `name` 없이 `location`만 채운다.
    `active=TRUE`인 장소 행이 현재 위치이고, 의뢰 행도 `active=TRUE`인 것만
    반환한다. 활성 장소가 없으면 (None, [])을 반환한다.
    """
    ws = _worksheet(spreadsheet, "일반 의뢰", cache)
    records = ws.get_all_records(value_render_option=_UNFORMATTED)

    def is_quest_row(r: dict) -> bool:
        return bool(r.get("name") or r.get("location"))

    active_location: Optional[QuestLocationData] = None
    for r in records:
        if not r.get("id") or is_quest_row(r):
            continue
        if parse_spreadsheet_bool(r.get("active", False)):
            active_location = QuestLocationData.from_dict(r)
            break

    if active_location is None:
        return None, []

    quests = [
        QuestData.from_dict(r)
        for r in records
        if r.get("id")
        and is_quest_row(r)
        and parse_spreadsheet_bool(r.get("active", False))
    ]
    return active_location, quests


def load_mysterious_potion_effects(
    spreadsheet: gspread.Spreadsheet, cache: Optional[SheetCache] = None
) -> list[str]:
    """'수상한 효과' 시트를 읽어 "수상한 물약"이 뽑을 수 있는 효과 텍스트
    목록을 반환한다."""
    try:
        records = _worksheet(spreadsheet, "수상한 효과", cache).get_all_records(
            value_render_option=_UNFORMATTED
        )
    except gspread.exceptions.WorksheetNotFound:
        logger.warning("'수상한 효과' 시트를 찾을 수 없습니다.")
        return []

    return [str(r["effect"]) for r in records if r.get("effect")]


def update_character_quest_date(
    spreadsheet: gspread.Spreadsheet,
    char_name: str,
    today: str,
    cache: Optional[SheetCache] = None,
) -> None:
    """캐릭터 시트에서 해당 캐릭터 행을 찾아 daily_quest_date를 갱신한다.

    gold는 여기서 갱신하지 않는다 — 소지금 변동은 "가계부" 시트 기록만으로
    관리하고, "캐릭터" 시트의 gold를 봇이 직접 덮어쓰지 않는다.

    "daily_quest_status_id" 컬럼이 있으면 함께 비운다 — 의뢰가 완료돼
    더 이상 판정 답글을 기다리지 않는다는 뜻이라, 봇 재기동 복원 대상에서
    빠져야 한다(update_character_daily_quest_status_id 참고).
    """
    ws = _worksheet(spreadsheet, "캐릭터", cache)
    values = (
        cache.get_all_values("캐릭터")
        if cache is not None
        else ws.get_values(pad_values=True)
    )
    if not values:
        raise RuntimeError("캐릭터 시트에 필수 컬럼이 없습니다: 헤더가 비어 있습니다")
    header, rows = values[0], values[1:]

    try:
        date_col = header.index("daily_quest_date") + 1
    except ValueError as e:
        raise RuntimeError(f"캐릭터 시트에 필수 컬럼이 없습니다: {e}") from e
    status_col = (
        header.index("daily_quest_status_id") + 1
        if "daily_quest_status_id" in header
        else None
    )
    name_col = header.index("name") if "name" in header else None

    for idx, row in enumerate(rows, start=2):
        name = row[name_col] if name_col is not None and name_col < len(row) else None
        if name == char_name:
            # "YYYY-MM-DD"가 날짜 시리얼로 바뀌면 문자열 재비교가 영원히
            # 거짓이 되어 1일 1회 제한이 무력화된다. raw로 기록하지만, 테이블
            # 컬럼 타입이 DATE면 raw여도 변환되므로 컬럼 타입이 TEXT여야 한다.
            ws.update([[today]], gspread.utils.rowcol_to_a1(idx, date_col))
            if status_col is not None:
                ws.update([[""]], gspread.utils.rowcol_to_a1(idx, status_col))
            if cache is not None:
                cache.invalidate("캐릭터")
            return

    raise RuntimeError(f"캐릭터 '{char_name}'을 캐릭터 시트에서 찾을 수 없습니다.")


def get_character_gold(
    spreadsheet: gspread.Spreadsheet,
    char_name: str,
    cache: Optional[SheetCache] = None,
) -> int:
    """캐릭터 시트에서 해당 캐릭터의 gold를 읽어 반환한다.

    gold는 "가계부" 시트 내역을 근거로 하는 스프레드시트 수식이므로, 가계부에
    새 행을 추가한 직후의 최신 값을 얻으려면 호출측이 먼저 캐시를
    무효화해야 한다(캐시를 넘겨도 이 함수 자체는 무효화하지 않는다 — 무효화
    시점은 "가계부에 쓴 직후"로 호출측이 결정한다).
    """
    ws = _worksheet(spreadsheet, "캐릭터", cache)
    values = (
        cache.get_all_values("캐릭터", value_render_option=_UNFORMATTED)
        if cache is not None
        else ws.get_values(value_render_option=_UNFORMATTED, pad_values=True)
    )
    if not values:
        raise RuntimeError("캐릭터 시트에 필수 컬럼이 없습니다: 헤더가 비어 있습니다")
    header, rows = values[0], values[1:]

    try:
        gold_col = header.index("gold")
    except ValueError as e:
        raise RuntimeError(f"캐릭터 시트에 필수 컬럼이 없습니다: {e}") from e
    name_col = header.index("name") if "name" in header else None

    for row in rows:
        name = row[name_col] if name_col is not None and name_col < len(row) else None
        if name == char_name:
            return int(row[gold_col] or 0) if gold_col < len(row) else 0

    raise RuntimeError(f"캐릭터 '{char_name}'을 캐릭터 시트에서 찾을 수 없습니다.")


def update_character_daily_quest_status_id(
    spreadsheet: gspread.Spreadsheet,
    char_name: str,
    status_id: str,
    cache: Optional[SheetCache] = None,
) -> None:
    """캐릭터 시트에서 해당 캐릭터 행을 찾아 daily_quest_status_id를 갱신한다.

    [의뢰] 진행 중 봇이 판정 답글을 기다리는 게시물 ID를 저장해 두면, 봇
    재기동으로 인메모리 상태(NonCombatState.daily_quest_mid)가 사라져도
    이어서 진행할 수 있다(main()의 재기동 복원 참고). status_id=""로
    부르면 진행 중 표시를 지운다.

    "daily_quest_status_id" 컬럼이 없는 시트에서는 아무 것도 하지 않는다 —
    그 경우에도 [의뢰] 흐름 자체는(재기동 복원 없이) 동작한다.
    """
    ws = _worksheet(spreadsheet, "캐릭터", cache)
    values = (
        cache.get_all_values("캐릭터")
        if cache is not None
        else ws.get_values(pad_values=True)
    )
    if not values:
        return
    header, rows = values[0], values[1:]
    if "daily_quest_status_id" not in header:
        return
    status_col = header.index("daily_quest_status_id") + 1
    name_col = header.index("name") if "name" in header else None

    for idx, row in enumerate(rows, start=2):
        name = row[name_col] if name_col is not None and name_col < len(row) else None
        if name == char_name:
            ws.update([[status_id]], gspread.utils.rowcol_to_a1(idx, status_col))
            if cache is not None:
                cache.invalidate("캐릭터")
            return


def _load_character_sheet(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> tuple[gspread.Worksheet, list[str], list[list]]:
    """'캐릭터' 시트의 (worksheet, header, rows)를 반환한다."""
    ws = _worksheet(spreadsheet, "캐릭터", cache)
    values = (
        cache.get_all_values("캐릭터")
        if cache is not None
        else ws.get_values(pad_values=True)
    )
    if not values:
        raise RuntimeError("캐릭터 시트에 필수 컬럼이 없습니다: 헤더가 비어 있습니다")
    return ws, values[0], values[1:]


def _find_character_row_number(
    header: list[str], rows: list[list], char_name: str
) -> int:
    """캐릭터 이름으로 시트의 행 번호(헤더를 1행으로 세는 1-based)를 찾는다."""
    name_col = header.index("name") if "name" in header else None
    for idx, row in enumerate(rows, start=2):
        name = row[name_col] if name_col is not None and name_col < len(row) else None
        if name == char_name:
            return idx
    raise RuntimeError(f"캐릭터 '{char_name}'을 캐릭터 시트에서 찾을 수 없습니다.")


def update_character_keyword_date(
    spreadsheet: gspread.Spreadsheet,
    char_name: str,
    today: str,
    cache: Optional[SheetCache] = None,
) -> None:
    """캐릭터 시트에서 해당 캐릭터 행의 keyword_date를 오늘 날짜로 갱신한다.

    "keyword_date" 컬럼이 없는 시트에서는 경고만 남기고 넘어간다(그 경우
    키워드 보정은 항상 "미사용"으로 읽혀 제한이 걸리지 않는다).
    """
    write = build_keyword_date_write(spreadsheet, char_name, today, cache)
    if write is None:
        return
    write_cells(spreadsheet, [write], cache, "키워드 보정 사용 기록")


def build_keyword_date_write(
    spreadsheet: gspread.Spreadsheet,
    char_name: str,
    today: str,
    cache: Optional[SheetCache] = None,
) -> Optional[PendingCellWrite]:
    """update_character_keyword_date()가 쓸 셀을 쓰지 않고 돌려준다 — 호출측이
    다른 쓰기와 한 요청으로 묶을 수 있게. "keyword_date" 컬럼이 없으면 None.
    """
    _ws, header, rows = _load_character_sheet(spreadsheet, cache)
    if "keyword_date" not in header:
        logger.warning(
            "캐릭터 시트에 'keyword_date' 컬럼이 없어 키워드 보정 사용 기록을 건너뜁니다"
        )
        return None
    keyword_col = header.index("keyword_date") + 1
    row_number = _find_character_row_number(header, rows, char_name)
    # 컬럼 타입이 TEXT여야 날짜 시리얼로 바뀌지 않는다.
    return PendingCellWrite(
        worksheet_title="캐릭터", row=row_number, col=keyword_col, value=today
    )


def _row_value(header: list[str], row: list[str], column: str) -> str:
    if column not in header:
        return ""
    idx = header.index(column)
    return str(row[idx]).strip() if idx < len(row) else ""


def _row_int(header: list[str], row: list[str], column: str) -> Optional[int]:
    try:
        return int(_row_value(header, row, column))
    except ValueError:
        return None


def update_character_curr_hp(
    spreadsheet: gspread.Spreadsheet,
    char_name: str,
    new_curr_hp: int,
    cache: Optional[SheetCache] = None,
) -> None:
    """'캐릭터' 또는 '에너미' 시트에서 해당 이름의 행을 찾아 curr_hp를 갱신한다.

    전투 중 대미지/회복은 아군·에너미 구분 없이 발생하므로 두 시트를 순서대로 찾는다.
    """
    for sheet_name in ("캐릭터", "에너미"):
        try:
            ws = _worksheet(spreadsheet, sheet_name, cache)
        except gspread.exceptions.WorksheetNotFound:
            continue

        values = (
            cache.get_all_values(sheet_name)
            if cache is not None
            else ws.get_values(pad_values=True)
        )
        if not values:
            continue
        header, rows = values[0], values[1:]
        if "curr_hp" not in header or "name" not in header:
            continue
        hp_col = header.index("curr_hp") + 1
        name_col = header.index("name")

        for idx, row in enumerate(rows, start=2):
            name = row[name_col] if name_col < len(row) else None
            if name == char_name:
                ws.update_cell(idx, hp_col, new_curr_hp)
                if cache is not None:
                    cache.invalidate(sheet_name)
                bio_hp_sync.notify(
                    _row_value(header, row, "mastodon_id"),
                    new_curr_hp,
                    _row_int(header, row, "max_hp"),
                    hide_hp=parse_spreadsheet_bool(_row_value(header, row, "hide_hp")),
                )
                return

    raise RuntimeError(
        f"캐릭터 '{char_name}'을 캐릭터/에너미 시트에서 찾을 수 없습니다."
    )


def update_quest_taken_by(
    spreadsheet: gspread.Spreadsheet,
    quest_id: str,
    taken_by: str,
    cache: Optional[SheetCache] = None,
) -> None:
    """'일반 의뢰' 시트에서 해당 quest_id 행을 찾아 taken_by를 갱신한다."""
    ws = _worksheet(spreadsheet, "일반 의뢰", cache)
    values = (
        cache.get_all_values("일반 의뢰")
        if cache is not None
        else ws.get_values(pad_values=True)
    )
    if not values:
        raise RuntimeError(
            "일반 의뢰 시트에 필수 컬럼이 없습니다: 헤더가 비어 있습니다"
        )
    header, rows = values[0], values[1:]

    try:
        id_col = header.index("id")
        taken_by_col = header.index("taken_by") + 1
    except ValueError as e:
        raise RuntimeError(f"일반 의뢰 시트에 필수 컬럼이 없습니다: {e}") from e

    for idx, row in enumerate(rows, start=2):
        row_id = row[id_col] if id_col < len(row) else None
        if row_id == quest_id:
            ws.update_cell(idx, taken_by_col, taken_by)
            if cache is not None:
                cache.invalidate("일반 의뢰")
            return

    raise RuntimeError(f"의뢰 '{quest_id}'를 일반 의뢰 시트에서 찾을 수 없습니다.")


def _load_enemy_skill_sheet(
    spreadsheet: gspread.Spreadsheet,
    cache: Optional[SheetCache] = None,
) -> Optional[tuple[gspread.Worksheet, list[str], list[list]]]:
    """'스킬_에너미' 시트의 (worksheet, header, rows)를 반환한다. 시트나
    is_revealed 컬럼이 없으면 None을 반환한다."""
    try:
        ws = _worksheet(spreadsheet, "스킬_에너미", cache)
    except gspread.exceptions.WorksheetNotFound:
        return None

    values = (
        cache.get_all_values("스킬_에너미")
        if cache is not None
        else ws.get_values(pad_values=True)
    )
    if not values:
        return None
    header, rows = values[0], values[1:]
    if "id" not in header or "is_revealed" not in header:
        return None
    return ws, header, rows


def mark_enemy_skill_revealed(
    spreadsheet: gspread.Spreadsheet,
    skill_id: str,
    cache: Optional[SheetCache] = None,
) -> None:
    """'스킬_에너미' 시트에서 skill_id 행을 찾아 is_revealed를 TRUE로 갱신한다."""
    loaded = _load_enemy_skill_sheet(spreadsheet, cache)
    if loaded is None:
        return
    ws, header, rows = loaded
    id_col = header.index("id")
    revealed_col = header.index("is_revealed") + 1

    for idx, row in enumerate(rows, start=2):
        if id_col < len(row) and row[id_col] == skill_id:
            ws.update_cell(idx, revealed_col, True)
            if cache is not None:
                cache.invalidate("스킬_에너미")
            return


def reveal_declared_enemy_skills(
    spreadsheet: gspread.Spreadsheet,
    context: "BattlefieldContext",
    command: "CharacterCommand",
    cache: Optional[SheetCache] = None,
) -> None:
    """적이 PRE 페이즈에 선언한 커맨드에 포함된 스킬 중 아직 공개되지 않은
    것이 있으면 공개 상태로 전환한다. 같은 전투 세션 안에서 즉시 반영되도록
    `context.mark_skill_revealed()`로 skill_dict를 갱신하고, 다음 전투부터도
    공개 상태가 유지되도록 '스킬_에너미' 시트에도 write-back한다.

    호출측은 이 함수를 부르기 *전에* 이미 블라인드 상태 그대로 답글 텍스트를
    만들어 둬야 한다 — 이번 선언 자체는 블라인드로 예고되고, 다음 선언부터
    공개되는 것이 의도된 동작이다.

    한 커맨드 안에 아직 공개되지 않은 스킬이 여러 개(하이픈으로 이어붙인
    복수 스킬) 있어도 시트는 한 번만 읽는다 — 스킬마다 개별적으로 다시
    읽으면 먼저 처리한 스킬의 write-back이 캐시를 무효화해, 뒤이은 스킬마다
    캐시 미스로 시트를 통째로 재조회하는 불필요한 API 호출이 반복된다.
    """
    skill_ids_to_reveal: list[str] = []
    for part in command.parts:
        if part.type_ != ActionType.SKILL or part.skill_id is None:
            continue
        skill_data = context.get_skill_data_by_id(part.skill_id)
        if skill_data.revealed:
            continue
        context.mark_skill_revealed(part.skill_id)
        skill_ids_to_reveal.append(part.skill_id)

    if not skill_ids_to_reveal:
        return

    loaded = _load_enemy_skill_sheet(spreadsheet, cache)
    if loaded is None:
        return
    ws, header, rows = loaded
    id_col = header.index("id")
    revealed_col = header.index("is_revealed") + 1

    remaining = set(skill_ids_to_reveal)
    for idx, row in enumerate(rows, start=2):
        if not remaining:
            break
        if id_col < len(row) and row[id_col] in remaining:
            ws.update_cell(idx, revealed_col, True)
            remaining.discard(row[id_col])

    if cache is not None:
        cache.invalidate("스킬_에너미")
