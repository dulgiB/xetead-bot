import abc
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, cast

from battle.exceptions import (
    CommandValidationError,
    error_character_target_required,
    error_column_target_required,
    error_distinct_columns_required,
    error_invalid_command_format,
    error_invalid_move_destination,
    error_self_target_not_allowed,
    error_summon_target_required,
)
from battle.objects.define import BattlefieldColumnIndex
from battle.objects.models import CharacterId
from utils.battle_helpers import columns_for_span

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext


@dataclass(frozen=True)
class SkillTargetRule(abc.ABC):
    context: "BattlefieldContext"
    skill_holder_id: CharacterId

    # 커맨드에 적힌 대상 입력을 무시하고 규칙이 스스로 대상을 정하는지.
    # ClassVar이라 인스턴스 없이도 판정할 수 있다 — keyword_config_error가 쓴다.
    ignores_input_targets: ClassVar[bool] = False
    # 시트의 target_count가 "입력할 수 있는 대상 수"가 아니라 규칙의 범위를
    # 뜻하는지. 그런 규칙은 입력을 하나만 받으므로 대상 수 검증과 "대상 추가"
    # 모드가 그 값을 쓰면 안 된다.
    target_count_is_area: ClassVar[bool] = False
    # 지정한 열마다 시전자 사거리 안인지 보는지. 대미지 대상 검증은 캐릭터가
    # 있는 열만 보므로, 빈 열에도 효과를 거는 규칙은 이걸 켜야 사거리 제한이
    # 생긴다(command_processors._range_checked_column_inputs()).
    range_checked_per_column: ClassVar[bool] = False

    target_count: int = 1

    @abc.abstractmethod
    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        pass


@dataclass(frozen=True)
class SkillTargetRuleSelf(SkillTargetRule):
    """
    자신을 대상으로 하는 스킬 효과

    ex. 자신에게 버프 부여, 자신의 체력을 회복, 자신의 체력을 10 소모
    """

    ignores_input_targets: ClassVar[bool] = True

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        return [self.skill_holder_id]


@dataclass(frozen=True)
class SkillTargetRuleColumn(SkillTargetRule):
    """
    사용자의 사거리 내 0-6 사이의 위치 index를 기준으로 하는 스킬 효과
    - 인원 상한 없음 (광역기 개념)

    ex. 본인의 현재 위치가 3열이고 사거리가 1이면
    "2슬롯을 공격한다"는 효과로 2, 3열을 대상으로 지정해서 사용 가능
    """

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        target_id_list: list[CharacterId] = []
        target_faction = self.context.characters[self.skill_holder_id].foe_faction

        # 열을 빼먹거나 이름을 넣는 것은 흔한 입력 실수다 — 빈 입력을 통과시키면
        # 아무도 맞지 않은 채 코스트만 소모되고, assert로 두면 답글 없이 조용히
        # 실패하므로 입력 오류로 취급해 안내 문구를 돌려준다.
        if not targets or not all(
            isinstance(target, BattlefieldColumnIndex) for target in targets
        ):
            raise CommandValidationError(error_column_target_required())
        columns = cast(list[BattlefieldColumnIndex], targets)
        for column in columns:
            target_id_list += self.context.projected_characters_in_column(
                target_faction, column
            )
        return target_id_list


@dataclass(frozen=True)
class SkillTargetRuleDistinctColumns(SkillTargetRuleColumn):
    """서로 다른 열을 정확히 target_count개 지정하는 적 진영 열 광역. 빈 열에도
    효과(구역 디버프 등)를 거는 스킬용이라 열마다 사거리를 본다."""

    range_checked_per_column: ClassVar[bool] = True

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        columns = [t for t in targets if isinstance(t, BattlefieldColumnIndex)]
        if len(columns) == len(targets) and (
            len(set(columns)) != len(columns) or len(columns) != self.target_count
        ):
            raise CommandValidationError(
                error_distinct_columns_required(self.target_count)
            )
        return super().get_targets(targets)


