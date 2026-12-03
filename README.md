# KAIA 기업진단리포트 자동 생성

> **포트폴리오 공개본 안내**
> (사)초기투자액셀러레이터협회(KAIA)에서 매니저로 일하며 만든 기업진단리포트 자동 생성 프로그램의 공개본입니다.
> **성과: 리포트 1편 작성 시간 24시간 → 30분, 디딤돌 배정 기업 121개사 전체 리포트 작성·사업 제출 완료**
>
> 외부에 공개할 수 없는 자료는 이 저장소에서 뺐습니다.
> - 실제 투자심사의견서·멘토링 일지 원문, 그리고 그 원문에서 추출한 선례 카드 558장과 검색 라벨
>   (`data/reviewer_precedents/cards.jsonl`은 합성 샘플 4장으로 바꿨습니다)
> - 협회 내부 양식(`templates/hwp/official_form.hwp`)과 내부 검토 문서
>
> 그래서 실제 선례 카드 수를 전제로 한 일부 테스트(`test_tool_stores`, `test_portable_search`)와 표준양식 테스트(`test_hwp_form`)는 이 공개본에서 통과하지 않습니다.
> 골든셋, 테스트 픽스처, 목업 DB는 모두 합성 데이터입니다.

스타트업 제출 자료에서 투자사용 **기업진단리포트 초안**을 만들고, 담당자가 검토·승인해 내보내는 프로그램.

숫자는 규칙 기반으로 계산하고(모델이 지어내지 않는다), 서술은 **성향이 다른 심사역 5명의 패널**이 쓴다. 초안은 사람이 검토하기 전에는 나가지 않는다.

## 심사역 에이전트만 보려는 경우

→ **[`docs/reviewer_panel_handoff.md`](docs/reviewer_panel_handoff.md)부터 읽으세요.**

다른 리포트 생성기에 심사역 패널을 붙이려는 사람을 위한 문서다. 가장 빠른 경로는 코드 통합 없이 **스킬 폴더 하나를 복사**하는 것:

```
python scripts/build_reviewer_kit.py --out <상대 저장소>/.claude/skills
```

5개 성향 + 선례 558장 + 단독 검색기가 담긴 `reviewer-panel/` 스킬이 만들어진다. 받는 쪽은 설치할 패키지가 없다(표준 라이브러리만 쓴다).

## 설치

```
python -m venv .venv
.venv\Scripts\pip install -e .
copy .env.example .env        # LLM_PROVIDER=claude_cli 가 기본
```

`claude_cli` 백엔드는 설치된 Claude Code CLI를 구독 인증으로 쓴다(별도 API 크레딧 불필요). `kaia-report check`로 백엔드·키·DART 연결 상태를 먼저 확인한다.

## 쓰는 법

```
kaia-report generate --excel <입력.xlsx>     # 초안 + 체크리스트 + 출처 파일 + 감사 기록
kaia-report submit   --run-id <id>           # 담당자 검토 큐로
kaia-report approve  --run-id <id>           # 승인 → released/
kaia-report verify   --run-id <id>           # 승인 이후 변경 여부
```

리포트 1편 = 모델 호출 13회(공통 리서치 1 + 1차 5 + 2차 5 + 종합 + 팩트체크), 구독 기준 25~35분.

## 문서

| 문서 | 내용 |
|---|---|
| [`docs/reviewer_agent_overview.html`](docs/reviewer_agent_overview.html) | **구조와 기능 한눈에** (그림 포함, [md 버전](docs/reviewer_agent_overview.md)) — 처음 보는 사람은 여기부터 |
| [`docs/reviewer_agent_architecture.html`](docs/reviewer_agent_architecture.html) | **프로그래밍 구조** — 레이어, 호출 경로, 핵심 타입, 확장 지점 (코드를 고칠 사람용) |
| [`docs/reviewer_panel_handoff.md`](docs/reviewer_panel_handoff.md) | 심사역 패널을 다른 프로젝트로 가져가는 법 (경로 A/B/C) |
| [`docs/reviewer_panel_current_state.md`](docs/reviewer_panel_current_state.md) | 패널 구조·성향별 근거·측정 이력·알려진 한계 |

## 측정

품질은 추측하지 않고 잰다. 프롬프트나 성향을 고쳤으면 고치기 전후를 비교한다.

```
python scripts/eval_precedent_search.py      # 선례 검색 적중률 (모델 호출 없음, 수 ms)
python scripts/run_r1_ab.py --dry            # 1차 판단 A/B 실행기 (케이스당 약 $2)
pytest -q                                    # 902 테스트, 네트워크 호출 0
```

측정 결과는 `data/eval_runs/r1.jsonl`에 한 줄씩 쌓인다.

## 알아둘 것

- **실제 KAIA 제출 자료로 검증한 적이 없다.** 지금까지의 검출률은 전부 합성 케이스 기준이다.
- 쿼터가 바닥나는 구간에서 심사역이 응답을 못 받고 탈락한다. 완주 4명 미만인 측정은 기록되지 않고 재시도된다.
