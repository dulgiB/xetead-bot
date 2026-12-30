import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from utils.spreadsheet_bool import parse_spreadsheet_bool

logger = logging.getLogger(__name__)


def parse_acct_list(raw: object) -> tuple[str, ...]:
    """쉼표로 구분된 acct 셀(다중 선택 드롭다운 포함)을 목록으로 나눈다."""
    return tuple(a.strip() for a in str(raw or "").split(",") if a.strip())


def parse_weight(raw: object) -> int:
    """추첨 비중 셀을 0 이상의 정수로 읽는다. 비어 있으면 1이고, 읽을 수 없는
    값도 1로 본다 — 한 칸의 오타로 의뢰 전체가 막히면 안 된다."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        return 1
    try:
        weight = float(text)
    except ValueError:
        weight = -1
    if weight < 0 or not weight.is_integer():
        logger.warning("추첨 비중이 0 이상의 정수가 아니라 1로 봅니다: %r", raw)
        return 1
    return int(weight)


class DailyQuestSuccessType(str, Enum):
    GREAT_SUCCESS = "대성공"
    SUCCESS = "성공"
    CLOSE_SUCCESS = "아슬아슬한 성공"


@dataclass(frozen=True)
class DailyQuestResultMessageData:
    success_type: DailyQuestSuccessType
    message: str
    # 이 메시지를 볼 수 있는 캐릭터 acct들. 비어 있으면 누구에게나 나온다.
    special_for: tuple[str, ...] = ()
    # 시트에서의 행 번호(헤더가 1행).
    row: Optional[int] = field(default=None, compare=False)

    @classmethod
    def from_dict(
        cls, raw: dict, row: Optional[int] = None
    ) -> "DailyQuestResultMessageData":
        return cls(
            success_type=DailyQuestSuccessType(raw["success_type"]),
            message=str(raw["message"]),
            special_for=parse_acct_list(raw.get("special_for")),
            row=row,
        )


@dataclass(frozen=True)
class DailyQuestContentData:
    text: str
    # 이 의뢰를 받을 수 있는 캐릭터 acct들. 비어 있으면 누구에게나 나온다.
    special_for: tuple[str, ...] = ()
    # 전용은 전용끼리, 일반은 일반끼리 뽑을 때의 비중(1 이상).
    weight: int = 1
    # 시트에서의 행 번호(헤더가 1행).
    row: Optional[int] = field(default=None, compare=False)


@dataclass(frozen=True)
class DailyQuestPools:
    """'일일 의뢰' 시트에서 읽어온 세 값 풀.

    client_category/client_name/quest_content는 각 컬럼 쌍(`xxx`,
    `xxx_active`)이 사실상 독립된 테이블이라 행 단위로 서로 대응하지
    않는다 — 조립 시 각 풀에서 따로 하나씩 뽑는다. 캐릭터 조건
    (`quest_content_special_for`)은 quest_content에만 걸린다.
    """

    client_categories: list[str]
    client_names: list[
        str
    ]  # "로부터"/"으로부터" 조사까지 포함해서 입력 (예: "노인으로부터")
    quest_contents: list[DailyQuestContentData]


@dataclass(frozen=True)
class QuestLocationData:
    """'일반 의뢰' 시트에서 장소 자체를 나타내는 행.

    `name`이 비어 있는 행이 장소 행이다. 현재 장소와 그 장소의 의뢰는 둘 다
    `active`로 고른다(`load_general_quest_sheet` 참고). 장소 행에는 수주 상태
    개념이 없어 `description_normal`은 쓰지 않고 `description_quest`만 읽는다.
    """

    id: str
    active: bool
    description_quest: str

    @classmethod
    def from_dict(cls, raw: dict) -> "QuestLocationData":
        return cls(
            id=str(raw["id"]),
            active=parse_spreadsheet_bool(raw.get("active", False)),
            description_quest=str(raw.get("description_quest", "") or ""),
        )


@dataclass(frozen=True)
class QuestData:
    """'일반 의뢰' 시트에서 실제 의뢰를 나타내는 행."""

    id: str
    active: bool
    location: str  # 세부 장소 표시 이름 (예: 광장/상점가/항구)
    name: str
    description_quest: str  # 미수주 상태에서 노출할 설명
    description_normal: str  # 수주된 이후 노출할 설명
    type: str  # 운반 / 탐사 / 전투
    reward: str
    available_until: str
    taken_by: str  # 이 의뢰를 수주한 캐릭터 acct들을 쉼표로 이어붙인 문자열 (없으면 "")
    # 이 의뢰를 특수 선택지로 볼 수 있는 캐릭터 acct들(쉼표 구분). 비어 있으면
    # 누구에게나 보이는 일반 선택지다.
    special_for: str = ""
    # 특수 선택지가 메뉴에 보일 때 장소 소개 뒤에 공백 하나로 이어 붙일 문장.
    special_description: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "QuestData":
        return cls(
            id=str(raw["id"]),
            active=parse_spreadsheet_bool(raw.get("active", False)),
            location=str(raw.get("location", "") or ""),
            name=str(raw.get("name", "") or ""),
            description_quest=str(raw.get("description_quest", "") or ""),
            description_normal=str(raw.get("description_normal", "") or ""),
            type=str(raw.get("type", "") or ""),
            reward=str(raw.get("reward", "") or ""),
            available_until=str(raw.get("available_until", "") or ""),
            taken_by=str(raw.get("taken_by", "") or ""),
            special_for=str(raw.get("special_for", "") or ""),
            special_description=str(raw.get("special_description", "") or ""),
        )

    def taken_by_list(self) -> list[str]:
        return list(parse_acct_list(self.taken_by))

    def special_for_list(self) -> list[str]:
        return list(parse_acct_list(self.special_for))

    @property
    def is_special(self) -> bool:
        return bool(self.special_for_list())

    def is_visible_to(self, accts: list[str]) -> bool:
        """특수 선택지면 accts 중 한 명이라도 목록에 있을 때 보인다."""
        allowed = self.special_for_list()
        return not allowed or any(a in allowed for a in accts)

    @property
    def is_explore_only(self) -> bool:
        """의뢰 없이 그 장소의 자율 탐사로 바로 넘어가는 선택지인지.

        미수주 설명(description_quest) 없이 description_normal만 채운 행이다."""
        return not self.description_quest.strip() and bool(
            self.description_normal.strip()
        )

    def current_description(self) -> str:
        return (
            self.description_normal if self.taken_by_list() else self.description_quest
        )
