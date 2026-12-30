"""운영진이 "config" 시트에서 조정하는 게임 수치.

봇이 멘션을 처리하기 전에 시트 값을 읽어 `apply()`로 갈아 끼우고, 수치를 쓰는
쪽은 매번 `current()`로 읽는다. `current()`의 값을 모듈 상수나 인스턴스에 담아
두면 시트에서 고친 값이 그 자리에만 반영되지 않는다.

이 모듈의 기본값은 시트를 읽을 수 없거나 값이 잘못됐을 때 쓴다.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from typing import Any, Optional


def _number(default: int, *, low: int, high: int) -> Any:
    return field(default=default, metadata={"low": low, "high": high})


@dataclass(frozen=True)
class GameConfig:
    # 공격 굴림에 쓰는 d6 개수. 성장 마일스톤마다 운영진이 올린다.
    attack_dice_count: int = _number(2, low=1, high=20)

    # 대련의 임시 체력은 최대 체력의 이 백분율(내림)이다.
    practice_temp_hp_percent: int = _number(80, low=1, high=100)
    # 대련에서는 부활 페널티(받는 대미지 증가)를 이 백분율만큼만 받는다.
    # 결투와 상시전투는 본 전투와 같이 전부 받는다.
    practice_revival_penalty_percent: int = _number(50, low=0, high=100)
    # 결투가 끝나면 승패와 무관하게 참가자 전원이 그 결투에서 받은 임시 체력
    # 피해의 이 백분율(내림)만큼 실제 체력을 잃는다.
    duel_settlement_damage_percent: int = _number(50, low=0, high=100)

    # 키워드 보정의 체력 대가.
    keyword_boost_hp_cost: int = _number(20, low=0, high=1000)
    # 기본 공격([공격+/대상])의 공격 굴림에 더해지는 보정. 고정 대미지와 달리
    # 주는/받는 대미지 배율이 곱해지기 전에 더해지므로 배율 보정을 함께 받는다.
    keyword_boost_attack_bonus: int = _number(15, low=0, high=1000)
    # 대미지 스킬의 굴림 보정. keyword_mode를 비워 둔 스킬이 쓰는 기본값이다.
    keyword_boost_skill_bonus: int = _number(10, low=0, high=1000)

    # 부활 1회당 받는 대미지 증가(퍼센트 포인트).
    revival_received_damage_percent: int = _number(10, low=0, high=1000)

    # 전용 항목이 있는 캐릭터에게 일반 항목 대신 전용 항목을 뽑아 줄 확률.
    # 전부 한 풀에 섞으면 일반 항목 수에 묻혀 전용 항목이 거의 나오지 않고,
    # 항상 전용만 주면 매일 같은 내용이 반복된다.
    daily_quest_special_chance_percent: int = _number(50, low=0, high=100)


_current = GameConfig()


def current() -> GameConfig:
    return _current


def apply(config: GameConfig) -> None:
    global _current
    _current = config


def _parse_int(raw: Any) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_blank(raw: Any) -> bool:
    return raw is None or str(raw).strip() == ""


def parse_config_rows(
    rows: Iterable[Mapping[str, Any]], *, use_test_values: bool
) -> tuple[GameConfig, list[str]]:
    """시트 행을 GameConfig와 문제 목록으로 바꾼다. 문제가 있는 항목만 기본값을
    쓰므로, 한 칸을 잘못 적어도 나머지 값은 그대로 반영된다."""
    defaults = GameConfig()
    specs = {f.name: f for f in fields(GameConfig)}
    values: dict[str, int] = {}
    problems: list[str] = []
    seen: set[str] = set()

    for row in rows:
        key = str(row.get("key") or "").strip()
        if not key:
            continue
        if key not in specs:
            problems.append(f"{key}: 봇이 모르는 key입니다.")
            continue
        if key in seen:
            problems.append(f"{key}: 행이 둘 이상이라 첫 행만 씁니다.")
            continue
        seen.add(key)

        raw = row.get("value")
        if use_test_values and not _is_blank(row.get("value_test")):
            raw = row.get("value_test")
        low, high = specs[key].metadata["low"], specs[key].metadata["high"]
        value = _parse_int(raw)
        if value is None or not low <= value <= high:
            shown = "빈칸" if _is_blank(raw) else raw
            problems.append(
                f"{key}: {low}~{high} 사이의 정수여야 합니다."
                f" (입력: {shown}, 기본값 {getattr(defaults, key)} 사용)"
            )
            continue
        values[key] = value

    for key in specs:
        if key not in seen:
            problems.append(
                f"{key}: 행이 없습니다. (기본값 {getattr(defaults, key)} 사용)"
            )
    return replace(defaults, **values), problems
