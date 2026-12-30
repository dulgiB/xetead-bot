# CLAUDE.md

## 프로젝트 개요

TRPG 캠페인의 전투를 자동 정산하는 Mastodon 봇. 전투 로직(`app/battle/`)과 봇 인터페이스(`app/bot/`)가 분리되어 있다.

데이터(스킬, 버프, 캐릭터)는 Google Spreadsheet에서 로드하며, 클래스 이름을 문자열로 저장하고 `importlib`로 동적 dispatch한다.

---

## 디렉터리 구조

```
app/
  battle/
    core/
      battlefield_context.py   # 전장 전체 상태 (캐릭터, 위치, 버프, 결과)
      round_manager.py          # 라운드 페이즈 관리 및 커맨드 라우팅
      command_expanders.py      # CommandPart → CommandPartData 전개
      command_processors.py     # 전개 전 검증 + 실제 효과 적용
      command_calculator.py     # 이동/대미지/힐/버프 개별 처리 + 버프 이벤트 적용
      buff_container.py         # 버프 생명주기 (추가/제거/라운드 훅/반응형 트리거)
      field_effect_container.py # 필드 효과 생명주기 (등록/해제/스탯 오프셋/중간 참전)
      joint_skill.py            # 합동 스킬 (짝 선언 대기, 검증, 재기동 상태)
      charm_aura_container.py   # 부적 (라운드 시작 시 소지자 사거리 내 같은 진영에 1턴 버프)
      commands/
        define.py               # RoundPhaseType enum
        models.py               # CharacterCommand, CommandPart, CommandPartData, DamageCalculateData 등
        parser.py               # 문자열 → CharacterCommand 파싱
        admin.py                 # AdminCommand 계열 (강제 이동/대미지/힐/버프 부여·제거)
    exceptions.py                # CommandValidationError, 검증 실패 메시지 생성 함수들
    logger.py                    # Logger, CommandResult (콘솔 디버그 로그)
    practice/                    # 대련/결투/상시전투 전용 축소 라운드 관리
      context.py                 # PracticeBattlefieldContext
      define.py                  # SideType, PracticeBattleMode, PracticeRoundPhase
      round_manager.py           # PracticeRoundManager
    objects/
      buff/
        buff_base.py             # BuffBase, BuffDurationCounter, BuffAddData
        buff_events.py           # BuffEvent 추상 기반
        buffs/                   # 개별 버프 구현체
        models.py                # BuffData (스프레드시트 행 대응)
        conditions.py            # 버프 적용 조건
        reactive_damage.py       # 제3자 반응형 대미지에 주는/받는 대미지 버프 반영
        damage_factory.py        # 계수 기반 대미지(DamageCalculateData) 생성 헬퍼
      skill/
        models.py                # SkillData, SkillEffectBase, Skill
        target_functions.py      # SkillTargetRule 구현체
        effects/                 # 개별 스킬 효과 구현체
        define.py                # SkillValueType
      passive_skill/
        models.py                # PassiveSkillData ("스킬_패시브"/"버프_패시브" 시트 대응)
        passive_skill.py         # PassiveSkillWrapperBuff/Event — BuffBase 인터페이스로 감싸 BuffContainer에 등록
      field_effect/
        models.py                # FieldEffect, FieldEffectOp, FieldEffectSource, 센티넬 홀더
      item/
        models.py                # Item, ItemData (소비형 아이템 슬롯, 부적의 passive_skill_id)
      character/
        combat_character.py      # CombatCharacter
        combat_stats.py          # CombatStats
        buffed_stats.py          # 버프 반영 후 최종 스탯 계산
      extensions.py                # CommandPart 코스트 계산 (get_total_cost)
      models.py                    # CharacterId, DamageData, HealData, ValueWithModifiers 등
      define.py                    # 주요 enum (ActionType, BuffApplyTiming, CombatStatType 등)
  bot/                          # Mastodon 봇 인터페이스
    main.py                     # 봇 진입점 (MastodonBotListener)
    commands/
      admin.py                  # Admin 커맨드 핸들러
      character.py              # 캐릭터 전투 커맨드 핸들러
      noncombat.py              # 비전투 커맨드 핸들러 (판정, 의뢰, 상시조사)
    session.py                  # BattleSession
    practice_state.py           # PracticeBattleState (대련/결투/상시전투)
    noncombat_state.py          # NonCombatState
    load_data.py                # 스프레드시트 데이터 로딩
    log_sheets.py                # "필드"/"로그_전투"/"로그_비전투" 시트 기록 (내부 자동화 DB)
    field_sheet_renderer.py      # 공개용 "필드" 시트(관중 노출용) 렌더링
    field_sheet_image.py         # 공개용 "필드" 시트를 이미지로 캡처
    battle_reply_text.py         # 전투 커맨드 처리 결과 → 답글 텍스트 조립
    sheet_cache.py               # 시트 값(멘션 단위)·메타데이터(5분) 읽기 캐시
    sheet_writer.py              # 답글과 무관한 시트 기록을 넘기는 백그라운드 기록기
    bio_hp_sync.py               # 체력 기록 시 계정 자기소개의 "현재/최대" 표기 갱신(마스토돈 포크 관리자 API)
    thread_index.py              # 봇이 본 게시물의 부모 관계로 스레드 조상 판정(API 조회 절감)
  spreadsheets/
    models/                       # 스프레드시트 행 ↔ dataclass 매핑 (combat/noncombat/quest)
    inventory.py                  # 아이템 인벤토리 조회/차감
  utils/
    battle_helpers.py              # is_reachable() 등 사거리/위치 계산
    dice.py                        # nd6() 주사위 굴림
    game_config.py                 # "config" 시트에서 조정하는 게임 수치(current()/apply())
    name_matching.py               # 커맨드 고유명사 매칭 유틸 (공백 무관)
    logging.py                     # 대미지/회복 적용 콘솔 로그
```

---

## 커맨드 처리 파이프라인

```
입력 문자열
  └─ parse_character_command()          # parser.py
       └─ CharacterCommand (parts 리스트)
            └─ try_expansion_if_valid() # command_processors.py
                 ├─ 사전 검증 (사용자 존재, 스킬 등록 여부, target_count, 코스트, 대상 존재, 사거리)
                 └─ expand_character_command() # command_expanders.py
                      └─ list[CommandPartData] (move/damage/heal/buff_add 분리됨)
                           └─ process_move/damage/heal/buff_add()
                                └─ _apply_buff_events() → BuffEvent.apply()
```

각 `CommandPart` 하나가 여러 `CommandPartData`로 전개될 수 있다 (스킬 효과가 복수인 경우).

---

## 라운드 페이즈

```
ENEMY_PRE_ACTION  →  ALLY_ACTION  →  ENEMY_POST_ACTION  →  BUFF_UPDATE_AND_NEXT_ROUND_STANDBY
     (적 선언)          (아군 행동)        (적 공격 정산)            (버프 턴수 차감, 라운드 종료)
```

대련/상시전투는 이 4페이즈 대신 선공/후공 2페이즈를 쓴다
(`PracticeRoundManager`). 선공을 정하는 방식은 진영 구도에 따라 갈린다
(`_draw_movers()`):

- **대련/결투**: 매 라운드 다시 추첨한다. 밸런스가 PvE 기준으로 짜여 있어
  순서를 고정하면 불리한 캐릭터가 매번 같은 방식으로 지므로, "선공을 잡으면
  상대가 행동하기 전에 끝낼 수도 있다"는 역전 여지를 남기는 밸런스 장치다.
- **상시전투**: 아군(SIDE_1) 선공 고정. 본 전투가 아군 행동 뒤에 적 후행
  정산을 두는 것과 같은 순서다. 그만큼 적군이 거는 1턴짜리 효과는 구조적으로
  뒤로 밀리므로, 상시전투에 배치하는 적에게는 1턴 효과를 주지 않는 것이
  데이터 쪽 운영 원칙이다.

- 적군 커맨드는 **PRE**에서 이동과 PRE 타이밍 버프만 즉시 처리, 대미지/힐/POST 버프는 `remaining_parts_dict`에 저장했다가 **POST** 페이즈에 처리.
- 사거리 검증(`try_expansion_if_valid()`)은 PRE 선언 시점에만 돌므로, POST
  재전개 때 `_drop_targets_out_of_range()`가 그 시점 위치로 다시 본다 — 아군
  행동으로 밀려나거나 물러난 대상은 대미지와 그 대상에게 붙은 부가 효과가
  빠지고 답글에 "사거리 밖"으로 남는다. 도발 배정보다 먼저 거른다.
- `on_start_round()` = 코스트 초기화 + `ON_ROUND_START` 버프 이벤트.
- `on_finish_round()` = `ON_ROUND_END` 버프 이벤트 + 턴 차감/제거.

---

## 여러 열에 걸친 캐릭터 (`span`)

"에너미" 시트의 `span` 컬럼(정수, 기본 1)이 그 캐릭터가 전장에서 차지하는
열 수다. 2 이상이면 `position_map`의 **걸친 열 전부에 같은 슬롯 번호로**
등록되고, 배치·이동으로 지정하는 위치(`find_character_position()`)는 언제나
그중 **가장 왼쪽 열**이다. 점유 열 전체는
`BattlefieldContext.find_character_columns()`가 돌려준다.

"캐릭터" 시트에는 이 컬럼이 없어 아군은 항상 1이다 — 아군 자동 배치
(`_assign_random_positions()`)가 열별 인원을 세어 라운드 로빈으로 돌리는데,
다열 아군이 섞이면 그 셈이 어긋난다.

### 열 전부에 등록하는 이유

사거리 계산용 메타데이터로만 두지 않고 실제로 열마다 등록한다. 그래야
열당 인원 제한(`CHARACTER_PER_COLUMN`)이 덩치를 그대로 반영하고 — 큰 적의
"안쪽" 열에 다른 적이 더 들어가지 않는다 — 열 광역기(`SkillTargetRuleColumn`
계열, `SkillEffectSplashAlongPath`)가 별도 분기 없이 자연히 걸린다. 광역기가
덮은 열 수만큼 중복해서 잡히는 것이 의도다(2열에 걸친 적을 양쪽 열에서
때리면 두 번 맞는다).

모든 열에서 같은 슬롯 번호를 쓰는 것은 제거(`_remove_from_position_map()`)와
표시가 같은 캐릭터를 열마다 다른 자리로 보지 않게 하기 위해서다.
`try_find_empty_slot()`이 점유 열 전부에서 비어 있는 번호를 찾고, 없으면
자리가 없는 것으로 본다. 이동은 원래 자리를 비우고 들어가므로 자기 자신을
`ignore`로 넘긴다 — 안 그러면 이동 전후 점유 열이 겹치는 다열 캐릭터가 한
칸도 움직이지 못한다.

### 사거리와 "같은 열"

둘 다 **점유 열 전체 대 점유 열 전체**로 본다
(`utils/battle_helpers.is_reachable_between()`).

- 공격하는 쪽에서 보면 "대상의 점유 열 중 하나라도 사거리 안이면 공격 가능".
- 다열 캐릭터 자신에서 보면 "양 끝 열을 기준으로 자기 공격 범위를 책정".

둘은 같은 규칙의 양면이라 함수 하나로 처리한다. 진입점은
`BattlefieldContext.can_reach()`(사거리)와 `shares_column()`(한 열이라도
겹치면 같은 열)이며, 사거리·범위를 보는 모든 경로가 이 둘을 쓴다 —
커맨드 사전 검증과 POST 재검증(`command_processors.py`), 반응형 버프
(`BuffContainer`), 범위 Condition(`conditions.py`), 부적
(`CharmAuraContainer`), 패시브의 같은 열/인접 열 대상 해석
(`passive_skill.py`). 단일 열끼리는 기존 `is_reachable()`과 결과가 같아
기존 데이터는 그대로 동작한다.

### 돌진 착지 열

주대상의 열로 들어가는 효과(`SkillEffectMove`의 `상대의 현재 위치`,
`SkillEffectSplashAlongPath` — `SkillEffectBase.lands_on_target_column`)가 있는
스킬은 주대상 뒤에 그 대상이 걸친 열 하나를 덧붙일 수 있다(`[스킬명/대상/4열]`).
착지 열은 `skill/models.landing_column()`이 정하고, 생략하면 기준 위치다.
기준 위치로만 들어가면 사거리 안의 다른 점유 열을 두고 먼 쪽 끝으로 뛰게 된다.

사거리는 대상의 점유 열 전체가 아니라 **이동 전 위치 → 착지 열** 하나로 본다
(`try_expansion_if_valid()`). 대미지 검증은 이동을 반영한 뒤라 주대상과 같은
열에서 재므로 따로 보지 않으면 돌진 거리가 무제한이 된다. 경로 대미지는 출발
열부터 착지 열까지이며, 그 사이에 걸친 다열 에너미는 겹친 열 수만큼 맞는다. 주대상은
착지 열에서 주대상 대미지를 받으므로 그 열만 빠지고, 경로상 나머지 자기 열에서는
맞는다. 같은 열의 대상을 치면 그 열의 나머지 적이 경로 대미지를 받는다.

**경로에는 출발 열과 도착 열이 모두 들어간다** — 경로 광역과 열 돌진이 같은
규칙이다. 돌진 스킬마다 출발 열 포함 여부가 다르면 설명만 보고 범위를 알 수
없기 때문이다. 다열 시전자의 열 돌진은 출발할 때 차지하던 열부터 도착해 차지하는
열까지 전부다(`dash_path_columns()`).

### 열 돌진 (`SkillEffectDashToColumn`)

주대상 없이 **열을 지정해** 돌진하는 효과다. 캐릭터가 없는 열도 지정할 수
있고, 출발 열부터 도착 열까지(양 끝 포함)의 적 전원이 같은 계수로 맞는다.
열 입력은 `SkillTargetRuleColumn`(`target_count` 1)이 받고, 규칙이 잡아 주는
도착 열의 대상은 쓰지 않는다. 사거리는 이동 전 위치 → 도착 열로 본다
(`SkillEffectBase.dash_destination()`, `try_expansion_if_valid()`).

**출발 열은 전장 위치가 아니라 `skill/models.departure_column()`으로 읽는다**
(경로 광역 `SkillEffectSplashAlongPath`도 같다). 두 군데에서 전장 위치가
출발 열이 아니기 때문이다:

- 한 커맨드의 파트는 처리 전에 한꺼번에 전개되므로, `[이동/2열 - 돌진/…]`의
  돌진 파트를 전개할 때 앞 파트의 이동이 아직 전장에 없다.
  `expand_character_command()`가 파트마다 앞 파트의 이동을 반영한 출발 열을
  `BattlefieldContext.expansion_departures`에 넣어 둔다.
- 에너미는 이동을 선언(PRE)에 끝내고 대미지를 정산(POST)에 재전개하므로,
  재전개 때는 이미 도착 열에 서 있다. PRE가 선언 직전 위치를
  `CharacterCommand.departure_position`에 남기고 재전개가 그 값에서 시작한다.

공개 "필드" 시트의 광역 예고 행(`_aoe_mark_row()`)도 같은 출발 열에서 경로
전체를 표시한다.

### 앞 파트의 이동을 뒤 파트가 이어받는다

한 커맨드의 파트는 처리 전에 한꺼번에 전개·검증되므로, 앞 파트의 이동(이동
커맨드, 돌진, 밀어내기·끌어오기·대상을 열로 옮기는 스킬)은 아직 전장에 없다.
뒤 파트는 위치를 전장이 아니라 아래 보정에서 읽는다.