@dataclass(frozen=True)
class SkillTargetRuleColumnRange(SkillTargetRule):
    """
    사용자의 사거리 내 열 1개를 지정하면, 그 열을 중심으로 좌우
    target_count열씩 확장한 열 전체를 대상으로 하는 스킬 효과
    (target_count 1 → 3열, 2 → 5열).
    필드 경계를 넘어가는 열은 자연히 제외되어 5개 미만이 될 수 있다.
    - 대상 진영은 SkillTargetRuleColumn과 동일하게 항상 시전자의 적 진영.
    - 인원 상한 없음 (광역기 개념)

    ex. target_count가 2면 사거리 내 열 하나를 지정해 그 열 ±2열, 총 5열의 적 전체를 공격
    """

    target_count_is_area: ClassVar[bool] = True

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        target_id_list: list[CharacterId] = []
        target_faction = self.context.characters[self.skill_holder_id].foe_faction

        # 열을 빼먹거나 이름을 넣는 것은 흔한 입력 실수다 — 빈 입력을 통과시키면
        # 아무도 맞지 않은 채 코스트만 소모되고, assert로 두면 답글 없이 조용히
        # 실패하므로 입력 오류로 취급해 안내 문구를 돌려준다.
        if not targets or not all(
            isinstance(target, BattlefieldColumnIndex) for target in targets
        ):
            raise CommandValidationError(error_column_target_required())
        columns = cast(list[BattlefieldColumnIndex], targets)

        expanded_column_values: set[int] = set()
        for column in columns:
            for offset in range(-self.target_count, self.target_count + 1):
                candidate = column.value + offset
                if 0 <= candidate < BattlefieldColumnIndex.NONE.value:
                    expanded_column_values.add(candidate)

        for column_value in sorted(expanded_column_values):
            column = BattlefieldColumnIndex(column_value)
            target_id_list += self.context.projected_characters_in_column(
                target_faction, column
            )

        return target_id_list


@dataclass(frozen=True)
class SkillTargetRuleAllyColumn(SkillTargetRule):
    """
    사용자의 사거리 내 0-6 사이의 위치 index를 기준으로, 시전자와 같은 진영의
    캐릭터를 대상으로 하는 스킬 효과 (아군 대상 열 광역)
    - 인원 상한 없음 (광역기 개념)

    ex. 자신의 사거리 내 아군 열 하나를 지정해 그 열의 아군 전체에게 버프 부여
    """

    range_checked_per_column: ClassVar[bool] = True

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        target_id_list: list[CharacterId] = []
        target_faction = self.context.characters[self.skill_holder_id].faction

        # 열을 빼먹거나 이름을 넣는 것은 흔한 입력 실수다 — 빈 입력을 통과시키면
        # 아무도 맞지 않은 채 코스트만 소모되고, assert로 두면 답글 없이 조용히
        # 실패하므로 입력 오류로 취급해 안내 문구를 돌려준다.
        if not targets or not all(
            isinstance(target, BattlefieldColumnIndex) for target in targets
        ):
            raise CommandValidationError(error_column_target_required())
        columns = cast(list[BattlefieldColumnIndex], targets)
        for column in columns:
            target_id_list += self.context.projected_characters_in_column(
                target_faction, column
            )
        return target_id_list


@dataclass(frozen=True)
class SkillTargetRuleAllAllies(SkillTargetRule):
    """
    시전자와 동일 진영의 모든 캐릭터를 대상으로 하는 스킬 효과. 시전자
    자신은 대상에서 제외한다.
    - 열/이름 입력을 받지 않는다(ignores_input_targets=True).
    - 인원 상한 없음 (광역기 개념)

    ex. 자신을 희생해 자신을 제외한 아군 전체를 회복
    """

    ignores_input_targets: ClassVar[bool] = True

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        holder = self.context.characters[self.skill_holder_id]
        return [
            char_id
            for char_id, char in self.context.characters.items()
            if char_id != self.skill_holder_id and char.faction == holder.faction
        ]


@dataclass(frozen=True)
class SkillTargetRuleNamed(SkillTargetRule):
    """
    대상의 이름을 지정하여 사용 가능한 스킬 효과
    - 스킬 사용자의 공격 사거리 제한을 따름

    ex. 좌우 2칸 내의 아군을 1인 지정하여 회복, 전방 3칸 내의 적군을 1인 지정하여 공격
    """

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        # 반대 방향의 입력 실수(개체 지정 스킬에 열 번호)도 같은 이유로 안내한다.
        if not all(isinstance(target, CharacterId) for target in targets):
            raise CommandValidationError(error_character_target_required())
        return cast(list[CharacterId], targets)


