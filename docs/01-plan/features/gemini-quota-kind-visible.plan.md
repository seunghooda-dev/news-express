# Gemini 한도 초과 종류(일일·분당)를 안내에 드러내기 (2026-12-11)

## 배경

- 2026-12-10 18:26(한국 시간)부터 12-11 06:15까지 Gemini가 계속 429(RESOURCE_EXHAUSTED)를 돌려줘 원문 26건이
  초안을 기다린다. 30분 대기 뒤 한 건씩 다시 시도해도 계속 막혔다.
- 운영 화면과 healthz에는 'Gemini 처리 가능 시간이 지나면 다시 시도합니다'만 남는다. 분당 한도인지, 무료 등급 일일
  한도인지 알 수 없다. 원본 오류는 Render 로그에 240자로 잘려 남아, quotaId가 잘릴 수 있다.
- 로컬 .env 키로 진단 호출을 하려 했으나 자동 모드 분류기가 막았다. 서버가 스스로 남기게 해야 한다.
- 공식 문서(ai.google.dev/gemini-api/docs/rate-limits): 한도는 프로젝트 단위이고, 일일 요청 한도(RPD)는 미국 태평양
  시간 자정에 초기화된다(한국 시간 오후 5시, 서머타임 중엔 오후 4시).
- google-genai 2.4.0 `APIError`의 `str(exc)`는 `"{code} {status}. {응답 JSON}"`이다. 응답 JSON의
  `QuotaFailure.violations[].quotaId`(예: `GenerateRequestsPerDayPerProjectPerModel-FreeTier`)와 `quotaValue`가 들어 있다.

## 결정

| 항목 | 내용 |
|---|---|
| 판정 | writer가 429 오류 문자열에서 `PerDay`·`PerMinute`·`FreeTier`·첫 `quotaId`·`quotaValue`를 읽는다. 시도한 모든 모델이 일일 한도로 막혔을 때만 '일일 한도'로 본다. |
| 전달 | `GeminiDraftError`·`GeminiRefineError`에 `daily_quota`(bool)와 `quota_detail`(예: '무료 등급 일일 한도 · GenerateRequestsPerDayPerProjectPerModel-FreeTier · 20')을 더한다. 오류 메시지 끝에도 붙여 `draft_generation_failures`에 남긴다. |
| 안내 | 자동 초안 대기 안내와 쿨다운 사유(healthz `gemini_cooldown_reason`)에 한도 종류를 적는다. 일일 한도면 '한도는 한국 시간 오후 4~5시(미국 태평양 자정)에 초기화' 안내를 붙인다. |
| 대기 시간 | 바꾸지 않는다(30분). 쿨다운은 수동 다듬기까지 막고 앞당겨 풀 방법이 없다. 초기화 시각까지 걸면 결제를 올려도 최대 11시간 멈춘다. 429는 사용량에 잡히지 않아 30분마다 한 번 확인하는 비용은 없다. |
| 범위 밖 | 결제·요금제 변경은 사용자 결정. 이 변경은 원인을 보이게 할 뿐 한도를 늘리지 않는다. |

## 검증 (테스트 먼저)

1. 두 모델 모두 실제 `google.genai.errors.ClientError(429, 일일 한도 응답)` → `GeminiDraftError.daily_quota is True`,
   메시지에 '일일 한도'와 quotaId·한도값이 있다.
2. 분당 한도 응답 → `daily_quota is False`, 메시지에 '분당 한도'.
3. 한 모델은 503, 다른 모델은 일일 한도 → `daily_quota is False`.
4. `draft_pending_releases`가 일일 한도로 멈추면 대기 안내에 '일일 한도'와 초기화 안내가 있고, 쿨다운 사유가
   'Gemini 일일 한도 소진'이며, 실패 기록에 quotaId가 남는다. 기존 한도 초과 테스트는 그대로 통과한다.
