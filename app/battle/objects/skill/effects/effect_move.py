from dataclasses import replace
from typing import TYPE_CHECKING

from battle.objects.buff.buff_base import BuffAddData, BuffRemoveData
from utils.battle_helpers import COLUMN_COUNT

from battle.objects.define import BattlefieldColumnIndex, ValueSourceType
from battle.objects.models import CharacterId, DamageData, HealData, MoveData
from battle.objects.skill.models import (
    SkillEffectBase,
    departure_column,
    landing_column,
)

if TYPE_CHECKING:
    from battle.core.battlefield_context import BattlefieldContext


def _max_anchor(span: int) -> int:
    """여러 열을 차지하는 캐릭터가 설 수 있는 가장 오른쪽 기준 열. 기준 열은
    항상 가장 왼쪽이므로, 오른쪽 끝이 전장을 넘지 않으려면 여기까지다."""
    return COLUMN_COUNT - span


def _move_toward(
    from_pos: BattlefieldColumnIndex,
    toward_pos: BattlefieldColumnIndex,
    steps: int,
    span: int = 1,
) -> BattlefieldColumnIndex:
    if from_pos.value < toward_pos.value:
        return BattlefieldColumnIndex(min(_max_anchor(span), from_pos.value + steps))
    elif from_pos.value > toward_pos.value:
        return BattlefieldColumnIndex(max(0, from_pos.value - steps))
    return from_pos  # 동일 위치면 이동 없음


def _move_away_from(
    from_pos: BattlefieldColumnIndex,
    away_from: BattlefieldColumnIndex,
    steps: int,
    span: int = 1,
) -> BattlefieldColumnIndex:
    if from_pos.value < away_from.value:
        return BattlefieldColumnIndex(max(0, from_pos.value - steps))
    elif from_pos.value > away_from.value:
        return BattlefieldColumnIndex(min(_max_anchor(span), from_pos.value + steps))
    return from_pos  # 동일 위치면 방향 불명, 이동 없음


def _span_of(context: "BattlefieldContext", char_id: CharacterId) -> int:
    character = context.characters.get(char_id)
    return character.span if character is not None else 1


class SkillEffectMove(SkillEffectBase):
    """대상(또는 시전자)을 옮긴다. 시전자 위치를 기준으로 삼는 값 소스(시전자의
    위치로·시전자 쪽으로·시전자 반대쪽으로)는 departure_column()으로 읽는다 —
    `[이동/2열 - 끌어오기/대상]`처럼 앞 파트가 시전자를 옮겼으면 그 목적지가
    기준이어야 하는데, 전개 시점의 전장 위치는 아직 이동 전이다. 옮겨지는
    대상의 위치도 같은 이유로 projected_position()으로 읽는다."""

    @property
    def lands_on_target_column(self) -> bool:
        return self.value_source == ValueSourceType.TARGET_CURR_POSITION

    def preview_moves(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: tuple = (),
    ) -> list[MoveData]:
        # _expand()는 부수효과가 없으므로 그대로 전개해 이동만 읽는다.
        return self.expand(context, holder, targets, raw_targets)[0]

    def _expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: tuple = (),
    ) -> tuple[
        list[MoveData],
        list[DamageData],
        list[HealData],
        list[BuffAddData],
        list[BuffRemoveData],
    ]:
        assert self.value_source is not None

        if self.value_source == ValueSourceType.FIXED:
            return (
                [
                    MoveData(
                        character_id=target,
                        to_position=BattlefieldColumnIndex(self.value),
                        is_forced=target != holder,
                    )
                    for target in targets
                ],
                [],
                [],
                [],
                [],
            )

        elif self.value_source == ValueSourceType.SELF_CURR_POSITION:
            holder_pos = departure_column(context, holder)
            return (
                [
                    MoveData(
                        character_id=target,
                        to_position=holder_pos,
                        is_forced=target != holder,
                    )
                    for target in targets
                ],
                [],
                [],
                [],
                [],
            )

        elif self.value_source == ValueSourceType.TARGET_CURR_POSITION:
            return (
                [
                    MoveData(
                        character_id=holder,
                        to_position=landing_column(context, target, raw_targets),
                        is_forced=False,
                    )
                    for target in targets
                ],
                [],
                [],
                [],
                [],
            )

        elif self.value_source == ValueSourceType.TOWARD_HOLDER:
            steps = self.value if self.value is not None else 1
            holder_pos = departure_column(context, holder)
            return (
                [
                    MoveData(
                        character_id=target,
                        to_position=_move_toward(
                            context.projected_position(target),
                            holder_pos,
                            steps,
                            _span_of(context, target),
                        ),
                        is_forced=target != holder,
                    )
                    for target in targets
                ],
                [],
                [],
                [],
                [],
            )

        elif self.value_source == ValueSourceType.INPUT_COLUMN:
            columns = [t for t in raw_targets if isinstance(t, BattlefieldColumnIndex)]
            if not columns:
                # 열을 지정하지 않으면 이동 없이 현재 위치를 유지한다.
                return ([], [], [], [], [])
            to_pos = columns[0]
            return (
                [
                    MoveData(
                        character_id=target,
                        to_position=to_pos,
                        is_forced=target != holder,
                    )
                    for target in targets
                ],
                [],
                [],
                [],
                [],
            )

        elif self.value_source == ValueSourceType.AWAY_FROM_HOLDER:
            steps = self.value if self.value is not None else 1
            holder_pos = departure_column(context, holder)
            return (
                [
                    MoveData(
                        character_id=target,
                        to_position=_move_away_from(
                            context.projected_position(target),
                            holder_pos,
                            steps,
                            _span_of(context, target),
                        ),
                        is_forced=target != holder,
                    )
                    for target in targets
                ],
                [],
                [],
                [],
                [],
            )

        else:
            raise ValueError(self.value_source)


class SkillEffectMoveWithHpCost(SkillEffectMove):
    """시전자가 스스로 옮겨 가며, 옮긴 열 1개당 체력을 value만큼 치른다.

    value를 체력 대가로 쓰므로, value를 이동 칸 수·목적지로 읽는 값 소스
    (고정값·시전자 쪽으로·반대쪽으로)는 받지 않는다. 체력이 대가 이하이면
    사전 검증이 커맨드를 거부한다(command_processors._validate_move_hp_cost())."""

    _SOURCES_WITHOUT_VALUE = (
        ValueSourceType.TARGET_CURR_POSITION,
        ValueSourceType.INPUT_COLUMN,
    )

    def _expand(
        self,
        context: "BattlefieldContext",
        holder: CharacterId,
        targets: list[CharacterId],
        raw_targets: tuple = (),
    ) -> tuple[
        list[MoveData],
        list[DamageData],
        list[HealData],
        list[BuffAddData],
        list[BuffRemoveData],
    ]:
        if self.value_source not in self._SOURCES_WITHOUT_VALUE:
            raise ValueError(self.value_source)
        hp_per_column = self.value or 0
        moves, damages, heals, buff_adds, buff_removes = super()._expand(
            context, holder, targets, raw_targets
        )
        start = departure_column(context, holder)
        charged: list[MoveData] = []
        for move in moves:
            if move.character_id == holder:
                columns = abs(move.to_position.value - start.value)
                move = replace(move, hp_cost=hp_per_column * columns)
                start = move.to_position
            charged.append(move)
        return charged, damages, heals, buff_adds, buff_removes
