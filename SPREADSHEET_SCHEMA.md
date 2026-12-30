# 스프레드시트 스키마 참고

[README.md](README.md)에 문서화된 "캐릭터"/"에너미"/"아이템"/"인벤토리"/의뢰
시트와 달리, 지금까지 컬럼 단위로 문서화되지 않았던 "버프"/"버프_패시브"/
"스킬_캐릭터"/"스킬_에너미"/"스킬_패시브" 시트의 컬럼과, 이 시트들의 컬럼값에
들어가는 클래스 이름·enum 값 목록을 정리한다.

로딩 코드: `app/bot/load_data.py`. 모델 정의: `app/battle/objects/buff/models.py`
(`BuffData`/`PassiveBuffData`), `app/battle/objects/skill/models.py`
(`SkillData`/`SkillEffectBase`), `app/battle/objects/passive_skill/models.py`
(`PassiveSkillData`).

모든 로딩 코드는 `gspread`의 `get_all_records()`(헤더 이름 기반 dict)로 행을
읽고, 시트에 쓰는 코드도 `header.index("컬럼명")`으로 위치를 동적으로 찾으므로
시트의 실제 컬럼 **순서**는 로딩/파싱에 영향을 주지 않는다. 다만 가독성을 위해
`description`(설명 텍스트)류 컬럼은 관례적으로 각 시트의 **가장 마지막**
컬럼에 둔다 — 새 컬럼을 추가할 때도 이 관례를 유지한다.

### 예외: 스킬_캐릭터 / 스킬_패시브의 `description`은 B열 고정

이 두 시트의 `description`만은 `id` 바로 다음, 즉 **항상 2번째 열(B)** 이다.
봇이 아니라 **바깥 스프레드시트**가 이 컬럼을 위치로 참조하기 때문이다 —
플레이어에게 공개하는 별도 스프레드시트의 "스테이터스"/"NPC 스테이터스"
워크시트가 `IMPORTRANGE` + `VLOOKUP`으로 스킬/패시브 설명을 끌어오는데,
`VLOOKUP`은 컬럼 이름이 아니라 몇 번째 열인지로 값을 고르므로 DB 시트 뒤쪽에
컬럼을 하나 추가할 때마다 설명이 엉뚱한 컬럼을 가리키며 깨졌다. `A2:B` +
인덱스 2로 고정해 두면 뒤쪽에 컬럼이 몇 개 늘어도 영향을 받지 않는다.

따라서 이 두 시트에 새 컬럼을 추가할 때는 **B열 뒤에** 넣는다. B열을 옮기거나
그 앞에 컬럼을 끼워 넣으면 바깥 시트의 수식이 다시 깨진다. 나머지 시트
("버프"/"버프_패시브"/"스킬_에너미" 등)는 바깥에서 참조하지 않으므로 위의
"마지막 컬럼" 관례를 그대로 따른다.

---

## 버프 시트 (`버프`)

`BuffData.from_dict()`가 읽는다. 실제 캐릭터에게 부여되는 일반 버프/디버프
전용이며, 아군·에너미 구분 없이 이 시트 하나를 함께 쓴다.

