# Claude Batch API 대량 생성 (Issue #179)

`src/story/batch.py` 는 기존 스토리 프롬프트 파이프라인(템플릿 스켈레톤 + 연구 카드 자동 주입 + `prompt_builder`)으로 요청을 만들어
Claude **Message Batches API** 로 대량 생성합니다. Batch API 는 표준 Messages API 대비 **입력/출력 모두 50% 가격**이며,
대부분 1시간 이내, 최대 24시간 안에 처리됩니다.

## 1. 명령

| 명령 | API 호출 | 비용 | 설명 |
|------|----------|------|------|
| `estimate --samples N --count M [--budget USD]` | Messages API N회 | 표준가 N편 | 샘플을 실제 생성해 편당 토큰을 측정하고 M편 배치 비용을 예측 |
| `submit --count M --dry-run` | 없음 | 0 | `BATCH_DIR/dry-run-<ts>/requests.jsonl` 에 요청만 기록 (API 키 불필요) |
| `submit --count M` | Batch 생성 1회 | 배치가 50% | 배치 제출 + `BATCH_DIR/<batch_id>/manifest.json` 기록 |
| `status <batch_id>` | 조회 | 0 | `processing_status`, 요청별 카운트 |
| `collect <batch_id> [--wait] [--interval 60]` | 결과 다운로드 | 0 | 성공 결과를 `OUTPUT_DIR/<batch_id>/story-NNNNN.md` 로 저장 |

실행: `poetry run python -m src.story.batch <명령> ...` — 결과 리포트는 JSON 으로 stdout 에 출력됩니다.

`collect` 는 멱등입니다. manifest 의 `collected` 에 있는 `custom_id` 는 다시 쓰지 않으므로 여러 번 실행해도 됩니다.
실패(`errored`/`expired`/`canceled`/거절)는 manifest 의 `failed` 와 리포트에 사유와 함께 남습니다. 결과는 생성 후 29일간 조회 가능합니다.

## 2. 환경 변수

| 변수 | 기본값 | 설명 |
|------|--------|------|
| `ANTHROPIC_API_KEY` | (필수, `--dry-run` 제외) | SDK 가 환경에서 직접 읽음. 코드/파일에 하드코딩 금지 |
| `CLAUDE_MODEL` | `claude-opus-5-5` | 단건/배치 공통 모델 |
| `CLAUDE_EFFORT` | (비어 있음 → 모델 기본값, Opus 5.5 는 `medium`) | `low`/`medium`/`high`/`xhigh`/`max`. `output_config.effort` 로 전송. **Sonnet 4.5 / Haiku 4.5 등 구형 모델은 이 값을 거부하므로 비워 둘 것** |
| `MAX_TOKENS` | `16000` | 응답 최대 토큰. Opus 5.5 는 thinking 이 항상 켜져 있어 thinking 토큰도 여기에 포함됨. 8192 이하는 잘림 위험 |
| `TEMPERATURE` | `0.8` | 구형 모델에만 전송. Opus 4.7+, 5.x 계열, Fable, Mythos 에는 자동으로 생략 (보내면 400) |
| `OUTPUT_DIR` | `data/novel` | 결과 저장 루트 |
| `BATCH_DIR` | `data/batches` | manifest / dry-run 요청 파일 위치 |

## 3. 비용 계산

- 가격표: `src/story/batch.py` 의 `PRICING_PER_MTOK` (표준가, USD / 1M tokens). 배치 = 표준가 × `BATCH_DISCOUNT`(0.5)
- 기준 시점 가격 (2026-11 기준): Opus 5.5 $4 / $20, Sonnet 5.5 $2 / $10, Haiku 5.5 $0.10 / $0.50
- `estimate` 리포트 필드
  - `avg_input_tokens`, `avg_output_tokens`: 샘플 평균 (출력에는 thinking 토큰 포함)
  - `cost_per_story_usd.messages_api` / `.batch_api`
  - `projected_batch_cost_usd`: `batch_api × --count`
  - `stories_within_budget`: `--budget` 지정 시 예산 내 편수
  - `truncated_samples`: `stop_reason == max_tokens` 인 샘플 수. 0 이 아니면 `MAX_TOKENS` 를 올릴 것
- `collect` 리포트의 `cost_this_run_usd` 와 각 `_metadata.json` 의 `cost_usd` 는 실제 응답 usage 기준 배치 가격입니다.
- 가격표는 하드코딩 값이므로 실제 청구액은 Console 의 Usage 화면으로 확인하세요.

## 4. 단건 경로와의 차이

| 항목 | 단건 (`generate_horror_story`) | 배치 |
|------|-------------------------------|------|
| 편당 Claude 호출 | 2회 이상 (본문 + 의미 요약 + 선택적 CK 추출) | 1회 (본문만) |
| 유사도 관찰 / Story CK 추출 | 실행 | 미실행 |
| 썸네일 생성 | `save_story` 에서 실행 | 미실행 (`thumbnail: ""`) |
| 파일명 | `story-<timestamp>.md` (초 단위, 같은 초 충돌 가능) | `<batch_id>/story-NNNNN.md` |
| 연구 카드 주입 | 실행 | 실행 (동일 로직) |

## 5. 제약

- 서버 사이드 refusal `fallbacks` 는 Batch API 에서 사용할 수 없습니다. 거절된 편은 `failed` 에 `refused (category: ...)` 로 기록됩니다.
- 배치당 최대 100,000 요청 / 256MB.
- 프롬프트 캐싱은 적용하지 않았습니다. 시스템 프롬프트가 템플릿마다 달라 캐시 최소 길이에 못 미칩니다.