@dataclass(frozen=True)
class SkillTargetRuleNamedExcludingSelf(SkillTargetRuleNamed):
    """
    SkillTargetRuleNamed와 같지만 시전자 자신은 대상으로 지정할 수 없다.
    - "자신 외의 아군을 지정한다"처럼 자기 지정이 설계상 성립하지 않는 스킬용.
      조용히 걸러내지 않고 입력 오류로 돌려주는 이유는, 자기 지정이 통과하면
      본인에게 걸린 버프가 다른 버프와 맞물려 의도하지 않은 자기 콤보가
      되기 때문이다(지정했는데 아무 일도 안 일어나는 것도 혼란스럽다).

    ex. 사거리 내의 자신 외 아군을 지정해 표식을 부여
    """

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        character_targets = super().get_targets(targets)
        if self.skill_holder_id in character_targets:
            raise CommandValidationError(error_self_target_not_allowed())
        return character_targets


@dataclass(frozen=True)
class SkillTargetRuleNamedWithColumn(SkillTargetRule):
    """
    캐릭터 1명과 그 캐릭터에 인접한 열 1개(생략 가능)를 동시에 지정하는 스킬 효과.
    - 열을 지정하지 않으면 이동 없이 캐릭터만 대상이 된다.
    - 열을 지정하면 대상 캐릭터의 "현재 위치" 기준 ±1열이어야 한다.

    ex. 스킬/스킬명/대상A       (열 생략)
        스킬/스킬명/대상A/3열   (대상A를 3열로 이동)
    """

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        characters = [t for t in targets if isinstance(t, CharacterId)]
        columns = [t for t in targets if isinstance(t, BattlefieldColumnIndex)]

        if len(characters) != 1 or len(columns) > 1:
            raise CommandValidationError(error_invalid_command_format())

        # 에너미 POST 재전개는 선언 때 검증한 입력을, 대상이 이미 그 열로 옮겨진
        # 전장에서 다시 펼친다 — 다시 재면 "점유 열 지정"으로 보여 정산이 멈춘다.
        if columns and not self.context.expansion_is_resolution:
            # 다열 대상은 점유 열 어느 쪽에든 붙어 있으면 인접으로 본다
            # (점유 열 자체를 지정하는 것은 "이동 없음"이라 거부한다).
            target_columns = self._current_columns(characters[0])
            distance = min(
                abs(column.value - columns[0].value) for column in target_columns
            )
            if distance != 1:
                raise CommandValidationError(error_invalid_move_destination(columns[0]))

        return characters

    def _current_columns(
        self, char_id: CharacterId
    ) -> tuple[BattlefieldColumnIndex, ...]:
        """인접 판정에 쓸 대상의 점유 열. 같은 커맨드의 앞 파트가 옮긴 위치에서
        잰다 — 시전자 자신이면 출발 열(skill/models.departure_column()과 같은
        값), 다른 캐릭터면 projected_columns(). 파트는 처리 전에 한꺼번에
        전개되므로 전장 위치는 아직 이동 전이다."""
        if char_id == self.skill_holder_id:
            departure = self.context.expansion_departures.get(char_id)
            if departure is not None:
                return columns_for_span(
                    departure, self.context.characters[char_id].span
                )
        return self.context.projected_columns(char_id)


@dataclass(frozen=True)
class SkillTargetRuleSummon(SkillTargetRule):
    """
    열 1개와 필드에 없는 캐릭터 1명을 함께 지정하는 소환 스킬용 규칙.
    - 지정한 캐릭터는 아직 필드에 없으므로 대상 목록은 비어 있다. 열과 이름은
      효과(SkillEffectSummon)가 입력 그대로(raw_targets) 읽는다.
    - 입력은 순서와 무관하게 열 하나, 이름 하나여야 한다. 시트의
      target_count는 SkillTargetRuleNamedWithColumn과 같이 2로 적는다.

    ex. 스킬/스킬명/3열/에너미A
    """

    def get_targets(
        self, targets: list[BattlefieldColumnIndex | CharacterId]
    ) -> list[CharacterId]:
        characters = [t for t in targets if isinstance(t, CharacterId)]
        columns = [t for t in targets if isinstance(t, BattlefieldColumnIndex)]
        if len(characters) != 1 or len(columns) != 1:
            raise CommandValidationError(error_summon_target_required())
        return []