- **시전자**: `departure_column()`(`expansion_departures`). 경로 광역·열 돌진의
  출발 열, `SkillEffectMove`의 시전자 위치 기준 값 소스(시전자의 위치로·쪽으로·
  반대쪽으로), `SkillTargetRuleNamedWithColumn`의 자신 지정 인접 판정이 쓴다.
- **다른 캐릭터**: `BattlefieldContext.projected_position()`/`projected_columns()`/
  `projected_characters_in_column()`(`expansion_positions`). 착지 열
  (`landing_column()`), 경로 광역·열 돌진의 경로 대상, 열 광역 규칙의 대상,
  끌어오기·밀어내기의 대상 위치, 대상 열에 거는 버프가 쓴다 —
  `[밀어내기/대상 - 돌진/대상]`의 돌진은 밀려난 열로 들어간다. 위치를 읽는 새
  효과·규칙도 `find_character_position()`/`position_map` 대신 이쪽을 쓴다.
- **사전 검증**(`try_expansion_if_valid()`)은 전개가 끝난 뒤 돌므로 보정이
  이미 비어 있다. 대신 검증 루프가 앞 파트의 이동을 따라가며 대미지 사거리와
  착지 열 사거리를 목적지에서 잰다. 같은 파트 안에서는 반영하지 않는다
  ("대미지를 입히고 옮긴다" 스킬의 사거리는 선언한 대상의 현재 위치 기준).
- **코스트**는 전개 **전에** 계산해야 하므로(`expand()`가 디버프 일괄 제거 같은
  부수효과를 즉시 일으킨다) `command_expanders.project_holder_positions()`가
  이동만 부수효과 없이 미리 읽어 `get_total_cost(positions_after=...)`에 넘긴다.
  이동은 효과의 `SkillEffectBase.preview_moves()`가 돌려주므로, **캐릭터를
  옮기는 효과를 새로 만들면 이 메서드를 오버라이드한다** — 빠뜨리면 그 스킬
  뒤의 이동이 이동 전 위치에서 코스트를 잰다.
- **에너미 POST 재전개**(`CharacterCommand.is_resolution_reexpansion`)는 PRE의
  이동이 끝난 전장에서 다시 펼치므로 다른 캐릭터의 보정을 쌓지 않는다(쌓으면
  밀어내기가 두 번 반영된다). 선언 시점 위치를 전제로 한 입력 검증도
  `BattlefieldContext.expansion_is_resolution`을 보고 건너뛴다 — 인접 열로
  옮기는 스킬은 재전개 때 대상이 이미 그 열에 있어 "점유 열 지정"으로 보인다.
- **버프**도 같은 문제가 있다. 앞 파트가 건 버프는 처리 단계에서야 붙으므로,
  보유 여부로 갈리는 효과(`SkillEffectDamageAndAddHolderBuff`/
  `SkillEffectDamageAndConsumeHolderBuff`)는 `BattlefieldContext.projected_has_buff()`로
  읽는다(`expansion_buffs`, `command_expanders._track_buffs()`). 스택 일부만
  걷힐 수 있는 적층형은 보유 여부를 미리 정할 수 없어 남기지 않는다.

### 이동 체력 대가 (`MoveData.hp_cost`)

`SkillEffectMoveWithHpCost`는 시전자가 옮긴 열 수만큼 체력을 치르는 이동이다.
대가는 `CommandPartCalculator._process_move()`가 그 자리에서 깎는다 —
대미지 파이프라인을 타면 수취인 변경·방어막·반사·부활 페널티가 끼어들고,
커맨드가 끝난 뒤(키워드 보정 대가처럼) 깎으면 같은 파트의 대미지가 잃은 체력을
읽는 효과(`BuffGivenDamageByLostHp`)에 그 대가를 반영하지 못한다. 답글과 시트
반영은 키워드 보정 대가와 같은 대미지 로그 엔트리로 탄다.

사전 검증(`command_processors._validate_move_hp_cost()`)은 커맨드의 대가를 다 합쳐
현재 체력이 그 이하이면 거부한다. 키워드 보정 대가가 같은 체력에서 나가면
(`BattlefieldContext.keyword_cost_uses_battle_hp`, 결투만 실제 체력에서 따로
나간다) 그것까지 합친다 — 따로 보면 둘 다 통과하고 합쳐서 쓰러진다.

### 전장 경계

기준이 가장 왼쪽 열이므로 설 수 있는 오른쪽 한계는 `7 - span`열이다.
벗어나는 배치·이동은 `error_span_out_of_board()`로 거부한다. 밀어내기/끌어오기
(`effect_move.py`)의 clamp도 6이 아니라 이 값을 상한으로 쓴다 — 6으로 두면
강제 이동이 조용히 전장 밖으로 밀어낸다.

### 표시

공개 "필드" 시트는 다열 캐릭터를 **가장 왼쪽 열에만 쓰고 점유 열만큼 셀을
병합해** 한 덩어리로 보여준다. 병합된 범위는 좌상단 칸의 값만 보이므로 열마다
같은 내용을 반복해 쓰면 가려질 뿐이고, 나머지 칸은 비워 이전 렌더링의 잔재도
함께 지운다.

행(슬롯)은 `field_sheet_renderer._assign_block_slots()`가 왼쪽 열부터 훑으며
캐릭터마다 "자기가 걸친 열 전부에서 비어 있는 가장 앞 행"을 한 번만 잡아
정한다 — 열마다 따로 앞으로 당기면(캐릭터가 빠져 생긴 구멍을 메우는 기존
동작) 다열 캐릭터가 열마다 다른 행에 그려져 덩치가 끊겨 보이기 때문이다.

병합은 부적 행과 같이 **렌더링마다 진영 격자 전체를 풀고 다시 건다**
(`_faction_merge_requests()`) — 덩치가 움직이거나 쓰러지면 범위가 달라지는데
남겨 두면 엉뚱한 칸이 계속 묶여 있다. 병합이 없는 진영(아군은 항상 한 열)에도
해제는 보낸다. 값·메모와 같은 `batchUpdate` 배열에 실리므로 추가 API 호출은
없다(아래 "스프레드시트 API 쓰기 할당량" 참고).

재기동 복원("필드" 시트 스냅샷)에는 가장 왼쪽 열만 싣는다 — `span`은
"에너미" 시트가 진실 공급원이라 복원 때 다시 읽는다.

---

## 버프 시스템

### 등록

