# Gemini 한도 초과를 문구가 아니라 예외 속성으로 판정 (2026-12-10)

## 배경

- 12-10 18:26 Gemini 대기열 처리 한 번에 초안 19건이 실패했다(실패 3 → 22건). 화면 문구는
  'Gemini 처리 가능 시간이 지나면 다시 시도합니다. 원문 난이도에 맞는 모델을 모두 시도했고…'다. 이 문구는
  `writer._summarize_gemini_error`가 429·RESOURCE_EXHAUSTED·quota일 때만 내는 문장이다. 즉 한도 초과였다.
- 그런데 대기(쿨다운)가 걸리지 않았다(`gemini_cooldown_active: false`). `service._draft_rows`는
  `_is_gemini_quota_message(str(exc))`로 판정하는데, 이 함수가 찾는 '429'·'quota'·'요청 한도'가 위 문장에 없다.
  2026-07-09 3284230('Refine Gemini wait messaging')에서 작성기 문구를 'Gemini 요청 한도가 찼습니다…'에서 바꾼 뒤로
  다섯 달 동안 한도 초과가 감지되지 않았다. 그래서 한도가 찬 상태로 남은 원문마다 모델 2개씩 계속 요청했고,
  실패 종류도 `quota`가 아니라 `generation_error`로 기록됐다.
- 기존 테스트는 가짜 오류를 옛 문구('Gemini 요청 한도가 찼습니다.')로 만들어 통과하고 있었다.
- 웹 수동 다듬기(`GeminiRefineError`)도 같은 판정을 써서 같은 문제가 있다.

## 결정

| 항목 | 내용 |
|---|---|
| 속성 | `GeminiDraftError`·`GeminiRefineError`에 `quota: bool`(기본 False)을 둔다. 작성기는 마지막 오류에 `_is_gemini_quota_error`를 적용해 채운다. |
| 판정 | 받는 쪽(`service._draft_rows`, `web` 다듬기)은 `exc.quota or _is_gemini_quota_message(str(exc))`로 판정한다. 문구 판정은 그대로 둬서 다른 경로의 옛 문구도 계속 잡는다. |
| 사용자 문구 | 바꾸지 않는다. |

## 검증 (테스트 먼저)

1. 실제 `generate_draft`를 거쳐 429가 나면(가짜 `_generate_gemini_draft`), 원문 3건 중 첫 건에서 멈추고 쿨다운이 걸리며 3건 모두 대기로 남는다. 고치기 전에는 3건 모두 모델 2개씩 요청했다.
2. 작성기 예외의 `quota`가 429면 True, 503이면 False이고, 다듬기 예외도 429면 True다.
3. 기존 테스트 전부 통과.
