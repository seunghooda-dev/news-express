# Gemini 요청 시간 제한 (2026-12-08)

## 배경

- 12-08 15:00 서버 회차가 '16/18 완도군청 보도자료 초안 변환 중'에서 15:21~15:42 21분 동안 진행 표시가 멈췄다.
- 설치된 google-genai 2.4.0은 `HttpOptions.timeout` 기본값이 None이고, 요청마다 `timeout=None`을 httpx에 넘긴다
  (`google/genai/_api_client.py`의 `build_request(..., timeout=http_request.timeout)`). 즉 시간 제한이 없다.
  응답이 멎으면 초안 변환이 끝나지 않고, 같은 스레드인 정시 수집·유지보수 전체가 멈춘다.

## 결정

| 항목 | 내용 |
|---|---|
| 제한 | `GEMINI_REQUEST_TIMEOUT_MS = 120_000`(요청 하나당 120초). 단위는 밀리초다(HttpOptions 규약). |
| 적용 | 초안 생성(`_generate_gemini_draft`)과 웹 다듬기(`_generate_gemini_refinement`)의 `genai.Client` 둘 다. |
| 근거 | 다듬기는 웹 요청 안에서 돌고 gunicorn `--timeout 180`이라 그보다 짧아야 한다. 초안 한 건은 보통 수십 초다. |
| 시간 초과 시 | 기존 예외 경로를 그대로 탄다 — 다음 모델 후보를 시도하고, 모두 실패하면 '초안 생성 대기'로 기록돼 재처리된다. |

## 검증

1. `genai.Client` 생성 인자를 가로채 두 경로 모두 `http_options.timeout == GEMINI_REQUEST_TIMEOUT_MS`인지 본다.
2. 제한이 0보다 크고 150초 이하(gunicorn 제한 안)인지 본다.
3. 기존 테스트 전부 통과.