스프레드시트 "버프" 시트(컬럼 스키마는
[SPREADSHEET_SCHEMA.md](SPREADSHEET_SCHEMA.md#버프-시트-버프) 참고) →
`BuffData.from_dict()` → `buff_class_name` 문자열(시트 컬럼명은 `buff_name`)로
`importlib` dispatch → `BuffBase` 구현체 인스턴스화.

### 타이밍

| `BuffApplyTiming`               | 트리거                                                              |
|----------------------------------|-------------------------------------------------------------------|
| `ON_BATTLE_START`                 | `buff_container.on_battle_start()`                                 |
| `ON_ROUND_START`                  | `buff_container.on_round_start()`                                   |
| `ON_ACTION`                       | `_apply_buff_events()` (자신이 공격/피격 시)                              |
| `ON_ENEMY_POST_ACTION`            | `buff_container.on_enemy_post_action()`                             |
| `ON_ENEMY_POST_ACTION_RESOLVED`   | `buff_container.on_enemy_post_action_resolved()` (지연 공격 반영 후 평가) |
| `ON_ROUND_END`                    | `buff_container.on_round_end()`                                     |
| `ON_ENEMY_MOVE`                   | `buff_container.on_enemy_move()` (자발적/강제 이동 모두)                  |
| `ALLY_DAMAGED`                    | `buff_container.on_character_damaged()` (같은 열·자신 포함)              |
| `ALLY_IN_RANGE_DAMAGED`           | `buff_container.on_ally_in_range_damaged()` (사거리 내·자신 포함)         |
| `ALLY_IN_RANGE_ATTACKED`          | `buff_container.on_ally_in_range_attacked()` (사거리 내·자신 포함)        |

`ON_ENEMY_POST_ACTION_RESOLVED`는 `ON_ENEMY_POST_ACTION`과 스프레드시트 트리거
값("적 후행 시")이 같지만, `damaged_this_round`가 확정된 뒤에 평가돼야 하는
패시브 효과(조건이 `Condition.requires_round_resolved = True`이거나 — 예:
`HolderWasAttackedCondition` — 효과 자체가
`SkillEffectBase.requires_round_resolved = True`인 경우)를 위해
`PassiveSkillWrapperBuff.timing`이 자동으로 골라준다 — 버프 시트에 직접
등록하는 값이 아니다. 한 패시브 안에서 효과마다 갈릴 수 있으며, 그때는
`create()`가 `"effects"`/`"effects_resolved"` 인스턴스로 나눠 등록한다.

### 버프 이벤트 vs 대상 오버라이드

- **`BuffEvent.apply()`**: `CommandPartCalculator`를 받아 대미지/힐 수치를 변경하는 계산 시점 훅.
- **`BuffBase.get_target_override()`**: `None` 반환이 기본값. `None`이 아니면
  도발 리다이렉트 대상이 된다 (도발 등).

대상 교체가 필요한 버프는 `get_target_override()`를 오버라이드하고,
`ON_ACTION` 타이밍을 유지하면 버프 횟수 차감(`deduct_count`)이 자동으로
동작한다.

전개(`expand_character_command()`)는 커맨드에 적힌 대상 그대로 펼치고,
실제 치환은 `CommandPartCalculator`가 맡는다:

1. `taunt_redirect.assign_taunt_redirects()`가 한 캐릭터가 이번에 선언한
   **공격 인스턴스 전체**를 한 배치로 보고, 도발자마다 인스턴스를 하나씩
   무작위로 배정해 각 계산기의 `precomputed_taunt_redirects`에 채운다 —
   그래서 도발은 그 캐릭터의 공격을 전부가 아니라 **1개만** 끌어온다.
   이미 도발자를 직접 겨냥한 인스턴스는 재추첨 풀에서 빠지고, 풀이 먼저
   바닥나면 남은 도발자는 이번 라운드에 유도하지 못한다.
2. `CommandPartCalculator._prepare_redirects()`가 그 결과(+ 대리 수령
   `get_sacrifice_override()`)를 대미지 `target_id`에 반영하고 `redirect_map`에
   기록하며, 같은 커맨드의 `buff_add` 부가 효과도 `_redirect_applied_to()`로
   함께 옮긴다(이동은 옮기지 않는다 — 목적지가 원래 대상 기준으로 검증된다).

`ignores_taunt` 대미지(열 광역기 등)는 1단계의 배치 대상에서 빠진다.

### 지속 시간

- `remaining_turns`: 라운드 종료 시 차감
- `remaining_count`: 공격 또는 피격 시 차감 (`BuffCountDeductCondition`).
  횟수를 다 쓴 버프는 그 파트(`CommandPartCalculator`)의 처리가 끝날 때 걷는다
  (`_remove_count_finished_buffs()`) — 바로 걷으면 같은 타격을 이루는 뒤
  effect(돌진의 경로 광역 등)가 그 버프의 배율을 못 받는다. 다음 파트부터는
  없다(`[스킬 - 공격]`의 공격은 받지 않는다).
- `round_start_conversion()`이 버프 id를 돌려주는 버프는 라운드 시작 때 걷히고
  같은 부여자의 그 버프로 바뀐다(`BuffContainer.on_round_start()`, "라운드 시작"
  이벤트보다 먼저). 라운드 종료 차감이 그 전에 돌므로 바뀌기 전 버프의
  지속시간은 2턴 이상이어야 한다.
- 둘 다 `None`이면 패시브 (영구)
- 적층 버프는 스택이 0이 되는 순간에도 제거된다
  (`CommandPartCalculator._process_buff_remove()`). 스택 0짜리 인스턴스를
  남기면 `TargetHasDebuffCondition`·`reference_buff_id` 조회가 여전히
  "보유 중"으로 답해 수치가 0인데도 효과가 붙고, 필드 요약에도
  `[버프] (N턴/0스택)`이 뜬다. 답글에 찍을 "최종 스택"은 제거 전에
  `BuffRemoveCalculateData.remaining_stack`으로 빼 둔 값을 쓴다.
- 스택 차감은 기본적으로 같은 effect의 대미지보다 **먼저** 일어난다
  (`ValueSourceType.CONSUMED_BUFF_STACK`이 차감량을 읽어야 하므로).
  `BuffRemoveData.after_damage=True`인 항목만 대미지 뒤로 미뤄, 스택을
  터뜨리는 그 일격 자신이 아직 그 버프가 걸린 상태를 보고 계산되게 한다
  (`SkillEffectDamageByDebuffStackTier`의 최대 스택 분기). 둘은 함께 쓸 수
  없다 — 미룬 차감은 대미지 계산 시점에 `result_value`가 아직 없다.

**"지난 라운드에 X였으면 이번 라운드 동안 버프"는 라운드 종료가 아니라
라운드 시작 트리거로 표현한다.** `on_round_end()`는 `ON_ROUND_END` 이벤트를
돌린 **직후** 같은 호출에서 전체 턴을 차감하므로, 거기서 부여한 버프는 그
자리에서 1턴을 잃는다. 지속시간을 1 크게 적어 보정할 수는 있지만, 그러면
시트 값과 스킬 설명이 한 턴씩 어긋나 읽는 쪽이 매번 이 규칙을 알아야 한다.
대신
`BattlefieldContext.prev_damaged_this_round`(`on_start_round()`이 지우기 전에
떠 두는 직전 라운드 스냅샷)를 읽는 조건
(`OtherAllyInRangeWasAttackedLastRoundCondition` 등) + `라운드 시작` 트리거로
쓰면 지속시간을 설명 그대로 적을 수 있고 어느 모드에서나 같게 동작한다.

**차감 규칙은 모든 모드가 같다.** `on_round_end()`는 부여 시점을 보지 않고
필드의 모든 버프를 똑같이 1턴 깎는다 — 대련/결투/상시전투도 예외가 없다.
대련이 본 전투 규칙에 익숙해지는 자리이기도 하므로, 같은 데이터가 모드마다
다르게 보이지 않는 쪽을 택했다.

그 대신 선공/후공 2페이즈 구조에서는 양 팀이 한 라운드 안에서 각자 한 번씩
행동하므로, **라운드의 마지막 차례에 상대에게 건 1턴짜리 효과는 상대가 그
상태로 행동할 기회를 얻지 못한 채 사라진다.** 상대의 행동에 걸리는 것이
목적인 효과(취약·약화 등)는 데이터 쪽에서 2턴 이상으로 적어 해결한다.
1턴으로 남겨 두는 것은 본 전투 쓰임이 주가 되는 효과(도발 등)나, 그 라운드
안에서 값을 다 하는 효과뿐이다.

### 제3자 반응형 트리거와 공용 헬퍼

자신이 공격자/피격자가 아니어도 발동하는 반응형 타이밍(`ALLY_DAMAGED`,
`ALLY_IN_RANGE_DAMAGED`, `ALLY_IN_RANGE_ATTACKED`, `ON_ENEMY_MOVE`)은
`BuffContainer.on_*()`에서 처리한다. "같은 열" 기준과 "사거리 내" 기준은
범위 판정 함수만 다른 같은 패턴이므로, 새 반응형 타이밍을 추가할 때는
`BuffContainer._collect_reactive_event_pairs()`(timing 필터 + 진영 확인 +
범위 predicate)와 `_apply_reactive_events()`를 재사용한다.

같은 이유로 `conditions.py`의 "같은 열/사거리 내 × 자신 포함/제외" 조합
Condition들은 `_characters_in_holder_scope()` 헬퍼로 캐릭터 순회·필터링을
공유한다. 새 범위 기반 Condition을 추가할 때는 이 헬퍼에 predicate만
넘기는 방식을 우선 검토한다.

**광역기에서 공격 쪽 이벤트는 대상마다 따로 판정한다.** ON_ATTACK 디스패치는
공격자당 한 번이라, 예전에는 첫 대상 하나로 조건(이동 여부·거리·연타 등)을
판정해 그 결과가 전원에게 붙었다. `BuffEvent.supports_target_scope`인 이벤트는
`CommandPartCalculator._dispatch_event()`가 대상별로 판정하고, 그 동안
`event_target_scope`를 세워 둔다 — 이벤트의 `apply()`는
`calculator.in_event_scope()`로 그 대상의 항목만 건드린다. 공격력 증가는
`scoped_atk_bonuses`, 굴림 최대치는 `max_roll_pairs`로 (공격자, 대상) 단위에
얹는다. 대상에 따라 결과가 갈릴 수 있는 공격 쪽 이벤트를 새로 만들면 이 표시를
켜고 범위를 지킨다. 지속 횟수 차감은 여전히 한 번이다.

이 훅들은 대미지 항목이 아니라 **"한 번의 타격"당 한 번** 발동한다
(`CommandPartCalculator._reactive_hooks_fired`, ON_ATTACK/ON_HIT와 같은 기준).
effect를 여러 개 써서 같은 대상을 때리는 스킬에서 반격·추가 대미지가 구성요소
수만큼 붙지 않게 하기 위함이다. 묶는 단위는 (공격자, 대상) 쌍이라, 한 effect가
아군 여럿을 동시에 때리는 광역기는 피격자마다 정상 발동한다.

`BuffEvent.is_pure_damage_modifier = True`(수치만 바꾸고 부수효과가 없는
이벤트)는 두 경로에서 따로 재실행된다. 둘 다 "부수효과 이벤트는 한 번만,
배율은 빠짐없이"라는 같은 규칙의 구현이므로, 새 이벤트를 만들 때 이 플래그를
정확히 세워야 한다:

- `CommandPartCalculator._apply_pure_modifier_events()`: ON_ATTACK/ON_HIT
  디스패치는 커맨드당 공격자/대상별 1회지만(반격·반사·지속 횟수 차감이
  effect마다 중복되면 안 되므로), 수치 수정자는 effect마다 다시 얹어야 한다
  — 안 그러면 두 번째 이후 effect의 대미지(돌진 스킬의 경로 광역 등)만
  조용히 배율을 못 받는다. 중복은 `(effect_seq_number, 보유자)`로 막는다.
- `reactive_damage.apply_pure_damage_modifiers_to()`: 반격/추가 대미지처럼
  버프가 나중에 끼워 넣는 대미지 항목에 양쪽 배율을 반영한다.

"버프_패시브"로 가져온 수정자는 패시브 래퍼(`PassiveSkillWrapperEvent`)가 이
플래그를 안쪽 이벤트에서 그대로 따른다.

"ATK 굴림/스택 수 × 계수%" 형태의 대미지 항목(반격, 스택 비례 대미지 등)을
새로 만들 때는 `damage_factory.make_coefficient_damage_calc()`를 쓰고,
그 항목에도 배율이 붙어야 하면 `apply_pure_damage_modifiers_to()`로 감싼다.
FIXED 값이나 커스텀 `roll_display`가 필요한 대미지(`BuffDamageOverTime`,
`BuffReflect`)는 형태가 달라 이 팩토리 대상이 아니다.

### "고정" 대미지의 범위

**스킬/버프 설명에 "고정"이라고 적은 대미지는 주는/받는 대미지 버프의
배율을 받지 않는다.** 값 소스가 `FIXED`면 자동으로 그렇게 되고, 계수는
살린 채 배율만 떼야 하는 항목(스택 수 × 계수 등)은
`BaseValueIndicator.ignores_value_modifiers`를 켠다
(`make_coefficient_damage_calc(ignores_value_modifiers=True)`). 한쪽만
빠뜨리면 같은 설명을 읽은 플레이어가 버프 하나로 수치가 달라지는 것을
설명할 수 없다.

제외 대상은 버프뿐이다 — 부활 페널티·대리 수령 경감·키워드 보정처럼
`applies_to_fixed=True`인 게임 메커니즘은 고정 대미지에도 그대로 걸린다.

---

## 스킬 시스템

### 데이터 흐름

스프레드시트 "스킬_캐릭터"/"스킬_에너미" 시트(컬럼 스키마는
[SPREADSHEET_SCHEMA.md](SPREADSHEET_SCHEMA.md#스킬_캐릭터--스킬_에너미-시트)
참고) → `SkillData.from_dict()` → `to_skill_instance()` → `Skill(target_rule, data)`.

### SkillTargetRule

| 구현체                           | 설명                                          | `ignores_input_targets` |
|-------------------------------|---------------------------------------------|--------------------------|
| `SkillTargetRuleSelf`         | 시전자 자신 고정                                    | `True`                   |
| `SkillTargetRuleNamed`        | 이름 지정 대상 (시전자 사거리 제한 적용)                     | `False`                  |
| `SkillTargetRuleNamedExcludingSelf` | `SkillTargetRuleNamed`와 동일하되 시전자 자신을 지정하면 검증 실패 | `False`             |
| `SkillTargetRuleNamedWithColumn` | 캐릭터 1명 + 그 캐릭터에 인접한 열 1개(생략 가능) 동시 지정      | `False`                  |
| `SkillTargetRuleColumn`       | 열(column) 기준 광역, 항상 시전자의 `foe_faction`(적 진영)  | `False`                  |
| `SkillTargetRuleAllyColumn`   | 열 기준 광역, 항상 시전자와 같은 진영(아군)                  | `False`                  |
| `SkillTargetRuleDistinctColumns` | 서로 다른 열을 정확히 `target_count`개 지정하는 적 진영 열 광역 | `False`                  |
| `SkillTargetRuleColumnRange`  | 열 1개 지정 → ±`target_count`열 광역(1 → 3열, 2 → 5열), 항상 시전자의 `foe_faction`(적 진영) | `False`                  |
| `SkillTargetRuleAllAllies`    | 입력 무시, 시전자와 같은 진영 전원(시전자 자신 제외)              | `True`                   |
| `SkillTargetRuleSummon`       | 열 1개 + 필드에 없는 캐릭터 1명. 대상 목록은 비고, `SkillEffectSummon`이 입력을 그대로 읽는다 | `False`                  |

`ignores_input_targets`는 커맨드에 적힌 대상 입력을 규칙이 무시하는지만
뜻한다 — `keyword_config_error()`가 "대상 추가" 모드를 걸러내는 데만 쓰고,
도발 리다이렉트 여부와는 무관하다(그쪽은 `ignores_taunt`가 정한다).
`SkillTargetRuleColumn`/`SkillTargetRuleAllyColumn`/`SkillTargetRuleColumnRange`는 입력이 열 번호일 뿐 대상
진영은 입력값과 무관하게 규칙이 고정한다는 점에 주의(`SkillTargetRuleColumnRange`는
`target_count_is_area`라 `target_count`를 대상 수가 아니라 범위로 읽고, 입력은 열
1개로 고정되며 "대상 추가" 모드도 거부한다) — 반대로 **기본 공격
(`ActionType.ATTACK`)은 이 규칙 자체를 타지 않는 별도의 하드코딩된 분기**라서
진영 검증이 전혀 없다. 즉 `공격/[아군 이름]`처럼 입력하면 사거리 검증만
통과하면 실제로 아군에게도 대미지가 들어간다(`command_expanders.py`의
`ActionType.ATTACK` 분기, `command_processors.py`의 사전 검증 항목 어디에도
진영 확인이 없음).

`SkillTargetRuleColumnRange`의 사거리는 **지정한 중심 열 하나**로만 본다
(`command_processors._area_center_column()`). 그 열이 사거리 안이면 범위로
넓어진 나머지 열의 대상은 사거리와 무관하게 맞는다 — 대상마다 재면 넓은
범위가 사거리 큰 시전자 전용이 된다. 에너미의 POST 재검증
(`_drop_targets_out_of_range()`)도 같은 기준이라, 아군이 시전자를 밀어 중심
열이 사거리 밖이 되면 범위 전체가 빗나간다.

`SkillTargetRuleAllyColumn`과 `SkillTargetRuleDistinctColumns`는 **지정한 열마다**
사거리를 본다(`SkillTargetRule.range_checked_per_column`,
`command_processors._range_checked_column_inputs()`). 아군 열 스킬은 버프·회복만
주는 경우가 많고, 구역 디버프는 빈 열에도 걸리므로 대미지 대상 사거리 검증에
걸리지 않는 열이 있다. 따로 보지 않으면 "사거리 내에서 열을 지정한다"는 설명과
달리 전장 어디에나 걸 수 있다. 같은 커맨드 앞 파트의 이동은 반영한다.

### SkillEffect

`SkillEffectBase.expand(context, holder, targets, raw_targets=()) → (move_list, damage_list, heal_list, buff_add_list, buff_remove_list)`

`target_override`가 설정돼 있으면 `expand()`가 대상을 자동 치환하고 실제
구현은 `_expand()`(서브클래스가 오버라이드)에만 위임한다.

스킬 하나에 effect 최대 3개까지 정의 가능 (`effect_0`, `effect_1`, `effect_2` 컬럼).
패시브 스킬(`PassiveSkillData.effects`)도 같은 `SkillEffectBase` 구현체를
재사용하며, 최대 `MAX_PASSIVE_EFFECT_COUNT`(3)개까지 정의 가능하다.

### 에너미 스킬 예고 블라인드 (`SkillData.revealed`)

본 전투(`RoundPhaseType.ENEMY_PRE_ACTION`이 있는 경로)에서 에너미가
스킬을 선언하면 답글에 `↳ {description}` 형태로 효과를 미리 예고한다
(`bot/battle_reply_text.py`의 `format_battle_reply(..., show_skill_preview=True)`).
아직 한 번도 선언된 적 없는 스킬(`SkillData.revealed == False`, "스킬_에너미"
시트 `is_revealed` 컬럼)은 설명 대신 `[효과 미확인]`으로 블라인드 처리된다.

선언 시점에는 그 값 그대로(블라인드면 블라인드로) 답글을 만들고, 그 *다음에*
`bot/load_data.py`의 `reveal_declared_enemy_skills()`가 이번에 선언된 스킬을
공개 상태로 전환한다 — `BattlefieldContext.mark_skill_revealed()`로 같은
전투 세션의 `skill_dict`를 즉시 갱신하고, "스킬_에너미" 시트에도 write-back해
다음 전투부터도 공개 상태가 유지되게 한다. 즉 이번 선언 자체는 블라인드로
예고되고, 같은 스킬의 다음 선언부터 설명이 노출된다. 공개 여부는 에너미별이
아니라 스킬 id 단위 전역 상태다(스킬 데이터 자체가 에너미별이 아니라 id로
공유되므로).

예고 줄은 같은 라운드에 같은 스킬당 한 번만 붙는다
(`BattlefieldContext.previewed_skill_ids`, `on_start_round()`에서 비운다). 한
에너미가 같은 스킬을 여러 번 쓰거나 여러 에너미가 같은 스킬을 쓰면 설명이
답글마다 반복돼 읽기 어렵기 때문이다. 헤더는 무엇을 선언했는지 보여야 하므로
매번 남는다.

대련/결투/상시전투(`PracticeRoundManager`)는 페이즈 구조가 달라 이 기능
대상이 아니다.

---

## 패시브 스킬 시스템

일반 버프(`BuffBase`, "버프" 시트)와는 별도로, "스킬_패시브"/"버프_패시브"
시트로 관리되는 패시브 스킬 파이프라인이 있다.

- **`PassiveSkillData`**(`passive_skill/models.py`): "스킬_패시브" 시트 한 행
  대응. `trigger`(`PassiveSkillTrigger`), `target_type`
  (`PassiveSkillTargetType`), `effects`(`SkillEffectBase` 재사용), 그리고
  선택적으로 `buff_mod_event`("버프_패시브" 시트에서 기존 `BuffBase` 구현체를
  가져와 만든 `BuffEvent` 인스턴스 — 버프 시트 없이 버프 이벤트 로직만
  재사용하는 경로)를 가진다.
- **`PassiveSkillWrapperBuff`**(`passive_skill.py`): `PassiveSkillData`를
  `BuffBase` 인터페이스로 감싸 `BuffContainer`에 그대로 등록한다.
  `buff_mod_event`와 `effects`는 서로 다른 `BuffApplyTiming`이 필요할 수 있어
  (전자는 실제 공격 처리 중이어야 하는 `ON_ACTION` 고정, 후자는 `trigger`가
  선언한 타이밍), `create()`가 역할별로 버프 인스턴스를 나눠 만들어 등록한다.
  역할은 `"buff_mod"` / `"effects"` / `"effects_resolved"` 세 가지이며, 뒤의
  둘은 `_indexed_effects_for_role()`이 효과별 `requires_round_resolved`를 보고
  가른다 — 한쪽 타이밍에 몰아넣으면 다른 쪽이 한 라운드씩 밀리기 때문이다
  (그 라운드의 피격을 경감할 버프는 `ON_ENEMY_POST_ACTION`에, 그 라운드의
  피격 결과를 읽는 효과는 `ON_ENEMY_POST_ACTION_RESOLVED`에 걸려야 한다).
  `buff_mod` 역할은 버프 클래스 자체가 반응형 타이밍(적 이동 시 등)이면
  `trigger`와 무관하게 그 타이밍으로 등록된다(`PassiveSkillData.buff_mod_timing`).
  그래서 한 패시브가 `trigger`로는 효과를, 버프 모디파이어로는 다른 사건을 받을
  수 있다("공격할 때 스택 + 적이 이동할 때 스택").
- **`PassiveSkillTargetType`**: `SELF`/`SAME_COLUMN_ALLIES`/
  `SELF_AND_SAME_COLUMN_ALLIES`/`SELF_AND_ADJACENT_COLUMN_ALLIES`/
  `ALL_ALLIES`/`ATTACKER_OR_TARGET`/`LOWEST_HP_ALLY`. `_resolve_targets()`가
  실제 대상 목록으로 변환한다.

아군 전체/열 범위에 **받는 대미지 경감**을 주는 패시브는 `buff_id`(버프
모디파이어) 경로로는 구현할 수 없다 — `_apply_buff_events()`는 피격 당사자에게
`applied_to`된 버프만 조회하는데 래퍼는 홀더에게만 등록되므로, 그 경로는
홀더 본인에게만 적용된다(`target_type`이 무시된다). 범위 경감은 `effect_N`으로
"버프" 시트의 실제 경감 버프를 매 라운드 대상들에게 부여하는 방식으로 만든다.

### 대상별 조건 (`target_condition_N`)

`condition_N`이 효과 전체를 켜고 끄는 것과 달리, `target_condition_N`은 이미
정해진 대상 목록에서 조건을 만족하지 않는 대상을 걸러낸다("체력 50% 이하인
아군에게만" 등). 조건 클래스는 그대로 재사용하며 `holder` 자리에 각 대상을
넣어 평가하므로, `SelfHpBelowCondition`이 "그 대상의 체력이 N% 미만"이 된다.
`SkillEffectBase.expand()`가 거르므로 스킬·패시브·필드 효과 어디에나 붙는다.

**조건에서 벗어났을 때 버프를 걷어야 하면 `SkillEffectConditionalBuff`를
쓴다.** `SkillEffectAddBuff` + `target_condition_N`은 부여만 하므로 조건을
벗어나도 지속시간이 끝날 때까지 남는다. 조건부 버프 효과만
`applies_target_condition_itself`를 켜서 필터를 끄고 전체 목록을 받는다 —
조건을 만족하지 못한 대상에게도 할 일(회수)이 있기 때문이다. 회수는 그
효과가 `given_by`로 건 인스턴스만 지운다.

---

## 필드 효과 (`FieldEffect`)

캐릭터가 아니라 **전장에** 걸리는 효과다. 본 전투에서만 쓴다
(`allow_field_effects`).

### 상시 효과와 일시 효과

`FieldEffect.remaining_turns`가 `None`이면 해제하기 전까지 유지되는 **상시
효과**, 값이 있으면 **일시 효과**다. 턴 수는 효과 행이 아니라 **거는 쪽**이
정한다(admin `[필드효과/이름/3]`, 스킬은 `SkillEffectAddFieldEffect`의
`value_N`) — 같은 효과를 admin은 상시로, 스킬은 몇 턴만 걸 수 있게 하기
위해서다.

- 차감은 버프와 같은 규칙이다. `on_finish_round()`가 버프의 라운드 종료
  처리 **뒤에** `FieldEffectContainer.tick_turns()`를 불러 1씩 줄이고, 0이
  되면 `remove()`로 걷는다 — 마지막 턴의 "라운드 종료" 트리거가 한 번
  발동한 뒤에 걷히고, 그 효과가 부여한 버프도 함께 회수된다. 걷힌 효과는
  `FIELD_EFFECT` 해제 엔트리로 라운드 종료 처리 결과에 실린다.
- 재부여: 상시로 걸려 있으면 무시(`None` 반환), 일시로 걸려 있으면 남은 턴을
  새 값으로 바꾸고 턴 수 없이 걸면 상시가 된다. 래퍼 버프는 다시 등록하지
  않는다.

### 데이터는 "스킬_패시브" 시트를 공유한다

필드 효과 전용 시트는 없다. 효과 본체는 `PassiveSkillData`를 그대로 쓰고,
**홀더를 보지 않는 필드 범위 `target_type`이 그 행을 캐릭터 패시브와
구분한다**(`PassiveSkillData.is_field_effect`).

| 값 | 대상 |
|---|---|
| `필드 아군 진영` | 아군 전원 |
| `필드 적군 진영` | 적군 전원 |
| `필드 전원` | 양 진영 전원 |
| `필드 사건 당사자` | 반응형 트리거에서 그 사건을 일으킨 캐릭터 |

앞의 셋은 **절대 진영** 기준이다 — 보스가 자기 진영을 강화하는 필드 효과는
`필드 적군 진영`이다. 반응형 트리거에서는 이 값이 "누구의 사건에 반응하는가"도
함께 정한다(`필드 사건 당사자`는 진영을 가리지 않는다).

### 수치 반영은 BuffContainer에 위임한다

필드 효과는 전장에 없는 **센티넬 홀더**(`__field__{id}`)로 래퍼 버프를
등록해 두고, 트리거가 오면 기존 패시브 파이프라인이 그대로 대상들에게 실제
버프를 부여한다. 계산 경로를 새로 만들지 않으므로 `buffed_stats`와
`_apply_buff_events()`는 필드 효과를 알지 못한다.

센티넬은 **효과마다 고유**하다 — 걷을 때 `given_by`로 자기가 부여한 버프만
정확히 회수하기 위해서다.

홀더가 전장에 없다는 사실이 세 곳에서 특별 취급을 요구한다:

- `resolve_passive_targets()`는 필드 범위를 `characters.get(holder)` **앞에서**
  처리한다. 뒤에 두면 홀더가 없어 대상이 하나도 안 잡힌다.
- `BuffContainer._collect_reactive_event_pairs()`는 홀더의 진영 대신 **사건
  당사자의 진영**(`subject_faction`)으로 가린다. `required_faction`은 훅마다
  의미가 달라(이동은 `foe_faction`, 피격은 당사자 진영) 쓸 수 없다.
- `CommandPartCalculator._is_live_damage_calc()`/`_is_live_heal_calc()`는
  센티넬 공격자를 통과시킨다(`_is_live_source()`). `characters` 조회만으로
  가리면 "이미 사망한 공격자"로 오인해 항목을 통째로 버린다. admin이 부여자
  없이 건 버프의 부여자(`ADMIN_ID`, "시스템")도 같은 이유로 통과시킨다.

### 효과에 쓸 수 있는 것

`SkillEffectBase.requires_holder_character`가 `False`인 효과만 쓸 수 있다.
기본값은 `True`(시전자 필요)이므로, 새 효과를 만들 때 표시를 빠뜨리면 필드
효과에서 거부될 뿐 조용히 깨지지는 않는다.

| 효과 | 쓰임 |
|---|---|
| `SkillEffectAddBuff` / `SkillEffectConditionalBuff` | 범위에 버프/디버프 부여 |
| `SkillEffectFieldDamage` | 시전자 없는 고정 대미지 (물리 고정, 공격력 계수 미지원). `value_source_N`을 `참조 버프의 현재 스택 수`로 두면 대상이 가진 `reference_buff_id_N` 스택 × `value_N` |
| `SkillEffectFieldStatOffset` | 공격력·사거리·턴당 코스트 증감 |
| `SkillEffectRevivalCountFloor` | 부활 `value_N`회 상태처럼 취급(받는 대미지·턴당 코스트만) |
| `SkillEffectAddFieldEffect` / `SkillEffectRemoveFieldEffect` | 다른 필드 효과 부여·해제 |
| `SkillEffectExtraStackBonus` / `SkillEffectNonStackerDamageBonus` | 적층형 버프/디버프를 부여할 때마다 `value_N`스택 추가 / 적층형을 쓰지 않는 캐릭터는 대미지 `value_N`% 증가 |
| `SkillEffectSuppressPassives` | 범위 안 캐릭터의 패시브 스킬 발동을 막음(`PassiveSkillWrapperEvent.is_applied()`·도발 무시 표시). 이미 부여된 버프는 남는다 |

**스탯 증감은 `CombatStats.__getitem__`에 직접 얹는다.** 버프(`BuffedStats`)로는
안 되는데, `BuffedStats`는 `CommandPartCalculator` 안에서만 살기 때문에 사거리
검증·범위 조건·필드 시트 표시처럼 `CombatStats`를 직접 읽는 지점에 반영되지
않기 때문이다. 최대 체력은 지원하지 않는다. 이런 "걸려 있는 동안 유지되는
상태" 효과는 `is_standing_state = True`를 켜고 `apply_standing_state()`로
얹고 되돌리며, 같은 훅을 [부적](#부적-charmauracontainer)도 쓴다.

### 위치·이동을 보는 필드 대미지

"특정 열에 있는 캐릭터"나 "이번 라운드에 이동한/하지 않은 캐릭터"만 때리는
효과는 `SkillEffectFieldDamage`에 `target_condition_N`을 붙여 만든다
(`HolderInEdgeColumnsCondition`, `HolderDidNotMoveThisTurnCondition`,
`HolderDeclaredMoveThisTurnCondition`). "이동했다"와 "이동을 선언했다"는
다르다 — 앞은 밀어내기·끌어오기로 옮겨진 것도 세고(`moved_this_round`), 뒤는
자기 커맨드로 움직인 것만 센다(`move_declared_this_round`). 둘을 가르는 것은
`MoveData.is_forced`다: 이동 커맨드와 자기 자신을 옮기는 스킬 효과(돌진 등)는
False, 남을 옮기는 효과와 admin 강제 이동은 True. 패시브·버프가 옮긴 이동은
`is_forced`와 무관하게 선언으로 세지 않는다
(`CommandPartCalculator._is_declared_move()`).

### 부여·제거 경로 둘

- **admin**: `[필드효과/이름(/턴수)]` / `[필드효과해제/이름]`. 디스패치에서 해제를
  먼저 본다 — "필드효과해제"가 "필드효과" 패턴에도 걸리기 때문이다.
- **스킬**: `SkillEffectAddFieldEffect`/`SkillEffectRemoveFieldEffect` +
  `field_effect_id_N`. `expand()`의 5-튜플에 자리가 없어
  `get_field_effect_ops()`로 따로 받는다(디버프 일괄 제거와 같은 방식).

부적은 필드 효과가 아니다 — 소지자를 기준으로 범위가 정해지므로 아래
[부적](#부적-charmauracontainer)이 따로 다룬다.

### 등록 시점과 영속화

전투 도중 참전한 캐릭터는 `add_character()` 말미의
`FieldEffectContainer.apply_to_newcomer()`로 즉시 받는다 — 진영 판정은 정규
경로와 같은 `resolve_passive_targets()`를 거친다.

영속화는 "필드" 시트에 컬럼을 늘리지 않고 `meta_json`에 싣는다(일시 효과의
남은 턴 포함 — 페이즈 전환마다 메타를 다시 쓰므로 라운드 종료 차감도 따라
간다). 복원은
캐릭터 배치 뒤·`on_battle_start()` 전이어야 한다 — "전투 시작" 트리거가 그
호출에서 발동해야 하므로.

### 표시

필드 효과는 센티넬 홀더에 붙어 있어 **캐릭터별 버프 목록에는 잡히지
않는다** — 따로 보여주지 않으면 어디에도 드러나지 않는다.

표시 라벨은 `FieldEffect.display_label()`이 만드는 `이름[출처]`로 통일하고,
일시 효과는 뒤에 ` (N턴)`을 붙인다. 시트 칸과 필드 텍스트는
`as_display_list()`로 상시 효과를 먼저, 일시 효과를 뒤에 묶어 보여준다.
대괄호 안은 출처를 특정할 수 있으면 그 이름, 아니면 출처
종류(`시스템`/`스킬`)다 — 누가 걸었는지가 종류보다 쓸모 있다.
admin을 "시스템"이라 적는 것은 게임 안에서 admin의 행동을 부르는 기존
이름(`commands/admin.py`의 `ADMIN_ID`)과 맞추기 위해서다.

나가는 곳은 셋이다.

- **공개 "필드" 시트**의 필드 효과 칸(`_FIELD_EFFECT_CELL`): 한 행짜리라
  줄을 나누면 두 번째부터 잘리므로 가운뎃점으로 이어 한 줄에 담고, 설명은
  버프 칸과 같이 셀 메모에 넣는다. 걸린 게 없으면 `없음` — 빈 칸으로 두면
  아직 렌더링되지 않은 것과 구분되지 않는다.
- **필드 텍스트**(`_format_field_effect_summary()`): 버프 요약보다 앞에 두고
  효과마다 한 줄씩, 설명을 아래에 붙인다.
- **답글 결과 줄**: `BattleLogEntryKind.FIELD_EFFECT`. 대상이 캐릭터가
  아니므로 "이름 | 결과"가 아니라 "필드 효과 **「이름」** 적용/해제"로
  나가고, 적용이면 설명을 ` ↳` 줄로 붙인다. 일시 효과면 엔트리 `result`
  끝에 ` (N턴)`이 붙어 "적용 (3턴)"으로 나간다. admin의 `[필드효과]` 답글도
  같은 모양이다.

**"필드" 시트의 행 좌표는 `_HEADER_ROW`와 `CHARM_ROW_COUNT`에서
파생된다.** 시트 위쪽에 행이 늘고 줄면 `_HEADER_ROW`를, 아군 헤더 아래 부적
행 수를 바꾸면 `CHARM_ROW_COUNT`를 맞추면 진영 격자와 선언 내용 병합 범위가
함께 따라온다. 이미지 캡처 범위(`field_sheet_image._EXPORT_RANGE`)도 같은
상수에서 끝 행을 가져오므로 따로 고칠 필요가 없다 — 예전에는 리터럴이라
위쪽에 행이 늘면 아래가 조용히 잘렸다.

---

## 소환 (`SkillEffectSummon`)

열 1개와 필드에 없는 에너미 1명을 받아(`SkillTargetRuleSummon`) 그 열에
시전자의 진영으로 배치한다. 배치 자체는 `add_character()`를 그대로 타므로
열당 인원·`span`·필드 효과·부적 처리가 도중 참전과 같다.

- **명단은 봇 계층이 넘긴다.** 전장은 "에너미" 시트를 모르므로
  `BattlefieldContext.summon_roster_source`(시트 명단을 돌려주는 함수)로
  받는다. 명단은 멘션마다 다시 읽히므로 값이 아니라 함수다. "캐릭터" 시트
  행은 `CombatCharacterDataFromSpreadsheet.is_enemy`로 걸러 대상에서 뺀다.
  명단을 넘기지 않는 전장(대련 계열)에서는 "찾을 수 없음"이 된다.
- **처리 시점은 이동과 같다.** `get_summon_list()`가 `expand()` 옆에서 요청을
  만들고(필드 효과 요청과 같은 방식), 계산기는 `_process_move()`와 같은
  자리에서 `_process_summon()`을 부른다 — 에너미 스킬이면 행동 선언(PRE)
  때 나타나 같은 PRE에 바로 선언할 수 있고, POST 재전개에서는
  `create_new_except_move()`가 이동과 함께 뺀다.
- **코스트는 가득 찬 채 들어온다**(`refill_cost_for_round()`). 배치 뒤에
  채우므로 필드 효과의 턴당 코스트 증감도 반영된다.
- **소환물은 최대 체력으로 들어온다.** 매번 새 개체를 들이는 것이라 시트
  체력을 보지 않는다 — 쓰러져 시트 체력이 0으로 남은 소환물도 다시 부를
  수 있어야 한다. 대신 `write_back_changed_hp()`가 `SUMMON` 엔트리도 체력
  변동으로 보고 시트를 되돌린다. 안 그러면 재기동 복원이 그 소환물을
  사망으로 보고 뺀다.
- **검증은 선언 시점에 전부 한다**(`check_summon()`). 이미 필드에 있음,
  명단에 없음, 전장 경계, 열 정원 중 하나라도 걸리면 커맨드 전체를
  거부해 코스트가 소모되지 않는다. 사거리는 보지 않는다(열 광역 규칙과
  같다). `apply_timing`을 적 공격 정산으로 둔 소환은 그 사이 열이 찰 수
  있어, 처리 시점의 실패는 그 소환만 빼고 답글에 "소환 실패"로 남긴다.

## 적층형 사용 여부별 보정 (`SkillEffectExtraStackBonus` / `SkillEffectNonStackerDamageBonus`)

적층형 버프/디버프를 쓰는 캐릭터는 스택을 더 얻고, 전혀 쓰지 않는 캐릭터는
대미지를 더 얻게 하는 보정이다. 걸려 있는 동안 유지되는 상태
(`is_standing_state`)라 필드 효과·부적에 쓰고, 값은 `CombatStats`에 얹는다 —
트리거형 버프로 두면 도중에 건 필드 효과가 다음 트리거까지 빈다.

- **스택은 부여 경로를 가리지 않는다.** `BuffContainer.add()`가 부여자의
  보정을 읽어 `stack_value`에 더한다. 스킬·패시브·아이템이 모두 여기를 지나므로
  한 곳에서 처리한다. 전개 시점에 얹으면 패시브가 쌓는 스택이 빠진다.
- **대미지는 캐릭터 단위로 판정한다**(`BattlefieldContext.uses_stacking_buffs()`).
  스킬·패시브의 효과가 부여하거나 참조하는 버프 중 `max_stack`이 있는 것이
  하나라도 있으면 적층형을 쓰는 캐릭터다. 버프의 `reference_buff_id`와 패시브
  버프 이벤트의 참조 버프까지 따라간다 — 스택을 직접 부여하지 않고 읽기만 하는
  지속 대미지도 적층형 운용이기 때문이다. 판정은 대미지를 계산할 때마다 하므로
  `[스테이터스 갱신]`으로 스킬이 바뀌어도 따라간다.
- 대미지 보정은 기본 공격과 스킬에 계산기 생성 시점
  (`command_calculator._apply_non_stacker_damage_bonus()`)에 얹는다. 아이템과
  반격 같은 파생 대미지는 받지 않고, 배율이라 "고정" 대미지에도 붙지 않는다.
- 예전 이름(`SkillEffectStackSkillBonus`/`SkillEffectPlainSkillDamageBonus`)은
  시트 전환용 별칭으로 남아 있다. 시트의 `effect_N`을 새 이름으로 바꾼 뒤 지운다.

## 부적 (`CharmAuraContainer`)

"아이템" 시트에서 `item_type`이 `부적`인 항목은 **매 라운드 시작 때 전장에
있는 소지자를 기준으로, 그 아이템의 `range` 안에 있는 같은 진영 캐릭터(소지자
포함)**에게 `passive_skill_id`("스킬_패시브" 시트)의 효과를 1턴짜리 버프
(`CharmBuff`, 버프 칸 표시는 부적 이름만)로 건다. 사거리는 소지자의 공격 사거리가
아니라 아이템의 값이다. 본 전투에서만 발동한다(`allow_charms`).

- **범위는 라운드 시작 시점의 위치로 정한다**(`on_start_round()`의
  `grant_round_buffs()`, 코스트 회복보다 먼저). 예전처럼 위치를 따라 범위를
  바꾸면, 라운드 시작에 정해지는 턴당 코스트와 라운드 후반(적 후행·라운드
  종료)에 정산되는 받는 대미지가 서로 다른 범위를 보게 된다 — 부활 하한
  부적이면 코스트 보너스는 못 받았는데 받는 대미지 증가만 떠안는 캐릭터가
  생긴다. 그래서 라운드 도중 이동·참전·소지자 퇴장은 그 라운드의 버프를
  바꾸지 않고, 다음 라운드 시작부터 반영된다. 버프는 다른 1턴 버프처럼
  라운드 종료 차감에서 빠진다.
- **효과는 상시 상태(`is_standing_state`)만 쓴다.** 버프가 컨테이너에 새로
  들어올 때(`BuffBase.on_added()`) CombatStats에 얹고, 어떤 경로로든 빠질 때
  (`on_removed()` — 만료·제거·대상 퇴장·`clear()`) 되돌린다. 버프 부여 같은
  트리거형 효과는 받지 않으므로 패시브 행의 `trigger`/`target_type`은 읽지
  않는다. 어긋난 설정은 `charm_config_error()`가 `[전투개시]` 시점에 admin
  DM으로 알린다.
- `CharmBuff`는 "버프" 시트에 행이 없다. 버프/디버프 집계에 잡히지 않도록
  `NEUTRAL`이고, 재기동 스냅샷에는 `id` 대신 `{"charm": 아이템 id}`로
  남는다(`build_field_buffs()`). 복원(`CharmAuraContainer.restore_buff()`)은
  위치로 다시 계산하지 않는다 — 그 라운드 시작 때 정한 범위를 이어받아야
  하기 때문이다.
- 겹치는 부적(소지자 둘이 같은 부적)은 효과마다 따로 얹히되, 부활 하한처럼
  `max`로 읽는 값은 중복되지 않는다.
- **공개 "필드" 시트에는 부적 하나당 행 하나**(아군 열 번호 헤더 바로 아래
  `CHARM_ROW_COUNT`행)로 보인다. 소지자 열 ± 사거리를 병합해 `부적[소지자]`를
  적고 효과는 메모에 넣는다. 병합은 소지자의 현재 위치 기준(다음 라운드에
  적용될 범위)이라 소지자가 움직이면 따라가야 하므로, 이 병합만은 렌더링마다
  풀고 다시 건다. 행 수는 템플릿과 코드 상수를 함께 맞추는 고정 슬롯이다 —
  전투 중 행을 넣고 빼면 그 아래 아군 블록과 이미지 범위가 함께 흔들리기
  때문이다. 슬롯보다 많은 부적이 배치되면 넘친 것은 시트에서만 빠지고
  `[전투개시]` 때 admin DM으로 알린다.

---

## 합동 스킬

짝이 된 아군이 **같은 라운드에** 함께 선언해야 한 번 발동하는 스킬이다
(`battle/core/joint_skill.py`). 본 전투 전용(`allow_joint_skills`)이고, 스킬마다
전투당 한 번(`BattlefieldContext.joint_used`)만 쓸 수 있다.

- **짝은 스킬 행이 정한다.** "스킬_캐릭터"의 `paired_character_0/1`. 표준 파티의
  모든 쌍마다 다른 스킬이 있어, 캐릭터 행에 두면 한 쌍을 두 행에 나눠 적게 되고
  한쪽만 고치면 어긋난다. 이름 비교(`same_character_name()`)는 끝의
  `(테스트)`를 떼고 하므로 bot_test 행도 같은 스킬 행을 쓴다.
- **스킬 슬롯에 넣지 않는다.** 배치 시점에 `_build_joint_skills()`가 짝으로 적힌
  아군의 `skills`에 덧붙인다. 그래서 파서·코스트·검증의 "보유 스킬" 경로를 그대로
  탄다. 해금(`is_joint_unlocked`)되지 않은 스킬도 붙여 두고 선언 시점에 거부한다.
- **먼저 선언한 쪽은 코스트만 낸다.** 전개(`expand_character_command()`)가 빈
  파트를 만들고, 처리가 끝난 뒤 `_commit_joint_declarations()`가
  `joint_pending`에 대기를 등록한다. 전개는 검증 중에도 돌므로 상태는 처리가
  끝난 뒤에만 바꾼다.
- **짝이 선언하면 먼저 선언한 쪽이 시전자다.** 전개가 홀더를 대기의 선언자로
  바꾸고 그 사람의 대상 규칙·대상으로 펼친다. 버프 부여자·위치·공격력 계수가 모두
  그 사람 기준이다. `합동 공격 굴림 합`(`JOINT_ATK_ROLL_SUM`) 값 소스에는 전개가
  짝 id(`joint_partner_ids`)를 채워, 계산 시점에 짝의 굴림을 더한다. 짝의
  공격력에는 공격력 버프가 얹히지 않는다 — `BuffAtk`은 행동하는 홀더에게만
  얹힌다.
- **사거리는 짝이 합류하는 선언에서만, 두 사람 모두 기준으로 본다.** 먼저 선언한
  뒤에도 두 사람 다 같은 라운드 안에서 움직일 수 있어 효과가 나가는 시점의 위치만
  의미가 있다. `try_expansion_if_valid()`의 검증 루프가 `check_joint_range()`로
  본다. 합동 스킬 파트는 시전자 한 명 기준의 사거리 검증(착지 열·돌진·열 지정·
  대미지 대상)을 타지 않는다.
- **합류 시점의 실패는 합류하는 쪽이 고칠 수 있는지로 가른다.** 플레이어가 손해를
  봤다고 느낄 여지를 줄이는 것이 기준이다.
  - 합류하는 쪽의 사거리 밖(같은 커맨드 앞 파트의 이동을 반영한 위치): 이동을
    고치면 성공할 수 있으므로 평범한 검증 실패다. 대기는 남고 코스트도 내지 않는다.
  - 먼저 선언한 쪽의 사거리 밖: 합류하는 쪽이 무엇을 고쳐도 성공할 수 없다.
    `JointSkillFailedError`를 `process_ally_command()`가 잡아
    `settle_joint_failure()`로 대기를 걷고, 합류하는 쪽에게 **합동 스킬 코스트만**
    물린다(같은 커맨드의 다른 파트는 처리되지 않고 코스트도 내지 않는다). 먼저
    선언한 쪽은 불발과 같이 돌려받지 않는다. 검증 실패가 코스트 0이라는 원칙의
    유일한 예외다. 먼저 선언한 쪽은 **지금 필드 위치**로 보고 합류하는 커맨드의
    이동을 반영하지 않는다 — 실패하면 그 커맨드는 처리되지 않으므로 반영해 통과시키면
    효과가 나가는 위치와 어긋난다. 둘 다 사거리 밖이면 이쪽으로 친다.
  - 대상이나 먼저 선언한 쪽이 필드에 없음: 대기를 걷되 합류하는 쪽에게는 물리지
    않는다(`validate_joint_part()`).
  - 어느 경우든 스킬은 쓰지 않은 것으로 남는다. 봇은 먼저 한 선언 게시물
    (`PendingJointSkill.source_post_id`, `CharacterCommand.source_post_id`에서
    온다)에 실패 안내를 따로 달고(먼저 선언한 쪽이 필드에 없으면 생략), 두 답글
    모두 끝에 잔여 코스트를 적는다.
- 짝의 선언은 먼저 선언한 쪽의 대상을 그대로 쓴다(생략 가능, 적으면 같아야 한다).
- **라운드 종료에 대기가 풀린다.** `on_finish_round()`가 `joint_pending`을
  비우며 불발 줄을 라운드 종료 처리 결과에 싣는다. 코스트는 돌려주지 않는다.
- 키워드 보정은 쓸 수 없다. 대기와 사용 기록은 어느 시트에도 진실 공급원이 없어
  "필드" 시트 `meta_json`의 `joint_skills`에 싣고 재기동 때 되살린다.
- 짝 이름이 "캐릭터" 시트에 없거나 짝이 한 명뿐인 행은 `[전투개시]` 때 admin
  DM으로 알린다(`_check_joint_skill_config()`).

---

## 키워드 보정 · 부활 횟수

"캐릭터" 시트의 `revival_count`(정수)와 `keyword_date`(YYYY-MM-DD) 두 컬럼이
근간이다. 컬럼 스키마는 [README.md#캐릭터-시트](README.md#캐릭터-시트) 참고.

### revival_count는 읽기 전용이다

`revival_count`는 GM이 시트에서 직접 관리한다 — 봇은 배치 시점에 읽어 아래
수치 효과에만 반영하고 값을 갱신하지 않는다. 부활 횟수별 강화 중 코스트 3
스킬 해금(1회)과 코스트 2·3 스킬 강화(2·3회)도 GM이 스킬 슬롯을 조정하는
운영 처리이므로 **코드에 게이트를 두지 않는다**. 자동화하고 싶어지더라도,
"에너미" 시트에는 `revival_count` 컬럼이 없어 항상 0으로 읽힌다는 점을
먼저 고려해야 한다(에너미 전체가 게이트에 걸린다).

### 적용 지점

`CombatStats.effective_revival_count`는 실제 부활 횟수와
`SkillEffectRevivalCountFloor`(부적 등)가 얹은 하한 중 큰 값이다. 아래 표에서
받는 대미지와 턴당 코스트만 이 값을 보고, 이동 코스트와 키워드 보정 사용
자격은 실제 `revival_count`를 본다 — 부활 경험이 아니라 수치만 끌어올리는
효과이기 때문이다.

| 효과                 | 위치                                                                 |
|--------------------|--------------------------------------------------------------------|
| 받는 대미지 +10%/회      | `CombatStats.revival_penalty` → `command_calculator._process_damage()`가 `m_res` 바로 옆에서 `received_modifiers`에 합류. 전장의 `revival_penalty_percent`(대련만 50)를 곱한다 |
| 턴당 코스트 +1 (4회 이상)  | `CombatStats[COST_PER_TURN]`이 읽을 때마다 반영 (`on_start_round()`가 매 라운드 이 값으로 회복하므로 하한 변동은 다음 라운드부터) |
| 이동 코스트 +1 (4회 이상)  | `extensions.get_total_cost()`가 이동 파트마다 `extra_move_cost`를 얹는다     |

### 키워드 보정("+" 접미사)

> 코드의 내부 명칭은 `keyword_*`이고, 문서와 답글·계산식에 나가는 문구는 전부
> "키워드 보정"으로 통일한다.

`parser.py`가 `[공격+/대상]`/`[스킬명+/대상]`을 `CommandPart.keyword_boost=True`로
파싱하고, 비전투 판정은 `bot/commands/noncombat.py`의 `parse_roll_command()`가
`[판정+/스탯]`을 따로 다룬다(전투 시스템에는 판정 커맨드가 없다).

- **보정치**: 기본 공격은 `keyword_boost_attack_bonus`("config" 시트, 기본 15)이고,
  스킬은 "스킬_캐릭터" 시트의 `keyword_mode`가 정한다(아래 "스킬별 보정 모드").
  `command_calculator._apply_keyword_boost_modifier()`가 계산기 생성 시점의
  대미지/회복에만 얹는다 — 이후 반격/반사가 만드는 파생 대미지는 시전자의
  선언 행동이 아니므로 대상이 아니다. 정수 보정은
  `IntValueModifier(applies_to_fixed=True)`라 배율보다 먼저 더해져 배율 보정을
  함께 받는다(스펙이 요구하는 "고정 대미지와 다른" 동작이 여기서 나온다).
  효과를 지정하지 않는 굴림 보정(기본 공격·`굴림 보정`·비워 둔 모드)은 값
  소스가 공격 굴림·공격력·고정값인 항목에만 더한다
  (`BaseValueIndicator.takes_keyword_roll_bonus`). 계수를 곱하기 전에 더해지므로
  스택 수 × 500% 같은 항목에 섞이면 +10이 +50으로 불어나고, 스택을 하나도
  소모하지 않아도 대미지가 생긴다.
- **사용 조건**: `command_processors._validate_keyword_boost()`가 전개 전에
  검사하고, `keyword_mode`를 비워 둔 스킬에 한해 "굴림 보정을 받을 대미지가 있는지"만 전개 후에
  확인한다(효과 구현체마다 달라 전개해 봐야 알 수 있다). 어느 쪽이든 실패하면
  체력도 코스트도 소모되지 않는다.
- **체력 20 소모**: `_apply_keyword_boost_cost()`가 대미지 파이프라인을
  타지 않고 HP를 직접 깎는다(반사/방어 버프가 개입하면 안 되므로). 대신 결과를
  `source_labels=("키워드 보정",)`인 대미지 로그 엔트리로 남겨, 답글 표시와
  `write_back_changed_hp()`의 시트 반영이 기존 경로를 그대로 타게 한다.
- **하루 1번 제한**: 일일 의뢰(`daily_quest_date`)와 같은 날짜 비교 방식이다.
  영속 상태는 시트의 `keyword_date`이고, 라이브 상태는 배치 시점에 그 값을
  옮겨 받은 `CombatCharacter.keyword_date`다. `keyword_used`는 이 날짜를 **판정할
  때마다** 오늘과 비교하므로, 결투/상시전투처럼 라운드 상한 없이 며칠 이어지는
  전투에서도 자정이 지나면 제한이 풀린다(배치 시점에 bool로 확정해 두면 한
  번 쓴 캐릭터가 그 전투가 끝날 때까지 막힌다). "오늘"은 `date.today()`라
  컨테이너 시간대를 따르며, Dockerfile이 아니라 compose의 `TZ: Asia/Seoul`이
  KST 자정 기준을 보장한다. 봇 계층(`bot/commands/character.py`의
  `mark_keyword_used_if_needed()`)이 커맨드 처리 성공 후 시트에 오늘 날짜를
  적는다. 하루에 전투가 두 번 이상 열리지
  않는다는 전제 덕에 리셋 절차 자체가 필요 없다는 것이 이 방식의 이점이다.
  **`keyword_date` 컬럼은 반드시 테이블 컬럼 타입이 `TEXT`여야 한다** —
  "캐릭터" 시트는 Google Sheets 테이블이고, 컬럼 타입이 `DATE`면
  `valueInputOption`이 RAW든 USER_ENTERED든 상관없이 `"YYYY-MM-DD"`가 날짜
  시리얼(예: 46274)로 저장되어 이후 비교가 영원히 거짓이 된다(2026-09-09에
  실제로 이 상태로 배포돼 하루 1번 제한이 무력화된 적이 있다). RAW 기록은
  방어선이 아니다 — `daily_quest_date`가 무사한 진짜 이유도 그 컬럼 타입이
  `TEXT`이기 때문이다.
- **대련 제외**: `BattlefieldContext.allow_keyword_boost`를
  `PracticeBattlefieldContext`가 대련에서만 `False`로 덮는다 — 대련은 임시
  체력으로 진행하고 체력 변동을 시트에 반영하지 않아, 되돌릴 수
  없는 자원 소비를 걸 수 없기 때문이다(`allow_item_usage`와 같은 패턴).
  **결투와 상시전투는 허용된다** — 결투는 대가를 임시 체력이 아니라 시트의
  실제 체력에서 따로 빼고(아래 "결투" 참고), 상시전투는 아군이 애초에 실제
  체력으로 싸워 대가가 다른 체력 변동과 함께 시트에 반영된다.

### 스킬별 보정 모드 (`keyword_mode`)

스킬에 붙는 보정은 "스킬_캐릭터" 시트의 `keyword_mode`/`keyword_value`/
`keyword_effect_index` 세 컬럼이 정한다(값 목록은
[SPREADSHEET_SCHEMA.md#keywordboostmode](SPREADSHEET_SCHEMA.md#keywordboostmode)).
**비워 두면 기존 동작 그대로**라 마이그레이션이 필요 없다 — 굴림 보정을 받을
대미지(위 "보정치" 참고)가 나오는 스킬은 그 항목마다 굴림 +10, 그런 대미지가
없는 스킬은 "+"를 거부한다.

모드별로 반영 지점이 다르다. 대미지·회복은 계산 시점에 값이 만들어지지만,
버프 수치/스택은 부여 데이터를 만드는 전개 시점에만 손댈 수 있고, 대상 수는
전개 전 검증에서 풀어줘야 하기 때문이다.

| 모드 | 반영 지점 |
|---|---|
| `굴림 보정` / `수치 강화` | `command_calculator._apply_keyword_boost_modifier()` |
| `버프 수치 강화` / `버프 스택 강화` | `command_expanders._apply_keyword_buff_boost()` (`BuffAddData.value_override` / `stack_value`) |
| `대상 추가` | `command_processors.try_expansion_if_valid()`의 `target_count` 검증 |

`수치 강화`가 퍼센트 효과에 걸릴 때는 배율을 하나 더 곱하지 않고 **계수 자체에
%p를 더한다**(`_boost_coefficient()`) — 곱하면 시트에 적은 "+30%p"보다 강해진다.

회복량을 대상의 부족한 체력으로 자르고 남는 양을 돌리는 효과처럼 수치를 전개
시점에 확정하는 효과(`SkillEffectBase.precomputes_value`)는 계산 단계에 계수가
남아 있지 않다. 이런 효과의 `수치 강화`는 `value`를 올린 사본으로 전개해
반영하고(`command_expanders._keyword_boosted_effect()`), 계산 단계는 건너뛴다.
계산 단계에서 얹으면 %p가 회복량에 정수로 그대로 더해지고, 자르기도 보정 전
값으로 이뤄진다.

조합상 동작할 수 없는 설정(입력을 받지 않는 `target_rule`에 `대상 추가` 등)은
`skill/models.py`의 `keyword_config_error()`가 잡아 `[전투개시]` 시점에 admin
DM으로 경고한다. 전투를 세우지는 않는다 — 잘못 설정된 스킬도 보정만 빠질 뿐
정상 동작하므로, 전투 전체를 막는 편이 손해가 크다.

---

## 대련 · 결투 · 상시전투 (`PracticeBattleMode`)

셋 다 `PracticeRoundManager`의 선공/후공 2페이즈 구조를 공유하고,
`PracticeBattleMode`(`battle/practice/define.py`)로만 갈린다. 이 enum 하나가
컨텍스트(`PracticeBattlefieldContext.mode`)와 봇 세션
(`PracticeBattleState.mode`), "필드" 시트의 `battle_type`(`FieldBattleType`)을
함께 정한다.

| | 대련 | 결투 | 상시전투 |
|---|---|---|---|
| 체력 | 임시 `max_hp * 80 // 100` | 임시 `max_hp` | 양 진영 시트 체력 그대로(변동을 시트에 반영) |
| 라운드 상한 | `max(3, 인원+1)` | 없음(`round_limit=None`) | 없음(`round_limit=None`) |
| 0 체력 자동 탈락 | 없음(`is_duel`) | 없음(`is_duel`) | 적군만 |
| 아이템 | ✗ | ✗ | ✗ |
| 키워드 보정 | ✗ | ✓ (실제 체력 소모) | ✓ (실제 체력 소모) |
| 부활 페널티(받는 대미지) | 절반(`revival_penalty_percent`) | 전부 | 전부 |
| 종료 시 실제 체력 정산 | 없음 | 전원 −(받은 임시 체력 피해 // 2) | 없음 |

### 상시전투는 실제 체력으로 싸운다

`PracticeBattleMode.uses_sheet_hp`가 켜진 상시전투는 본 전투처럼 양 진영을
"캐릭터"/"에너미" 시트의 `curr_hp`/`max_hp` 그대로 배치하고, 커맨드 하나가
처리될 때마다(`_finalize_practice_phase()` 끝) 바뀐 체력만 골라 시트에 쓴다
(`PracticeBattleState.written_sheet_hp`로 마지막으로 쓴 값을 비교). 쓰지 못한
캐릭터는 기록하지 않고 남겨 다음 커맨드 때 다시 쓴다.

라운드 종료 DoT로 쓰러진 적은 같은 `end_round()` 안에서 필드에서 빠지므로,
`sheet_hp_changes()`가 직전 라운드의 탈락자(`get_last_eliminated_characters()`)를
따로 챙겨 0을 쓴다. 자진 기권으로 빠진 캐릭터는 체력이 남아 있으므로 여기에
들지 않는다. 본 전투와 같이 시트 체력이 0인 적은 배치되지 않으므로, 같은
적을 다시 쓰려면 GM이 시트에서 체력을 되돌린다.

### 승부가 난 라운드는 닫지 않는다

`_finalize_practice_phase()`는 어느 페이즈에서든 한쪽 팀의 체력 합이 0이
되면 `ps.end_round()`를 **건너뛰고** 바로 종료로 간다. 전투 종료 처리
(`BuffBase.on_battle_end()`)도 대련에서는 양 팀이 모두 살아서 끝났을 때만
돈다. 닫아 버리면 이긴 쪽이 자기에게 걸린 DoT나 남은 대가로 함께 쓰러져
무승부가 된다.

실제 체력이 걸린 결투/상시전투(`PracticeBattleMode.stakes_sheet_hp`)는 한쪽이
전멸해 끝나도 전투 종료 처리를 한다 — 라운드 상한이 없어 전멸 말고는 끝나는
길이 없으므로, 건너뛰면 [잔여 대가] 같은 대가가 영영 발동하지 않는다. 위의
무승부 문제를 피하려고 승자를 **먼저** 정한 뒤 처리한다
(`_finish_practice_battle()`). 처리
결과는 두 모드 모두 실제 체력에 남는다: 상시전투 아군은 전장 체력이 곧 실제
체력이고, 결투는 아래 "실제 체력과 임시 체력"의 경로로 옮긴다. 라운드 종료
처리(`end_round()`)는 어느 모드든 건너뛴다.

정상적으로 닫힌 라운드의 종료 처리는 `PracticeRoundManager`의
`get_last_round_end_log_entries()`/`get_last_eliminated_characters()`로 꺼내
다음 라운드 공지(또는 라운드 상한으로 끝났다면 종료 게시물)에 싣는다 —
대련 계열 게시물에는 계산식을 접어 둘 CW 후속 게시물이 없으므로 전투 종료
정산과 같이 계산식까지 본문에 담는다. 싣지 않으면 플레이어는 라운드가
넘어갈 때 체력이 줄어든 것만 보고 이유를 알 수 없다.

### 포지션 선언 단계부터 "필드" 시트에 남는다

`_persist_practice_prep()`이 준비 게시물이 올라간 직후와 포지션 선언이
들어올 때마다 행을 갱신한다(`round_n=0`, 캐릭터 스냅샷은 빈 목록).
복원에 필요한 참여 대상과 지금까지의 선언은 메타의 `expected_accts`/
`positions`에 싣는다 — 이 단계의 행에는 배치된 캐릭터가 하나도 없어 그
둘이 유일한 복원 근거다. `field_restore`는 `round_n < 1`인 행을 선언 단계로
보고 `_restore_practice_prep()`으로 보낸다.

`field_id`는 준비 게시물 id로 이때 고정되므로, 라운드가 열린 뒤에도
`_begin_practice_rounds()`가 같은 값을 써서 같은 행이 이어진다.

### 실제 체력(시트 체력)과 임시 체력

결투만 두 체력을 동시에 들고 있다 — 전장의 `status.curr_hp`(임시)와
`PracticeBattlefieldContext.persistent_hp`("캐릭터" 시트 값). 후자는 배치
시점에 시트에서 읽어 채우고, 자진 기권으로 필드에서 빠져도 지우지 않는다
(피해 정산이 기권자에게도 적용되므로).

- **키워드 보정 대가**: `BattlefieldContext.keyword_cost_hp()` /
  `pay_keyword_cost_hp()`를 결투 컨텍스트가 덮어 실제 체력에서 뺀다. 시트 반영은
  봇 계층(`main.py`의 `_apply_duel_keyword_cost()`)이 커맨드 처리 성공 후에 한다.
- **피해 정산**: 결투가 끝나면 **승패와 무관하게** 참가자 전원이 그 결투에서
  받은 임시 체력 피해의 `duel_settlement_damage_percent`%(내림)를 실제 체력에서
  잃는다. 결투는 최대 체력 그대로 싸우므로 전멸한 쪽은 최대 체력의 절반을
  잃고, 이긴 쪽도 맞은 만큼 대가를 치른다. 받은 피해는 최대 체력에서 현재
  임시 체력을 뺀 값이다(회복은 최대 체력을 넘지 않으므로 순손실이 된다).
  대상은 현재 필드가 아니라 `PracticeBattleState.roster_by_side`(시작 시점
  명부)이고, 기권자는 필드에서 빠져 임시 체력이 남지 않으므로 `[탈락]` 직전에
  `record_retirement()`가 그 시점의 피해를 `retired_damage`에 남긴다(재기동
  복원을 위해 메타에도 싣는다). 피해를 알 수 없는 캐릭터는 0으로 넘기지 않고
  종료 게시물이 admin에게 확인을 요청한다. 피해는 **전투 종료 처리 전에** 떠
  둔다(`_finish_practice_battle()`) — 그 처리로 깎인 임시 체력은 아래 경로가
  따로 실제 체력으로 옮기므로, 뒤에 뜨면 같은 피해를 두 번 치른다.
  반영은 `main.py`의 `_apply_duel_damage_settlement()`가
  `log_sheets.apply_persistent_hp_amounts()`로 시트를 다시 읽어 한다. 라이브
  값이 아니라 시트를 다시 읽는 이유는, 전투가 길어지는 동안 GM이 고친 체력을
  덮어쓰지 않기 위해서다.
- **전투 종료 처리**: [잔여 대가] 같은 `on_battle_end()` 대가는 이긴
  쪽에게도 남는 것이라, 임시 체력에서만 깎이면 전투가 끝나는 순간 흔적 없이
  사라진다. `main.py`의 `_move_battle_end_hp_to_sheet()`가 그 대미지/회복을
  캐릭터별로 합쳐 `log_sheets.apply_persistent_hp_amounts()`로 시트에 옮기고,
  답글 줄을 실제 체력 기준(`※`)으로 바꾼다. 옮기는 양은 피해 정산과 같은
  `duel_settlement_damage_percent`%(엔트리별 내림, 0이 되면 줄째 뺀다)다 —
  전투 중 피해는 절반, 종료 처리는 전부로 치르면 같은 결투 안에서 대가의
  기준이 갈린다. 본 전투는 실제 체력으로 싸우므로 그대로 전부 적용된다.
  피해 정산보다 먼저 반영되며,
  피해 정산은 시트를 다시 읽으므로 둘이 겹쳐도 어긋나지 않는다.
  `[탈락]`으로 먼저 빠지는 캐릭터는 필드에서 내리기 **직전에** 자기에게 걸린
  버프만 따로 처리한다(`_settle_retiree_battle_end()`, 결투·상시전투) — 빠지면
  버프가 함께 사라져 기권자만 대가를 피해 간다. 기권 시점 피해를 남긴
  `record_retirement()` 뒤에 돌려 피해 정산과 겹치지 않게 하고, 그 기권으로
  전투가 끝나면 결과를 종료 게시물의 【전투 종료 처리】에 함께 싣는다.
- **표시**: 두 체력이 한 답글에 섞이므로, 실제 체력이 바뀐 로그 엔트리는
  `BattleLogEntry.hp_is_persistent=True`로 만들어 체력 뒤에 `※`가 붙고 그
  블록 마지막 줄에 `※ 실제 체력` 각주가 따라붙는다. 이 엔트리는 같은 대상의
  임시 체력 대미지와 합산되지 않는다(`merge_damage_heal_lines`).
  종료 게시물의 보드는 전투 종료 처리 **전에** 그린다 — 그 처리는 실제
  체력에서 따로 치르므로, 뒤에 그리면 임시 체력에 전부 빠진 대가가 보드에
  섞여 결과 줄과 어긋나 보인다.

---

## 본 전투 체력과 "캐릭터" 시트

본 전투의 체력은 전장(`CombatStats.curr_hp`)이 들고 있고, 변동이 생길 때마다
시트에 쓴다. 반대 방향 — GM이 잘못 정산된 체력을 시트에서 고친 것 — 은
admin의 페이즈 전환(`[진행]`/`[전투속행]`) **직전**에
`log_sheets.sync_hp_from_sheet()`가 들인다. 전환보다 먼저 해야 그 전환의
정산(적 후행 공격, 라운드 종료 DoT)이 고친 체력 위에서 돈다.

시트 값을 채택하는 기준은 전장 체력이 아니라 `BattleSession.sheet_hp`(봇이
마지막으로 그 캐릭터 시트 체력을 읽거나 쓴 값)다. 시트 쓰기가 실패하면 시트가
낡은 값으로 남는데, 전장 체력과 비교하면 그 낡은 값으로 이미 정산된 대미지를
되돌려 버린다. 그래서 본 전투에서 체력을 쓰는 경로는 `write_back_changed_hp()`에
`written_hp=session.sheet_hp`를 넘겨야 한다.

체력 외의 스탯·스킬·패시브는 배치 때 한 번 복사되고 시트를 다시 보지 않는다.
전투 도중 시트에서 고친 값은 admin `[스테이터스 갱신/이름]`
(`BattlefieldContext.refresh_character_data()`)으로만 들어온다. 이때도
기본 스탯만 바꾸고(`CombatStats.refresh_base()`) 필드 효과·부적 증감과 남은
코스트는 전장 상태로 남긴다. 체력은 위와 같은 `sheet_hp` 기준을 쓴다.

### 자기소개 체력 표기 (`bot/bio_hp_sync.py`)

플레이어는 자기소개 본문에 체력을 "현재/최대"로 적는다. 시트에 체력을 쓰는
경로가 성공하면 그 행의 `mastodon_id` 계정 자기소개도 같은 값으로 맞춘다.
본문을 고치는 것은 마스토돈 포크의 `PUT /api/v1/admin/accounts/:id/bio_hp`이고,
오른쪽 숫자가 최대 체력과 같은 표기가 정확히 하나일 때만 바꾸는 규칙도 서버
쪽에 있다 — 봇은 계정과 두 값만 넘긴다.

알림은 체력 셀 쓰기의 공용 지점(`log_sheets._write_hp_cells()`,
`load_data.update_character_curr_hp()`)과 GM이 시트에서 고친 값을 들이는
`sync_hp_from_sheet()`에서 나간다. **체력을 쓰는 새 경로는 이 함수들을 거치거나
`bio_hp_sync.notify()`를 직접 불러야 한다** — 빠뜨리면 그 경로의 변동만
자기소개에 안 남는다. 호출은 전용 스레드가 하고 같은 계정의 밀린 요청은 마지막
값 하나로 합치므로 답글을 늦추지 않는다. `MASTODON_ADMIN_ACCESS_TOKEN`이 없으면
아무것도 하지 않는다. 시트 쓰기 할당량과는 무관하다(마스토돈 API 호출이다).

## 운영 수치와 "config" 시트 (`utils/game_config.py`)

GM이 조정하는 수치는 코드 상수가 아니라 `GameConfig`의 필드로 두고 "config"
시트에서 읽는다(항목 목록은 [README.md#config-시트](README.md#config-시트)).
`_process_notification()`이 멘션마다 `reload_game_config()`로 갈아 끼우므로 고친
값이 다음 멘션부터 적용된다.

- **쓰는 쪽은 그때그때 `current()`로 읽는다.** 값을 모듈 상수·기본 인자·
  인스턴스에 담아 두면 그 자리만 옛 값으로 남는다. `BattlefieldContext.milestone_n`이
  property인 이유다(생성자에 넘긴 값은 테스트에서 고정할 때만 쓴다).
- **읽기는 `load_char_data()`의 묶음 요청에 얹혀 있다.** 따로 읽으면 멘션마다
  호출이 하나씩 늘어난다.
- 필드를 추가하면 시트에도 행을 넣는다. 행이 없으면 기본값을 쓰고 admin에게
  DM이 간다. 운영과 테스트가 시트를 공유하므로, 아직 운영에 배포되지 않은 key를
  넣으면 운영 봇이 "모르는 key"라고 한 번 알린다(동작에는 영향이 없다).
- 구조와 묶인 상수(열당 인원, 스킬 칸 수 등)와 토큰·시트 키는 옮기지 않는다.

## 스프레드시트 API 쓰기 할당량

Google Sheets는 **서비스 계정당 분당 쓰기 60회**로 제한하고, 봇이 쓰는 세
스프레드시트(`DB_SPREADSHEET_KEY`/`FIELD_SPREADSHEET_KEY`/
`LOG_SPREADSHEET_KEY`)가 그 하나의 할당량을 함께 쓴다. 커맨드 하나를
처리할 때마다 체력 반영·공개 필드 시트 렌더링·로그 기록·필드 DB 갱신이
모두 나가므로, **"캐릭터 수만큼" 늘어나는 쓰기를 하나라도 남겨 두면
광역기 한 방에 할당량이 날아간다.**

쓰기 실패는 재시도되지 않는다 — `sheet_cache.py`의 지수 백오프는 읽기
전용이고 `_RETRYABLE_STATUS_CODES`도 5xx만이라 429는 애초에 대상이
아니다. 호출 수를 줄이는 것이 유일한 방어선이다.

**새 쓰기 경로를 만들 때는 "대상 수에 비례하는 호출"을 만들지 않는다.**
- 같은 스프레드시트 안의 여러 셀/시트는 `log_sheets.write_cells()` 한 번으로
  묶는다("캐릭터"/"에너미" 두 시트를 한 요청에 담는다). `update_cell()`은
  호출마다 `values.update` 1회다.
- 같은 커맨드에서 따로 발생하는 쓰기도 합류시킨다 — 커맨드 처리 시점에
  `PendingCellWrite`를 모아 `write_back_changed_hp(extra_writes=...)`로
  넘기면 체력과 한 요청에 들어간다(키워드 보정 사용 날짜가 그렇게 탄다).
  쓸 시점을 호출측이 잡아야 하므로, 그런 쓰기 함수는 "바로 쓰기"와 "셀만
  만들어 돌려주기"(`load_data.build_keyword_date_write()`)를 나눠 둔다.
- 값·메모·병합처럼 종류가 다른 변경도 `spreadsheets.batchUpdate`의
  `updateCells`/`mergeCells` 요청으로 한 배열에 담으면 한 번이다
  (`field_sheet_renderer.render_public_field_sheet()`). gspread의
  `merge_cells()`/`update_notes()`는 **호출마다** HTTP 요청을 보내므로
  루프 안에서 쓰면 안 된다.
- 여러 행 추가는 `append_rows()`(이미 그렇게 쓰고 있다).

묶으면 부분 실패 단위를 잃는다(한 캐릭터만 실패하는 대신 전부 실패).
체력 경로는 그래도 묶는 쪽을 택했다 — 라이브 상태(`context`)가 진실이고
다음 성공적인 write-back이 시트를 다시 맞추므로, 실패를 "썼다"고 보고하지
않는 것(`written_hp` 미갱신)만 지키면 된다.

커맨드를 넘어 쓰기를 모으지는 않는다. **커맨드 1회 = 시트 반영
1회**라는 구조는 그대로이고, 묶는 범위는 그 한 번 안에서다.

### 답글과 무관한 기록은 백그라운드로 (`bot/sheet_writer.py`)

알림은 워커 하나가 순서대로 처리하므로, 여럿이 한꺼번에 선언하면 앞
커맨드의 기록이 끝날 때까지 뒤 커맨드의 답글이 밀린다. 답글 내용과 무관한
기록 — 캐릭터 커맨드의 공개 "필드" 시트 렌더링, "로그_전투" 추가, 필드 DB
행 갱신(`_persist_battle_log()`) — 은 기록기 스레드 하나로 넘긴다. 쓰기
횟수는 그대로이고 실행 시점만 워커 밖으로 옮긴다. 체력 반영은 진실
공급원과 맞물려 있어 워커에서 동기로 쓴다.

- 작업은 넣은 순서대로 하나씩 실행되므로 앞 커맨드의 기록이 뒤 커맨드의
  기록을 덮어쓰지 않는다.
- 기록할 값은 **넣는 시점에 다 만든다**(렌더링 요청, 캐릭터 스냅샷, 메타).
  작업이 실행 시점에 전장을 읽으면 그 사이 처리된 다음 커맨드의 상태가
  섞인다.
- 같은 시트를 워커가 직접 다루는 함수(`render_public_field_sheet()`,
  `capture_field_sheet_image()`, `upsert_field_row()`, `update_field_meta()`,
  `append_battle_log()`)는 **입구에서 `sheet_writer.wait_idle()`**로 밀린
  작업을 끝낸다. 이 시트들에 새 쓰기 함수를 만들면 같은 대기를 넣는다.
- 작업 안에서는 `sheet_writer.job_cache()`로 기록기 전용 캐시를 쓴다 —
  워커의 `SheetCache`는 멘션마다 값을 비우므로 스레드끼리 공유할 수 없다.

---

## 재기동 복원 (`bot/field_restore.py`)

"필드" 시트에서 `ended_at`이 빈 행을 읽어 전투를 되살린다. 캐릭터 스냅샷에는
위치·진영·잔여 코스트·체력과 함께 **버프 상태**가 들어간다
(`log_sheets.build_field_buffs()`) — 남은 턴/횟수·스택·부여 일련번호까지
담아야 복원이 "다시 부여"가 아니라 "그 상태 그대로 이어받기"가 된다. 버프는
어느 시트에도 진실 공급원이 없어, 여기 남기지 않으면 재기동 때마다 통째로
사라진다.

- **복원은 `on_battle_start()` 뒤에 한다**(`_restore_buffs()`). 앞에 두면
  "전투 시작" 트리거가 같은 버프를 다시 걸며 지속시간을 시트 값으로 리셋해,
  남은 턴이 스냅샷보다 늘어난다. 이미 같은 uid가 있으면 새로 만들지 않고
  `BuffContainer.restore()`가 그 인스턴스를 스냅샷 값으로 맞춘다
  (`add()`는 "지금 새로 부여"라 지속시간을 리셋하므로 쓸 수 없다).
- 이번 라운드의 이동 기록(`moved_this_round`/`move_declared_this_round`)도
  `meta_json`에 싣는다. 라운드 종료 때 "이동했는가"를 읽는 필드 효과가
  있어, 라운드 도중 재기동으로 비면 이미 움직인 캐릭터가 대가를 치른다.
- 패시브 스킬 래퍼는 담지 않는다 — "버프" 시트에 없고 `on_battle_start()`이
  다시 등록한다. 시트에서 사라진 id, 필드에 없는 대상도 그 항목만 건너뛴다.
- 행을 커맨드마다 갱신할 전투 종류는 `_PRACTICE_FIELD_TYPES`가 모드 매핑에서
  파생한다. 따로 나열하면 모드를 늘렸을 때 거기만 빠지고, 그 모드는 스냅샷이
  전투 시작 시점에 멈춘 채 복원된다.

---

## 캐릭터 별명 (`name_alias`)

"캐릭터"/"에너미" 시트의 선택 컬럼 `name_alias`(쉼표 구분)를
`CombatCharacterDataFromSpreadsheet.name_aliases` → `CombatCharacter.name_aliases`로
옮겨, 이름을 받는 자리에서 별명도 받아 준다. 해석은
`utils/name_matching.find_name_or_alias()` 하나로 통일한다 — 이름(공백 무관)이
먼저이고, 별명은 정확히 한 명에게만 걸릴 때만 그 사람으로 간다. 둘 이상에게
걸리면 엉뚱한 대상을 고르지 않도록 "찾을 수 없음"으로 둔다.

- 전투: `BattlefieldContext.resolve_character_id()`가 **전장에 있는 캐릭터끼리만**
  견준다. 커맨드 대상은 `try_expansion_if_valid()` 첫머리에서 실제 이름으로
  치환되므로 이후 단계(답글·POST 재전개·로그)는 별명을 보지 않는다. 소환
  명단(`resolve_summon_id()`)도 같다.
- 판정 목표치(대상 칸·「이름」): `noncombat._roll_threshold()`가 "캐릭터" 시트
  캐릭터끼리만 `find_name_or_alias()`로 견준다.
- 시트 명단(admin 배치, 비전투 아이템 사용·양도 대상):
  `spreadsheets.models.combat.resolve_sheet_character_name()`. 이름을 받는
  새 경로도 `resolve_matching_key()` 대신 이 둘 중 하나를 쓴다.
- 쓸 수 없는 별명(커맨드 기호, 다른 캐릭터 이름과 같음, 열 번호로 읽힘, 공유)은
  `name_alias_problems()`가 찾아 `[전투개시]` 때 admin DM으로 알린다.

## 주요 불변식

- `CommandPart`, `CommandPartData`, `SkillData`, `BuffData` 등 핵심 데이터 클래스는 `frozen=True`.
- `BattlefieldContext.characters`에서 제거된 캐릭터는 사망 처리된 것이다 (`remove_character()`).
  라운드 종료 시 자동 제거(`_remove_eliminated_characters()`)는 **적군에만** 적용된다 —
  아군은 체력이 0이 되어도 자동으로 제거되지 않고, admin이 `[탈락/이름]`
  (`force_remove_character()`)으로 명시적으로 제거해야 필드에서 사라진다.
  다만 체력이 0 이하인 캐릭터는 진영과 무관하게 **커맨드를 선언할 수 없다**
  (`try_expansion_if_valid()`). 막는 건 행동 주체뿐이고, 대상으로 지정되는
  것은 그대로 허용된다 — 필드에 남아 계속 피격되는 기존 설계가 유지되어야 한다.
- `try_expansion_if_valid()`에서 검증 실패 시 `CommandValidationError`를 raise하며, 코스트 차감은 검증 통과 후에만 수행한다.
- 스킬 효과 하나당 `CommandPartData` 하나가 생성된다. 즉 `parts_list`의 길이 ≥ 커맨드 파트 수.
- 봇 계층이 다루는 게시물 id는 `bot/thread_index.normalize_post_id()`로 맞춘 값이다.
  mastodon.py 2.x는 id를 `str` 하위 타입(`MaybeSnowflakeIdType`)으로 주고, 시트·메타에서
  되읽는 id는 문자열이나 정수로 들어와 `"1" != 1` 비교가 조용히 거짓이 된다 — 알림
  수신(`_process_notification()`)·봇 게시(`_status_post()`)·재기동 복원에서 맞추고, id를
  비교하거나 dict 키로 쓰는 새 경로도 같은 함수를 거친다. 테스트도 정수만 쓰면 이 차이가
  가려지므로 회귀 테스트에는 `MaybeSnowflakeIdType`을 쓴다.

---

## 실제 캠페인 데이터(고유명사) 노출 금지

**이 리포지터리는 public이고, 캠페인 데이터는 실제 플레이어들의 캐릭터다.**
검색 엔진·GitHub 코드 검색·`git blame`/`git log` 등으로 누구나 실제 캐릭터를
특정할 수 있는 형태로 노출되면 안 된다. 이 규칙은 **테스트 코드에만 적용되는
게 아니다** — 소스 코드 주석, 커밋 메시지, PR/브랜치 설명, 문서(`README.md`
등) 등 **커밋되거나 GitHub에 올라가는 모든 텍스트**에 동일하게 적용된다.
"테스트니까/주석이니까 실제 실행에 영향 없다"는 이유로 예외를 두지 않는다 —
검색 가능성이 문제이지 실행 여부가 문제가 아니다.

실제 캠페인의 캐릭터 이름·스킬명·패시브명 등 고유명사를 문자열 그대로
코드·주석·커밋 메시지·PR 설명에 박아넣지 않는다.

- **캐릭터 이름**: 일반화된 placeholder(예: `Bearer`)를 쓴다.
- **스킬/패시브 id**: 기능을 드러내는 일반 이름(예: `Cost2Skill`, `Cost3Skill`,
  `PassiveSkill`, `PassiveBuff`, `스킬_1`)으로 대체한다. 스킬 설명
  (`description`) 등 메커니즘을 서술하는 텍스트는 그대로 유지해도 된다 —
  문제는 실제 캐릭터를 특정할 수 있는 고유명사이지, 한글 텍스트 자체가 아니다.
- **예시가 필요한 코드 주석**(정규식 문자 집합 설명 등)도 마찬가지다. "실제
  스프레드시트에 이런 사례가 있어서"라는 이유로 실제 캐릭터/스킬명을 예시로
  드는 대신, 지어낸 일반 이름(`스킬_1`, `대상_1` 등)을 쓴다.
- **버프 이름**: 기능을 그대로 드러내는 범용 명칭(`도발`/`BuffTaunt`,
  `잔여 대가`/`BuffBattleEndPenalty` 등)은 특정 캐릭터를 특정하지 않으므로
  그대로 쓴다. 한 캐릭터 고유의 버프는 시트에서 고유 이름을 쓰더라도 코드·
  문서에는 기능을 설명하는 이름을 쓰고, 클래스 이름도 고유 이름의 번역이
  아니라 기능으로 짓는다 — 번역도 역으로 원래 이름을 찾는 단서가 된다.
  클래스 이름은 시트의 `buff_name`/`effect_N` 값이므로 바꿀 때는 시트도
  배포와 함께 바꾼다.
- **테스트 표기가 붙은 이름도 실제 고유명사다.** 테스트 환경의 캐릭터·스킬은 실제 이름 뒤에 `(테스트)`를 붙인 것이라, 커밋되는 텍스트에는 표기가 붙어 있어도 일반 이름을 쓴다. 실제 고유명사인지 불분명하면 PR을 열기 전에 묻는다.
- **커밋하기 전에** diff와 커밋 메시지 초안에 실제 고유명사가 없는지 스스로
  확인한다 — 실수로 들어간 뒤 발견하는 것보다 애초에 안 넣는 편이 훨씬 싸다.

### 이미 커밋된 실제 데이터를 발견했을 때

히스토리에 흔적이 남지 않도록 스크럽한 뒤 force-push한다.

- GPG 서명된 병합 커밋이 히스토리에 있으면 `git filter-repo`(심지어
  `--refs`로 범위를 좁혀도)가 그 서명을 벗겨내며 이후 모든 커밋의 해시가
  cascade로 바뀌어 공유 히스토리가 깨진다 — 대신 안전한 공유 지점(다른
  브랜치와의 병합 베이스)에서 `git cherry-pick`으로 커밋을 그대로 재현한 뒤,
  노출된 커밋만 `git commit --amend`로 내용/메시지를 고쳐 안전하게 스크럽한다.
- 노출된 커밋이 이미 `main`에 병합되어 있다면(즉 노출 지점이 정확히 `main`의
  현재 tip이거나 그 조상이라면), 그 커밋의 자식 커밋 없이(cascade 없이)
  `main` 자체도 같은 방식으로 재작성 대상이 될 수 있다 — 다만 `main`은
  공유 브랜치이므로 **재작성 여부와 범위를 반드시 사용자와 먼저 상의하고
  승인을 받은 뒤에만 진행한다.** GitHub 저장소 규칙(ruleset)이 `main`
  force-push를 막아 놓았을 수 있으니, 막혀 있다면 저장소 관리자(사용자)에게
  일시적으로 규칙을 완화하거나 우회(bypass) 권한을 부여해달라고 요청한다.
  스크럽 대상 커밋을 참조하는 다른 브랜치(오래된/닫힌 PR 브랜치 포함)가
  있다면 함께 찾아 동일하게 재작성하고, 그 시점에 열려 있는 PR 브랜치도
  새 `main` 기준으로 rebase해 force-push한다.
- 재작성 후에도 예전 커밋 해시를 아는 사람은 일정 기간(GitHub 기준 최대
  약 90일) 동안 `git fetch <sha>`로 dangling 커밋에 접근할 수 있다는 점을
  사용자에게 알린다 — 브랜치·PR·검색으로는 더 이상 노출되지 않지만 완전한
  즉시 삭제는 아니다.

---

## 작업 규칙

### 브랜치 이름

작업 브랜치는 `<종류>/<내용>`으로 짓는다. `<종류>`는 그 브랜치가 바꾸는 범위를
나타내며 커밋 메시지 접두사와 같은 어휘를 쓴다.

| 종류 | 쓰는 경우 |
|---|---|
| `feat/` | 새 기능·효과·커맨드 |
| `fix/` | 버그 수정 |
| `refactor/` | 동작을 바꾸지 않는 구조 변경 |
| `perf/` | 성능 개선 |
| `test/` | 테스트만 추가·수정 |
| `docs/` | 문서만 수정 |
| `chore/` | 의존성·빌드·CI 등 그 밖의 정비 |

- 여러 종류가 섞이면 주된 변경을 따른다 — 기능과 그 테스트·문서를 함께 올리면 `feat/`다.
- `<내용>`은 영어 소문자 kebab-case로, 브랜치 목록만 보고 무슨 작업인지 알 수 있게 쓴다(`fix/chained-move-cost`).
- 작업 도구가 붙이는 `claude/` 같은 접두사나 `project-thread-*` 같은 자동 이름은 푸시하기 전에 이 규칙에 맞게 바꾼다.
- 공개 저장소이므로 실제 캠페인 고유명사를 넣지 않는다(위 "실제 캠페인 데이터(고유명사) 노출 금지" 참고).

### 커밋

- **CI 4종을 로컬에서 모두 통과시킨 뒤 커밋한다.** CI(`.github/workflows/ci.yml`)와 같은 명령이다. `mypy`를 빠뜨려 PR이 CI에서만 실패하는 일이 반복됐다.

  ```bash
  uv run ruff format --check .
  uv run ruff check .
  uv run mypy
  uv run pytest
  ```

  자주 걸리는 mypy 패턴:
  - 컴프리헨션 안의 대입식(`if (x := f()) is not None`)은 Optional을 좁혀 주지 않는다 — `for` 루프로 푼다.
  - 같은 함수 안에서 이미 비-Optional로 추론된 이름을 다른 타입으로 다시 쓰면 `Incompatible types in assignment`가 난다 — 이름을 따로 둔다.
  - 삼항식의 조건에 `a is not None`이 있어도 좁혀지지 않는다 — `if`문으로 나눈다.
- **커밋은 스코프별로 나눈다.** 한 작업에서 여러 문제를 고쳤으면 문제마다 커밋을 따로 쌓는다. 리뷰를 커밋 단위로 하므로 섞인 커밋은 리뷰를 어렵게 한다. 기본형은 브랜치 1개 + 스코프별 커밋 N개 + PR 1개이고, 따로 머지·롤백해야 할 만큼 성격이 다를 때만 PR을 나눈다.
- **메시지는 한국어로, 제목은 `종류: 명사형`으로 끝맺는다**(`fix: 대련 승자 판정의 동률 처리 수정`). "~한다"로 끝나는 서술형 제목은 쓰지 않는다. 본문은 산문이므로 서술형으로 "무엇을 왜"까지 쓴다. PR 제목도 같은 형식이다.

### PR

- **본문은 문단당 한 줄로 쓴다.** GFM은 PR 본문의 줄바꿈을 그대로 렌더링하므로 하드랩하면 접은 자리마다 줄이 끊겨 보인다. 리스트 항목과 표 셀도 한 줄, 블록 사이는 빈 줄이다. 커밋 메시지는 반대로 하드랩을 유지한다. 본문 수정은 `gh api -X PATCH repos/<owner>/<repo>/pulls/<N> -F body=@<파일>`로 한다.
- **올리기 전에 동시 작업을 확인한다.** 여러 사람·에이전트가 동시에 작업하므로, 브랜치가 오래 떨어져 있었다면 `git fetch` 후 `origin/main`과의 차이와 최근 머지된 PR(`gh pr list --state merged`)이 같은 파일·함수를 건드렸는지 본다. 같은 함수를 다른 설계로 고쳤다면 합치기 전에 어느 쪽을 따를지 정한다.
- **스택 PR은 GitHub 네이티브 스택(`gh stack`, gh 2.90.0 이상 + `github/gh-stack` 확장)으로 만든다.** 이 저장소는 머지할 때 head 브랜치를 자동 삭제하므로, 일반 PR의 base를 다른 PR 브랜치로 잡아 겹쳐 쌓으면 아래 PR을 머지하는 순간 위 PR이 머지되지 않은 채 닫힌다. 네이티브 스택은 아래 PR이 머지되면 위 PR을 열린 채 base로 재지정한다. 자동 삭제 설정과 함께일 때도 그런지는 아직 확인하지 않았으므로, 처음 쓸 때 위 PR이 열린 채 남는지 확인한다.

### 주석

주석과 독스트링은 **코드만 읽어서는 알 수 없는 "왜"**만 쓴다.

- 쓰지 않는다: 바로 아래 코드가 그대로 말하는 것, 호출측·피호출측에 같은 설명을 중복한 것(계약은 한 곳에), 코드가 이미 처리하는 드문 경우의 나열.
- 쓰지 않는다: "예전에는 ~였다", "~한 적이 있다"처럼 지금 코드에 대응물이 없는 과거 서술. 필요하면 git 히스토리에 있다.
- 쓴다: "이렇게 하면 이렇게 깨진다"는 조건문. 앞으로도 참이라 유지보수 정보다.

### 사용자에게 보이는 문구

- 답글·오류 메시지·admin DM에는 "전장" 대신 **"필드"**를 쓴다(게임 안에서 부르는 이름이 공개 "필드" 시트, 필드 효과다). 내부 명칭 "운명간섭"은 "키워드 보정"으로 내보낸다. 주석과 이 문서의 내부 서술은 바꾸지 않는다.
- 전원이 보는 **공개 답글은 간결하게** 쓰고 규칙 설명을 늘어놓지 않는다. admin DM으로만 가는 경고(`[전투개시]` 설정 경고 등)는 조치 안내까지 자세해도 된다. 문구를 고치기 전에 그 문자열이 어느 쪽으로 나가는지 호출 경로로 확인한다.

### 시트에 새 클래스 이름·값 소스를 쓰는 시점

운영 봇과 테스트 봇은 같은 DB 스프레드시트와 같은 서비스 계정을 쓴다.

- **아직 배포되지 않은 효과 클래스나 값 소스를 시트에 적으면 두 봇이 모두 기동 중에 죽는다.** 스킬·에너미 스킬·패시브·아이템 로딩이 `effect_N`·값 소스를 즉시 해석하고 행 단위로 예외를 삼키지 않기 때문이다. 그 행은 구현 PR이 `main`에 머지되고 운영에 배포된 **뒤에** 쓴다. 이미 넣었다면 그 셀을 잠시 비워 봇부터 살린다. 버프 클래스(`buff_name`)는 지연 해석이라 이 경로로는 죽지 않는다.
- 한쪽이 크래시 루프에 빠지면 재시작마다 시트 전체를 다시 읽어, 공유하는 읽기 할당량을 다 써 **반대쪽 봇까지 429**를 받는다. 429가 보이면 상대편의 재시작 루프부터 확인한다.

---

## 환경 변수

→ [README.md#실행](README.md#실행) 참조.

## 스프레드시트 스키마

"버프"/"버프_패시브"/"스킬_캐릭터"/"스킬_에너미"/"스킬_패시브" 시트의 컬럼
스키마, `condition`/`effect_N`에 넣는 클래스 이름, 관련 enum 값 목록은
→ [SPREADSHEET_SCHEMA.md](SPREADSHEET_SCHEMA.md) 참조.

---

## 새 버프/스킬 효과 추가 방법

### 버프 추가

1. `app/battle/objects/buff/buffs/` 에 `BuffBase` 상속 클래스 작성
2. `timing`, `create_event()` 구현. 대상 교체가 필요하면 `get_target_override()` 재정의.
3. `app/battle/objects/buff/buffs/__init__.py`에 export 추가
4. 스프레드시트 "버프" 시트에 `buff_name` 컬럼(데이터클래스 필드명은 `buff_class_name`)에 클래스 이름 등록

같은 부여자가 같은 대상에게 값(예: 열 번호)만 다르게 여러 번 부여했을 때 하나로
병합되지 않고 동시에 여러 개 유지돼야 하는 버프(`BuffDelayedColumnBurst` 등)는
`PARTITION_UID_BY_VALUE: ClassVar[bool] = True`를 오버라이드한다. 기본값
`False`는 기존처럼 (given_by, applied_to, buff_class_name) 기준으로만
재부여를 판정한다(값이 달라도 지속시간만 갱신하고 값을 덮어씀).

같은 클래스를 여러 행(id)이 쓰고, 같은 부여자가 그 행들을 함께 걸 수 있는
버프(조건만 다른 공격력 증가 — `BuffAtk`)는 `PARTITION_UID_BY_ID = True`로
행마다 따로 유지한다. 같은 행을 다시 걸면 여전히 갱신이다.

다시 걸 때 갱신하지 않고 언제나 하나 더 붙어야 하는 버프(만료 때 터지는 구역
— `BuffColumnLockdown`)는 `ALWAYS_NEW_INSTANCE = True`를 켠다. 갱신하면 매
라운드 같은 열에 다시 걸 때마다 만료가 밀려 영영 터지지 않는다.

부여자가 전장의 캐릭터여야 동작하는 버프(부여자에게 공격을 유도하거나
부여자의 스탯으로 대미지를 굴리는 것 — `BuffTaunt`/`BuffSacrifice`/
`BuffDelayedColumnBurst`)는 `REQUIRES_GIVER_CHARACTER: ClassVar[bool] = True`를 켠다.
admin의 `[버프부여]`가 부여자 생략("시스템")을 거부하는 근거다 — 빠뜨리면
공격이 전장에 없는 "시스템"으로 유도돼 조용히 사라진다. 부여 시점의 대상
상태를 값으로 잡아 두는 버프(`BuffDelayedColumnBurst`의 열)는 `snapshot_value_on_add()`도
오버라이드해야 admin 부여에서 그 값이 채워진다(스킬 경로는 효과 구현체가
`value_override`로 채운다).

### 스킬 효과 추가

1. `app/battle/objects/skill/effects/` 에 `SkillEffectBase` 상속 클래스 작성
2. `_expand()` 구현 (반환: `move_list, damage_list, heal_list, buff_add_list, buff_remove_list`)
3. `app/battle/objects/skill/effects/__init__.py`에 export 추가
4. 스프레드시트 "스킬_캐릭터"/"스킬_에너미" 시트에 `effect_N` 컬럼에 클래스 이름 등록

### 패시브 스킬 추가

1. 새 로직이 필요하면 위 "버프 추가"/"스킬 효과 추가" 순서로 `BuffBase`
   또는 `SkillEffectBase` 구현체를 먼저 만든다. 기존 스킬 효과를 그대로
   재사용할 수 있으면 이 단계는 생략한다.
2. 버프 이벤트를 재사용하려면(버프 모디파이어 경로) "버프_패시브" 시트의
   `buff_name` 컬럼에 등록한다. 스킬 효과 경로를 쓰려면 이 단계는 생략한다.
3. "스킬_패시브" 시트에 `trigger`(`PassiveSkillTrigger`),
   `target_type`(`PassiveSkillTargetType`), (버프 모디파이어 경로라면)
   `buff_id`, (스킬 효과 경로라면) `effect_0`/`effect_1` 등을 등록한다.
4. 캐릭터/에너미 시트의 `passive_skill_id` 컬럼에 등록한 id를 채운다.

### 필드 효과 추가

1. 새 효과 구현체가 필요하면 위 "스킬 효과 추가" 순서로 만들되,
   **`requires_holder_character: ClassVar[bool] = False`를 반드시 켠다** —
   기본값은 "시전자 필요"라 켜지 않으면 필드 효과에서 거부된다. 시전자의
   스탯·위치·진영을 읽는 효과라면 켜면 안 된다.
2. "스킬_패시브" 시트에 행을 추가하고 `target_type`을 필드 범위 값
   (`필드 아군 진영`/`필드 적군 진영`/`필드 전원`/`필드 사건 당사자`) 중
   하나로 채운다. 이 값이 그 행을 필드 효과로 만든다.
3. 거는 방법을 정한다: admin 전용이면 여기까지, 스킬로 걸면 스킬 시트의
   `field_effect_id_N`에 이 id를 채운다.

설정이 어긋나면 `[전투개시]` 시점에 admin DM으로 경고가 간다 — 전투를
세우지는 않으므로 경고를 놓치면 그 효과만 조용히 빠진다.