| 컬럼                                | 설명                                                                              |
|-----------------------------------|---------------------------------------------------------------------------------|
| `id`                               | 버프 id (고유)                                                                     |
| `buff_name`                        | **버프 클래스 이름** (`BuffBase` 구현체, [버프 클래스 참고](#버프-buffbase-클래스-참고)). 데이터클래스 필드명은 `buff_class_name`이지만 시트 컬럼명은 `buff_name`이다. |
| `duration_turn_value`              | 지속 턴 수. 비우면 `None`(턴 지속 없음)                                                     |
| `duration_count_value`             | 지속 횟수. 비우면 `None`(횟수 지속 없음)                                                     |
| `duration_count_deduct_condition`  | 횟수 차감 시점: `공격 시` / `피격 시` (`BuffCountDeductCondition`)                          |
| `value_type_0`                     | `정수` / `퍼센트`. **비우면 `value_0`은 무시되고 항상 0으로 처리된다** — 값이 필요 없는 순수 마커 버프는 비워둔다. 데이터클래스 필드명은 `value_type`(스킬 효과의 `value_type_N`과 이름을 맞추기 위한 시트 전용 0-index 접미사이며, `buff_name`/`buff_class_name`과 동일하게 시트 컬럼명과 필드명이 다르다). |
| `value_0`                          | 수치 (버프 클래스마다 의미가 다름 — 각 클래스 docstring 참고). 데이터클래스 필드명은 `value`                  |
| `value_1`                          | 두 번째 수치가 필요한 버프 전용(트레이드오프의 반대쪽 비율, 반격 비율과 다른 분담 비율, 임계값 등). 해석(퍼센트/정수)은 `value_type_0`이 아니라 각 버프 클래스가 고정으로 정한다. 대부분의 버프는 비워둔다(비우면 0). 데이터클래스 필드명은 `value_2` |
| `value_type_1`                     | `value_1`이 무엇을 의미하는지 사람이 읽기 위한 참고용 표기(`정수`/`퍼센트`) — 코드가 실제로 검증/분기하지는 않는다(`value_1`의 해석은 버프 클래스가 고정)                |
| `condition`                        | 적용 조건 클래스 이름 ([Condition 클래스 참고](#condition-클래스-참고)). 비우면 조건 없이 항상 적용            |
| `condition_value`                  | `condition`이 참조하는 정수값 (예: 퍼센트 임계값, 명수 등 — 조건 클래스마다 의미가 다름)                       |
| `type`                             | 버프 분류 (`BuffType`, [값 목록](#bufftype)). 어느 집계에 잡히는지를 정한다 — `버프`는 "자신에게 버프 보유" 조건, `디버프`는 "디버프 걸린 적" 조건과 디버프 해제의 대상이 되고, `기타`는 **어느 쪽에도 잡히지 않는다** |
| `max_stack`                        | 최대 적층 스택 수. 비우면 적층 불가(재부여 시 지속시간만 갱신, 스택은 그대로)                                 |
| `reference_buff_id`                | 다른 버프 id를 참조해야 하는 버프 전용 (스택 수 기반 대미지, 추가 증가분의 조건이 되는 디버프 등). 대부분의 버프에는 필요 없음. **코드가 특정 버프 id를 알아야 하는 경우는 반드시 이 컬럼을 거친다** — 구현체에 id를 박아 두면 시트만 봐서는 그 행이 쓰이는지 알 수 없어, 미사용 행 정리 때 조용히 깨진다 |
| `merge_across_givers`              | (선택, `TRUE`/`FALSE`) `TRUE`면 부여자가 달라도 대상당 한 인스턴스만 유지한다 — 다른 부여자가 다시 걸면 새로 쌓이지 않고 지속시간만 갱신된다. 비우면 `FALSE`(부여자마다 별개 인스턴스, 효과도 각각 적용). 도발처럼 부여자별로 따로 있어야 하는 버프에는 켜지 않는다 |
| `description`                     | 표시용 설명                                                                          |

지속시간(`duration_turn_value`/`duration_count_value`)을 둘 다 비우면 패시브
(영구) 버프가 된다.

## 버프_패시브 시트 (`버프_패시브`)

`PassiveBuffData.from_dict()`가 읽는다. "스킬_패시브" 시트가 기존 버프
이벤트를 재사용하는 "버프 모디파이어 경로" 전용의 축소판 — 지속시간/적층/
디버프 여부 개념이 없다(항상 켜져 있는 수정자로 취급).

| 컬럼                 | 설명                                                    |
|--------------------|-------------------------------------------------------|
| `id`                | 버프 모디파이어 id (고유)                                       |
| `buff_name`         | 버프 클래스 이름 (위 "버프" 시트와 동일한 `BuffBase` 구현체를 그대로 재사용)      |
| `value_type_0`      | `정수` / `퍼센트`. 데이터클래스 필드명은 `value_type`                    |
| `value_0`           | 수치. 데이터클래스 필드명은 `value`                                 |
| `value_1`           | 두 번째 수치가 필요한 버프 전용. "버프" 시트의 `value_1`과 동일한 목적/규칙. 데이터클래스 필드명은 `value_2` |
| `value_type_1`      | `value_1`의 참고용 표기(`정수`/`퍼센트`). "버프" 시트의 `value_type_1`과 동일 |
| `condition`         | 적용 조건 클래스 이름 (선택)                                      |
| `condition_value`   | `condition`이 참조하는 정수값                                  |
| `reference_buff_id` | 다른 버프 id 참조 (선택)                                       |
| `description`       | 표시용 설명                                                 |

## 스킬_캐릭터 / 스킬_에너미 시트

`SkillData.from_dict()`가 읽는다. 두 시트는 같은 스키마를 공유하며,
"스킬_캐릭터"는 캐릭터의 `skill_1_id`~`skill_N_id`가, "스킬_에너미"는
에너미의 `skill_1_id`~`skill_N_id`가 참조한다. "스킬_에너미" 시트 자체가
없으면 봇은 경고만 남기고 에너미 스킬 없이 로드한다.

두 시트의 컬럼 순서는 `description`의 위치만 다르다 — "스킬_캐릭터"는 `id`
다음 **B열**(위의 [B열 고정](#예외-스킬_캐릭터--스킬_패시브의-description은-b열-고정)
참고), "스킬_에너미"는 관례대로 가장 마지막 컬럼이다.

| 컬럼            | 설명                                                    |
|---------------|-------------------------------------------------------|
| `id`           | 스킬 id (고유)                                             |
| `description`  | 봇이 그대로 노출할 스킬 설명. **스킬_캐릭터에서는 B열 고정**(바깥 스프레드시트가 위치로 참조), 스킬_에너미에서는 마지막 컬럼 |
| `target_rule`  | 대상 규칙 클래스명 ([README.md#스킬-대상-규칙](README.md#스킬-대상-규칙) 참조) |
| `target_count` | 지정 가능한 대상 수 상한. 단 `SkillTargetRuleColumnRange`에서는 지정한 열 양옆으로 넓힐 열 수다(1 → 3열, 2 → 5열) — 입력은 열 1개로 고정. 열과 이름을 함께 받는 `SkillTargetRuleNamedWithColumn`/`SkillTargetRuleSummon`은 2 |
| `cost`         | 코스트                                                   |
| `keyword_mode` (선택, 스킬_캐릭터 전용) | 이 스킬에 키워드 보정("+")을 붙였을 때 무엇이 강해지는지 (`KeywordBoostMode`, [값 목록](#keywordboostmode)). **비우면 기존 동작** — 대미지가 나오는 스킬은 굴림에 "config" 시트의 `keyword_boost_skill_bonus`(기본 10)를 더하고, 대미지가 없는 스킬은 "+"를 거부한다. 값 소스가 공격 굴림·공격력·고정값이 아닌 대미지(소모한 스택 수 × 계수, 체력 비례 등)는 보정을 받지 않으며, 그런 대미지만 있는 스킬도 "+"를 거부한다 |
| `keyword_value` (선택, 스킬_캐릭터 전용) | `keyword_mode`별 보정치. `굴림 보정`에서만 생략 가능(생략 시 10). 단위는 모드가 정한다 — 아래 값 목록 참조 |
| `keyword_effect_index` (선택, 스킬_캐릭터 전용) | `수치 강화`/`버프 수치 강화`/`버프 스택 강화`가 어느 `effect_N`을 강화하는지(0~2). 비우면 0 |
| `paired_character_0`/`paired_character_1` (선택, 스킬_캐릭터 전용) | 합동 스킬의 짝 두 사람("캐릭터" 시트 `name`). 채우면 그 행은 합동 스킬이 되고, 캐릭터의 `skill_N_id`가 아니라 이 칸으로 사용 자격이 정해진다. 이름 비교는 공백과 끝의 `(테스트)`를 무시한다(bot_test 행도 같은 스킬을 쓴다). 비우면 일반 스킬. 시트에 없는 이름이나 짝이 한 명뿐인 행은 `[전투개시]` 때 admin DM으로 알린다([CLAUDE.md](CLAUDE.md#합동-스킬) 참고) |
| `is_joint_unlocked` (선택, 스킬_캐릭터 전용) | 체크박스(boolean, 기본값 미체크). 합동 스킬의 해금 여부. 미체크면 짝이 적혀 있어도 선언이 거부된다 |
| `effect_0`~`effect_2` (및 부속 컬럼) | 효과 최대 3개, [`effect_N` 컬럼 패턴](#effect_n-컬럼-패턴-스킬아이템-공용) 참조. `_N` 접미사가 붙은 부속 컬럼(`condition_N`, `reference_buff_id_N`, `ignores_taunt_N` 등)은 시트 안에서 실제로도 그 `effect_N` 바로 옆(다음 `effect_{N+1}` 앞)에 위치해야 한다 — 시트 뒤쪽에 따로 떨어뜨려 두지 않는다 |
| `is_revealed` (선택, 스킬_에너미 전용) | 체크박스(boolean). 체크 = 공개(설명 노출), 미체크(기본값) = 아직 블라인드. 에너미가 이 스킬을 PRE 페이즈에 처음 선언하면 봇이 자동으로 체크해 그 다음 선언부터 설명을 노출한다([CLAUDE.md](CLAUDE.md) 참고). 컬럼 자체가 없거나 스킬_캐릭터 시트에는 항상 공개로 처리된다. |
| `reveal_effect` (선택, 스킬_캐릭터 전용) | 체크박스(boolean, 기본값 미체크). 체크하면 이 스킬을 아군이 선언할 때도 에너미 PRE 선언처럼 `↳ {description}` 예고 줄이 붙는다. 스킬_에너미의 `is_revealed`와 달리 블라인드 처리는 없다 |
| `hide_result_lines` (선택) | 체크박스(boolean, 기본값 미체크). 체크하면 답글 **본문**에서 이 스킬이 만든 `▹ 대상 \| 결과` 줄을 전부 생략하고 헤더(+예고 줄)만 남긴다 — 수치는 계산식에 그대로 남으므로 정보는 잃지 않는다. 아군 전체를 한꺼번에 회복시키는 스킬처럼 대상 수만큼 줄이 불어나 본문이 길이 제한에 걸리는 경우에 쓴다(효과는 `description`에 이미 적혀 있어 줄마다 반복할 실익이 없다) |

## 스킬_패시브 시트 (`스킬_패시브`)

`PassiveSkillData.from_dict()`가 읽는다. 시트 자체가 없으면 봇은 경고만
남기고 패시브 스킬 없이 로드한다. 캐릭터/에너미 시트의 `passive_skill_id`
컬럼이 이 시트의 `id`를 참조한다.

**이 시트는 캐릭터 패시브와 [필드 효과](CLAUDE.md#필드-효과-fieldeffect)가
함께 쓴다.** `target_type`이 필드 범위 값(`필드 아군 진영`/`필드 적군 진영`/
`필드 전원`/`필드 사건 당사자`)이면 그 행은 캐릭터 패시브가 아니라 필드
효과다 — 캐릭터의 `passive_skill_id`에 넣으면 안 되고, `[필드효과/이름]`
커맨드나 `field_effect_id_N`으로 건다. 잘못 넣은
조합은 `[전투개시]` 시점에 admin DM으로 경고가 간다.

[부적](CLAUDE.md#부적-charmauracontainer)("아이템" 시트의 `passive_skill_id`)이
가리키는 행도 이 시트에 둔다. 부적은 라운드 시작 때 소지자 위치와 아이템 `range`로
범위를 정해 1턴짜리 버프로 걸므로 그 행의 `trigger`/`target_type`은 읽지
않고(필수 컬럼이라 아무 값이나 둔다), `effect_N`에는
`SkillEffectFieldStatOffset`/`SkillEffectRevivalCountFloor`/
`SkillEffectExtraStackBonus`/`SkillEffectNonStackerDamageBonus`처럼 버프가 걸린
동안 유지되는 효과만 쓴다. `SkillEffectRevivalCountFloor`는
`value_N`이 부활 횟수 하한이다.

| 컬럼                                 | 설명                                                                          |
|------------------------------------|-----------------------------------------------------------------------------|
| `id`                                | 패시브 스킬 id (고유)                                                              |
| `description`                       | 표시용 설명. **B열 고정**([B열 고정](#예외-스킬_캐릭터--스킬_패시브의-description은-b열-고정) 참고) |
| `trigger`                           | 발동 시점 (`PassiveSkillTrigger`, [값 목록](#passiveskilltrigger))                 |
| `target_type`                       | 효과 대상 범위 (`PassiveSkillTargetType`, [값 목록](#passiveskilltargettype))       |
| `buff_id`                           | (선택) "버프_패시브" 시트의 `id` — 버프 모디파이어 경로. `effect_0`/`effect_1`과 동시에 채울 수 있다 |
| `effect_0`~`effect_2` (및 부속 컬럼) | 효과 최대 3개(`MAX_PASSIVE_EFFECT_COUNT`), [`effect_N` 컬럼 패턴](#effect_n-컬럼-패턴-스킬아이템-공용) 참조 |

`buff_id`(버프 모디파이어 경로)와 `effect_N`(스킬 효과 경로)은 상호 배타적이지
않다 — 둘 다 채우면 서로 다른 `BuffApplyTiming`이 필요할 수 있어 내부적으로
역할별 버프 인스턴스로 나뉘어 등록된다 (`PassiveSkillWrapperBuff.create()`,
[CLAUDE.md#패시브-스킬-시스템](CLAUDE.md#패시브-스킬-시스템) 참고). `effect_N`
끼리도 평가 시점이 갈릴 수 있어(라운드 확정 전/후) 자동으로 한 번 더 나뉜다 —
시트에 적는 값은 달라지지 않는다.

---

## `effect_N` 컬럼 패턴 (스킬/아이템 공용)

"스킬_캐릭터"/"스킬_에너미"/"스킬_패시브"/"아이템" 네 시트 모두
`parse_skill_effect()`(`skill/models.py`)로 이 컬럼 묶음을 파싱한다. `N`은
효과 순번(스킬은 0~2, 패시브 스킬은 0~1, 아이템은 0 하나만).

| 컬럼                        | 설명                                                                          |
|---------------------------|-----------------------------------------------------------------------------|
| `effect_N`                 | 스킬 효과 클래스명 ([SkillEffectBase 클래스 참고](#skilleffectbase-클래스-참고))              |
| `value_source_N`           | 수치 산출 방식 (`ValueSourceType`, [값 목록](#valuesourcetype))                       |
| `value_N`                  | 수치 (계수/고정값 등, `value_source_N`과 조합해 해석)                                     |
| `value_type_N`              | `정수` / `퍼센트` / `버프` (`SkillValueType`)                                      |
| `buff_id_N` (스킬_캐릭터/스킬_패시브) 또는 `buff_name_N` (스킬_에너미) | 버프 부여 효과일 때 부여할 버프 id                              |
| `buff_add_timing_N`        | (선택) 에너미 스킬 전용, 버프가 언제 부여되는지 (`RoundPhaseType`, [값 목록](#roundphasetype)) |
| `target_override_N`        | (선택) 대상을 강제로 치환 — 현재 `자신`(`SkillTargetOverrideType.SELF`)만 지원               |
| `effect_apply_timing_N`     | (선택) 에너미 스킬 전용, 이 effect가 어느 페이즈에 적용되는지 (`RoundPhaseType`). 비우면 아군 스킬 동작(페이즈별 기본값) |
| `target_condition_N`        | (선택) **대상마다** 평가하는 조건 클래스명([버프 조건](#버프-조건-condition-클래스-참고)과 같은 목록). `condition_N`이 효과 전체를 켜고 끄는 것과 달리, 이미 정해진 대상 중 조건을 만족하지 않는 대상을 걸러낸다. 조건은 `holder` 자리에 각 대상을 넣어 평가하므로 `SelfHpBelowCondition`이 "그 대상의 체력이 N% 미만"이 된다 |
| `target_condition_value_N`  | (선택) `target_condition_N`에 넘길 수치 |
| `field_effect_id_N`         | (선택) `SkillEffectAddFieldEffect`/`SkillEffectRemoveFieldEffect` 전용. 올리거나 걷을 필드 효과의 id("스킬_패시브" 시트). `SkillEffectAddFieldEffect`는 `value_N`을 지속 턴 수로 읽고, 비우면 해제 전까지 유지되는 상시 효과로 건다 |
| `buff_stack_cap_N`          | (선택) 적층형 버프 부여/제거 시 한 번에 적용할 스택 상한                                        |
| `condition_N`               | (선택) 이 effect가 발동하는 조건 클래스명 ([Condition 클래스 참고](#condition-클래스-참고)). `ConsumedBuffStackCountCondition`은 예외적으로 지연 게이트(`gate_value_source`/`gate_value`)로 변환되어 커맨드 처리 중간값을 참조한다 |
| `condition_value_N`         | (선택) `condition_N`이 참조하는 정수값                                                |
| `reference_buff_id_N`       | (선택) 다른 버프 id를 참조해야 하는 효과 전용(예: holder가 보유한 다른 버프의 스택 수를 새 버프의 수치로 스냅샷). `BuffData.reference_buff_id`와 동일한 목적                |
| `required_target_buff_id_N` | (선택) 대상이 이미 보유하고 있어야 이 effect가 적용되는 버프 id(선행 디버프 존재를 요구하는 콤보용 게이트). `buff_id_N`(이 effect가 부여/조회하는 버프)과는 별개다 |
| `ignores_taunt_N`           | (선택) 체크박스(boolean, 기본값 미체크). 체크하면 이 effect가 만드는 대미지가 도발(`get_target_override`) 리다이렉트를 무시한다. 열 광역 target_rule(`SkillTargetRuleColumn`/`SkillTargetRuleAllyColumn`/`SkillTargetRuleColumnRange`)은 이 컬럼과 무관하게 항상 무시하도록 별도 처리되며, 이 컬럼은 개체 지정 등 그 외 target_rule에서 도발을 무시해야 할 때 쓴다(둘은 OR로 합쳐진다) |
| `ignores_defensive_buffs_N` | (선택) 체크박스(boolean, 기본값 미체크). 체크하면 이 effect가 만드는 대미지가 **대상 본인**이 보유한 ON_ACTION 버프(방어/반격/반사류, 예: `BuffGuardReflect`)를 전혀 발동시키지 않는다. 주로 `target_override=자신`인 자멸형 자기 대미지가 시전자 본인의 방어 패시브에 막혀 의도한 수치가 안 나오는 문제를 막는 용도. 같은 대상을 향한 다른 대미지 중 하나라도 이 컬럼이 미체크면 정상적으로 발동한다(OR로 합쳐짐) |

`effect_N` 컬럼이 비어 있으면 그 순번의 효과는 없는 것으로 처리된다(아이템은
`effect_0`이 비어 있으면 로드 자체가 실패한다).

---

## Condition 클래스 참고

`condition`/`condition_N` 컬럼에 넣는 클래스 이름 목록
(`app/battle/objects/buff/conditions.py`). `value`(스프레드시트의
`condition_value`)의 의미는 클래스마다 다르다.

| 클래스                                    | 참(True) 조건                                                          | `value` 의미        |
|----------------------------------------|------------------------------------------------------------------------|--------------------|
| `IsInSameColumnCondition`               | holder와 대상이 같은 열                                                    | (없음)              |
| `WasNotAttackedCondition`               | 직전 라운드에 holder가 공격받지 않음                                            | (없음)              |
| `SelfHpBelowCondition`                  | holder 체력 비율이 `value`% 미만                                           | 퍼센트 임계값          |
| `HolderHasBuffCondition`                | holder에게 패시브 아닌 버프가 1개 이상                                          | (없음)              |
| `TargetHasDebuffCondition`              | 대상에게 패시브 아닌 디버프가 1개 이상                                             | (없음)              |
| `AllyInSameColumnCondition`             | holder와 같은 열에 같은 진영(자신 제외)이 1명 이상                                  | (없음)              |
| `TargetAttackedHolderLastRoundCondition`| 직전 라운드에 대상이 holder를 공격함                                            | (없음)              |
| `HolderDidNotMoveThisTurnCondition`     | 이번 라운드 holder가 이동하지 않음(강제 이동도 이동으로 셈)                          | (없음)              |
| `HolderDeclaredMoveThisTurnCondition`   | 이번 라운드 holder가 스스로 이동함(이동 커맨드·자신을 옮기는 스킬. 밀어내기·끌어오기·admin 강제 이동은 세지 않음) | (없음)              |
| `HolderInEdgeColumnsCondition`          | holder가 전장 양 끝에서 `value`열 안쪽에 있음(2면 1·2·6·7열, 다열은 점유 열 중 하나라도) | 끝에서의 열 수        |
| `TargetAtLeastDistanceCondition`        | holder와 대상의 열 거리가 `value` 이상(다열은 가장 가까운 열 기준, 피격 시점 위치)       | 최소 거리           |
| `TargetDidNotMoveThisTurnCondition`     | 이번 라운드 대상이 이동하지 않음(강제 이동도 이동으로 셈)                              | (없음)              |
| `TargetAlreadyAttackedThisRoundCondition`| 이번 라운드에 holder가 그 대상에게 이미 대미지를 넣음(무효화된 타격은 세지 않음)            | (없음)              |
| `SameTargetAsLastRoundCondition`        | 직전 라운드에도 holder가 같은 대상을 공격함                                        | (없음)              |
| `SameTargetAsPreviousAttackCondition`   | 직전 라운드 또는 이번 라운드에 holder가 이미 그 대상을 공격함                            | (없음)              |
| `HealedNonSelfCondition`                | holder가 자신 외 대상에게 회복을 부여하는 상황                                      | (없음)              |
| `EnemyInRangeCountCondition`            | holder 사거리 내 적 수가 `value`명 이상                                       | 명수                |
| `AllyInRangeCountCondition`             | holder 사거리 내 아군(자신 제외) 수가 `value`명 이상                              | 명수                |
| `TargetIsInRangeCondition`              | 대상이 holder 사거리 내                                                    | (없음)              |
| `HolderWasAttackedCondition`            | holder가 이번 라운드에 피격함                                                 | (없음)              |
| `AllyInSameColumnWasAttackedCondition`  | 같은 열·같은 진영(자신 포함) 중 이번 라운드 피격자가 1명 이상                              | (없음)              |
| `TargetIsAllyCondition`                 | 대상이 holder와 같은 진영                                                   | (없음)              |
| `AllyInRangeWasAttackedCondition`       | 사거리 내·같은 진영(자신 포함) 중 이번 라운드 피격자가 1명 이상                             | (없음)              |
| `OtherAllyInRangeWasAttackedCondition`  | 사거리 내·같은 진영(자신 제외) 중 이번 라운드 피격자가 1명 이상                             | (없음)              |
| `OtherAllyInRangeWasAttackedLastRoundCondition` | 위와 같지만 **지난 라운드** 피격 기록 기준. 라운드 시작 트리거와 짝지어 쓴다(아래 주의) | (없음)              |

`ConsumedBuffStackCountCondition`은 이 표에 없다 — 스킬 효과의
`condition_N`에만 쓰는 특수 값으로, 일반 `Condition`이 아니라 파싱 시점에
지연 게이트(`gate_value_source`/`gate_value`)로 변환된다.

**"지난 라운드에 X였으면 이번 라운드 동안 버프"는 `trigger`를 `라운드 종료`가
아니라 `라운드 시작`으로 두고 `*LastRoundCondition`과 짝지어야 한다.** 라운드
종료 트리거로 부여한 버프는 같은 `on_round_end()` 호출 안에서 곧바로 턴이
한 번 차감되므로 지속시간을 1 크게 적어 보정해야 하는데, 그러면 시트 값과
스킬 설명이 한 턴씩 어긋나 읽는 쪽이 매번 이 규칙을 알아야 한다. 라운드 시작
트리거로 표현하면 지속시간을 설명 그대로 적을 수 있다.

---

## 버프(`BuffBase`) 클래스 참고

전체 목록과 효과는 [README.md#구현된-버프-목록](README.md#구현된-버프-목록)
참고.

## SkillEffectBase 클래스 참고

`effect_N` 컬럼에 넣는 클래스 이름 목록 (`app/battle/objects/skill/effects/`).

| 클래스                                            | 효과                                                              |
|-------------------------------------------------|-------------------------------------------------------------------|
| `SkillEffectDamage`                              | 대미지                                                              |
| `SkillEffectDamageReverse`                       | 시전자의 공격 속성과 반대 속성으로 대미지                                         |
| `SkillEffectDamageAndAddHolderBuff`              | 시전자에게 `buff_id_N`이 없을 때만 대미지를 입히고 시전자에게 `buff_id_N`을 건다. 아래 효과와 한 스킬에 함께 써 "없으면 쌓고, 있으면 터뜨린다"를 만든다 |
| `SkillEffectDamageAndConsumeHolderBuff`          | 시전자에게 `buff_id_N`이 있을 때만 그 버프를 걷고 대미지를 입힌다. 두 효과 모두 파트를 펼치기 전의 보유 여부를 보므로 한 번에 하나만 발동하고, `[스킬 - 스킬]`처럼 같은 커맨드의 앞 파트가 건 버프는 뒤 파트가 이어받는다. 적층형 버프에는 쓰지 않는다 |
| `SkillEffectDamageByTargetHpRatio`               | 대미지에 대상의 남은 체력 비율을 곱한다(50%면 × 0.5). 비율은 적용 순간의 체력으로 정하고 소수점 아래 둘째 자리까지 남기고 버리며(0.666… → 0.66), 같은 커맨드의 뒤 타격일수록 약해지고, 이 효과만으로는 대상을 쓰러뜨리지 못한다 |
| `SkillEffectHeal`                                | 회복                                                                |
| `SkillEffectMove`                                | 이동                                                                |
| `SkillEffectMoveWithHpCost`                      | 시전자가 스스로 이동하며 옮긴 열 1개당 체력을 `value_N`만큼 소모한다. `value_source_N`은 `상대의 현재 위치`(돌진)나 `입력 열`만 쓸 수 있다. 소모는 대미지가 아니라 그 자리에서 깎는 대가라 방어막·반사·부활 페널티를 받지 않고, 같은 스킬의 대미지보다 먼저 치러진다. 현재 체력이 소모할 체력(같은 커맨드의 키워드 보정 대가 포함) 이하이면 커맨드를 거부한다 |
| `SkillEffectAddBuff`                             | 대상에게 버프 부여                                                       |
| `SkillEffectAddBuffIfTargetHasReferencedBuff`    | 대상이 reference_buff_id 버프를 이미 보유하고 있을 때만 buff_id 버프 부여(선행 디버프 요구 콤보) |
| `SkillEffectAddBuffWithReferencedStackValue`     | holder의 reference_buff_id 버프 스택 수 × value%를 스냅샷한 수치로 buff_id 버프 부여. required_target_buff_id가 있으면 그 버프를 보유하고 아직 buff_id가 없는 대상에게만 |
| `SkillEffectAddColumnLockdown`                   | 지정한 열마다 `buff_id` 구역 디버프(`BuffColumnLockdown`)를 적 진영 전원에게 부여. 지정한 열이 서로 하나도 붙어 있지 않으면 구역의 만료 계수가 `value`%p 오른다. `SkillTargetRuleDistinctColumns`와 함께 쓴다 |
| `SkillEffectDamageConsumingHolderStack`          | 시전자의 `buff_id` 적층 버프를 전부 소모하고 공격 굴림 × (`value` + 소모한 스택 × 스택당 계수)% 대미지. 스택당 계수는 `buff_id` 버프 행의 `value_1`. 스택이 없어도 `value`%로 쓸 수 있다 |
| `SkillEffectAddBuffAtTargetColumn`               | 대상의 현재 위치(열)를 스냅샷한 수치로 buff_id 버프 부여(부여 이후 대상이 이동해도 이미 부여된 버프의 수치는 갱신되지 않음) |
| `SkillEffectAddBuffPerDamagedColumn`             | holder 기준 좌우 value열(자신의 열 포함) 중 이번 라운드에 아군이 피격된 **열의 개수**만큼 buff_id 스택 부여(한 열에서 여러 명이 맞아도 1스택). value는 수치가 아니라 반경. 패시브 전용 — 라운드 확정 후에 평가된다 |
| `SkillEffectRemoveDebuffs`                       | 대상의 패시브가 아닌 디버프를 전부 제거                                         |
| `SkillEffectAddBuffIfHolderHasTeamDamageReduction`     | 시전자가 `BuffTeamDamageReduction` 버프를 보유한 상태일 때만 대상에게 버프 부여                     |
| `SkillEffectShieldOrReflectIfTargetHasTeamDamageReduction` | 대상이 `BuffTeamDamageReduction` 버프 보유 시 `reference_buff_id_N` 버프를, 아니면 `buff_id_N` 버프를 부여. `reference_buff_id_N`을 비우면 항상 `buff_id_N`만 부여한다 |
| `SkillEffectConsumeStackForDamage`               | 시전자 자신의 적층형 버프 스택을 소모하며 그 소모량 × value%만큼 **고정 대미지**. 주는/받는 대미지 버프의 배율을 받지 않는다(부활 페널티 등 버프가 아닌 상시 메커니즘은 그대로 적용되고, 마법 저항은 적용되지 않는다) — "…만큼 최종 대미지가 고정으로 증가"류 항목용이기 때문 |
| `SkillEffectHealAndFillBuffStack`                | 적층형 버프의 여유 스택 수 × value%만큼 회복 + 시전자 스택을 즉시 최대치로 채움          |
| `SkillEffectDamageByDebuffStackTier`             | 대상의 적층형 디버프 스택 수(최대 5 기준 3단계)에 따라 대미지 계수/처리 방식이 갈림. 최대 스택 분기의 스택 제거는 대미지 **뒤에** 일어나, 터뜨리는 그 일격도 그 디버프를 조건으로 하는 패시브 보정을 받는다 |
| `SkillEffectSplashAlongPath`                     | 시전자의 원래 위치~주대상 위치 사이 열(출발 열과 도착 열 포함)에 대미지. 같은 열의 대상을 치면 그 열의 나머지 적이 맞는다. 다열 에너미는 경로와 겹친 열 수만큼 중복으로 맞고, 주대상은 도착 열에서만 빠진다(다열 주대상은 경로상 나머지 자기 열마다 맞는다). 주대상 위치는 아래 `상대의 현재 위치` 이동과 같은 착지 열이다 |
| `SkillEffectDashToColumn`                        | `SkillTargetRuleColumn`(`target_count` 1)으로 지정한 열로 시전자가 돌진하고, 출발 열부터 도착 열까지(양 끝 포함)의 모든 적에게 같은 계수의 대미지. 캐릭터가 없는 열도 지정할 수 있다. 돌진 거리는 시전자 사거리 이내여야 하고 제자리 지정은 거부한다. 도발은 적용되지 않는다. 에너미 스킬이면 `effect_apply_timing`을 비워 두면 행동 선언 때 이동하고 정산 때 선언 직전 위치 기준 경로로 대미지를 주며, `적 공격 정산`으로 두면 정산 때 이동과 대미지를 함께 처리한다. 다열 적은 경로와 겹친 열 수만큼 맞는다 |
| `SkillEffectExtraStackBonus`                     | 필드 효과·부적 전용 상시 상태. 범위 안의 캐릭터가 적층형 버프/디버프를 부여할 때마다(스킬·패시브·아이템 모두) `value_N`스택을 더 쌓는다. 예전 이름 `SkillEffectStackSkillBonus`도 당분간 읽힌다 |
| `SkillEffectNonStackerDamageBonus`               | 필드 효과·부적 전용 상시 상태. 범위 안의 캐릭터 중 적층형 버프/디버프를 부여하거나 참조하는 스킬·패시브가 하나도 없는 캐릭터는 기본 공격·스킬 대미지가 `value_N`% 증가한다(아이템·반격·고정 대미지 제외). 계산식에는 이 효과를 건 필드 효과·부적의 이름으로 표시된다. 예전 이름 `SkillEffectPlainSkillDamageBonus`도 당분간 읽힌다 |
| `SkillEffectSuppressPassives`                    | 필드 효과 전용 상시 상태. 걸려 있는 동안 범위 안 캐릭터의 패시브 스킬("스킬_패시브" 시트, 버프_패시브 경로 포함)이 발동하지 않는다. 걷히면 다음 트리거부터 다시 발동한다. 패시브가 이미 부여해 둔 버프는 걷지 않는다. `value_N`은 읽지 않는다 |
| `SkillEffectSummon`                              | `SkillTargetRuleSummon`으로 지정한 열에, 지정한 "에너미" 시트의 캐릭터를 시전자 진영으로 소환. 최대 체력과 시트의 스킬·패시브로 들어오고(앞서 쓰러진 소환물도 다시 부를 수 있다) 코스트는 가득 찬 상태라 같은 라운드에 바로 행동할 수 있다. 이동과 같은 시점에 처리돼 에너미 스킬이면 행동 선언 때 바로 나타난다. 이미 필드에 있거나, "에너미" 시트에 없거나, 그 열에 자리가 없으면 커맨드 전체를 거부한다. 본 전투 전용 |

---

## 관련 Enum 값 목록

### ValueSourceType

`value_source`/`value_source_N` 컬럼에 넣는 값 (`app/battle/objects/define.py`).

| 값                        | 의미                          |
|--------------------------|-----------------------------|
| `고정값`                    | 정해진 수치 그대로                   |
| `공격력`                    | 캐릭터의 공격력 스탯                  |
| `공격 굴림값`                 | `nd6(마일스톤N, 공격력)` 주사위 굴림 결과 |
| `합동 공격 굴림 합`             | 합동 스킬 전용. 시전자의 `공격 굴림값`에 짝의 `nd6(마일스톤N, 공격력)`을 더한 값. 짝의 공격력에는 공격력 버프가 얹히지 않는다 |
| `사거리`                    | 캐릭터의 사거리 스탯                  |
| `최대 체력`                  | 캐릭터의 최대 체력 스탯                |
| `턴당 코스트`                 | 캐릭터의 턴당 코스트 스탯               |
| `자신의 현재 체력`              | 시전 시점 시전자의 현재 체력             |
| `자신의 현재 위치`              | 시전 시점 시전자의 열 위치              |
| `상대의 현재 체력`              | 시전 시점 대상의 현재 체력              |
| `상대의 최대 체력`              | 대상의 최대 체력 스탯                 |
| `상대의 현재 위치`              | 시전 시점 대상의 열 위치. 이동 효과(돌진)에 쓰면 대상 뒤에 그 대상이 걸친 열 하나를 덧붙여(`[스킬명/대상/4열]`) 그 열로 들어갈 수 있고, 생략하면 기준 위치(가장 왼쪽 열)로 들어간다. 사거리는 이동 전 위치에서 그 착지 열까지로 본다 |
| `해당 공격으로 입힌 대미지`         | 같은 커맨드에서 이 공격이 실제로 입힌 대미지    |
| `해당 행동으로 부여한 회복량`        | 같은 커맨드에서 이 행동이 실제로 부여한 회복량   |
| `해당 행동으로 소모한 버프 스택 수`     | 같은 커맨드에서 소모한 버프 스택 수 (스택 제거) |
| `해당 행동으로 증가한 버프 스택 수`     | 같은 커맨드에서 증가한 버프 스택 수         |
| `참조 버프의 현재 스택 수`         | `reference_buff_id`가 가리키는 버프의 현재 스택 수 (스택 소모 없음) |
| `공격자 방향으로`                | 이동 효과 전용 — 공격자 쪽으로 이동        |
| `공격자 반대 방향으로`             | 이동 효과 전용 — 공격자 반대쪽으로 이동      |
| `지정한 열`                  | 이동 효과 전용 — 입력으로 지정한 열로 이동    |

### SkillValueType / ValueType

`value_type`/`value_type_N` 컬럼: `정수` / `퍼센트` / `버프`(`SkillValueType`만
해당, 이동 효과 등에서 버프 대상 지정에 씀). 버프 시트의 `value_type`은
`ValueType`으로 `정수`/`퍼센트`만 지원한다.

### BuffType

"버프" 시트의 `type` 컬럼. "이로운가 해로운가"가 아니라 **다른 효과가 이 버프를
집계 대상으로 삼는가**를 정한다.

| 값 | 의미 |
|---|---|
| `버프` | `HolderHasBuffCondition`("자신에게 버프가 있을 때")의 집계 대상 |
| `디버프` | `TargetHasDebuffCondition`("디버프가 걸린 적")의 집계 대상이자 `SkillEffectRemoveDebuffs`로 지워지는 대상 |
| `기타` | 어느 집계에도 잡히지 않고 디버프 해제로도 지워지지 않는다 |

서사상 명백히 해로운 효과여도 `기타`가 맞을 수 있다. 대상을 유도하는 디버프를
`디버프`로 두면 "디버프가 걸린 적에게 주는 대미지 증가" 계열이 탱커가 유도를
거는 것만으로 켜져, 그 증폭이 노린 콤보(아군이 깔아 둔 디버프와의 시너지)와
무관하게 상시 발동한다. 해제할 수 없는 적층 마커도 같은 이유로 `기타`다.

### KeywordBoostMode

"스킬_캐릭터" 시트의 `keyword_mode` 컬럼(드롭다운 소스: `enum` 시트
`KeywordBoostMode` 열). 스킬 하나에 한 가지만 지정한다.

| 값 | `keyword_value` 단위 | 효과 |
|---|---|---|
| `굴림 보정` | 정수(생략 시 10) | 대미지·회복 굴림에 정수를 더한다. 배율보다 먼저 더해져 배율 보정을 함께 받는다. 효과를 가리지 않고 스킬 전체에 걸리되, 값 소스가 공격 굴림·공격력·고정값인 항목에만 더한다 |
| `수치 강화` | `keyword_effect_index` 효과의 `value_type_N`을 따름 | 퍼센트 효과면 **계수에 %p를 더하고**(130% + 30 → 160%, 배율을 한 번 더 곱하지 않는다), 정수 효과면 그 수치에 정수를 더한다 |
| `버프 수치 강화` | 정수 | 부여할 버프의 수치(버프 시트 `value_0`)에 더한다 |
| `버프 스택 강화` | 정수 | 한 번에 쌓이는 스택 수에 더한다 |
| `대상 추가` | 정수(추가 대상 수) | "+"를 붙였을 때만 `target_count`를 그만큼 늘려 대상을 더 지정할 수 있다 (`[스킬명+/대상A/대상B]`) |

설정이 조합상 동작할 수 없으면(`대상 추가`인데 `target_rule`이 입력을 받지
않는 규칙, 버프를 부여하지 않는 효과에 `버프 *` 모드, 존재하지 않는
`keyword_effect_index` 등) `[전투개시]` 시점에 admin에게 DM으로 경고가 간다 —
전투 자체는 그대로 시작되고, 그 스킬만 보정 없이 동작한다.

### BuffCountDeductCondition

`duration_count_deduct_condition` 컬럼: `공격 시` / `피격 시`.

### SkillTargetOverrideType

`target_override_N` 컬럼: `자신`(`SELF`)만 지원.

### RoundPhaseType

`buff_add_timing_N`/`effect_apply_timing_N` 컬럼(에너미 스킬 전용):
`적 행동 선언` / `아군 행동` / `적 공격 정산` / `라운드 종료`.

### PassiveSkillTrigger

"스킬_패시브" 시트의 `trigger` 컬럼: `전투 시작` / `라운드 시작` / `라운드 종료`
/ `행동 시` / `적 이동 시` / `적 후행 시` / `아군 피격 시` /
`사거리 내 아군 피격 시`.

`행동 시`는 보유자가 공격하거나 스킬을 쓸 때만이다 — 보유자가 맞거나 회복을
받는 쪽일 때는 `effect_N`이 발동하지 않는다.

일반 버프의 `BuffApplyTiming`과 비슷하지만 완전히 같은 목록은 아니다 — 값
표기도 일부 다르고(예: `전투 시작` vs `전투 시작 시`), `사거리 내 아군 공격 시`
(`ALLY_IN_RANGE_ATTACKED`)는 패시브 스킬 트리거로 아직 제공되지 않는다.

### PassiveSkillTargetType

"스킬_패시브" 시트의 `target_type` 컬럼.

**캐릭터 패시브용** (보유자를 기준으로 상대적인 범위를 잡는다): `자신` /
`같은 열 아군` / `자신을 포함한 같은 열 아군` / `자신을 포함한 좌우 1열 아군` /
`전체 아군` / `공격자 또는 대상` / `체력 최저 아군`.

**필드 효과용** (보유자를 보지 않는다 — 이 값을 쓰면 그 행은 캐릭터 패시브가
아니라 [필드 효과](CLAUDE.md#필드-효과-fieldeffect)다): `필드 아군 진영` /
`필드 적군 진영` / `필드 전원` / `필드 사건 당사자`. 앞의 셋은 **절대 진영**
기준이라 보스가 자기 진영을 강화하는 필드 효과는 `필드 적군 진영`이다.
반응형 트리거에서는 이 값이 "누구의 사건에 반응하는가"도 함께 정하며,
`필드 사건 당사자`는 진영을 가리지 않고 사건을 일으킨 캐릭터만 대상으로
삼는다.
