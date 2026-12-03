---
name: vc-update
description: Keep docs/reviewer_panel_current_state.md (심사역 패널 현황 문서) in sync with the reviewer agent. Use this whenever the user types /vc-update, AND proactively after any meaningful change to the 심사역 에이전트 - persona JSON files, reviewer prompts or PROMPT_VERSION, the panel flow (round 1/2, synthesis, fact-check), precedent cards, reviewer lookup tools or their skills, the claude_cli provider behaviour reviewers depend on, or a new measurement of reviewer quality (golden set, A/B runs). Also use it when the user asks to "현황 문서 최신화", "심사역 업데이트 반영", or wants the reviewer status doc to match the code. This is a developer skill for this repo - it is not one of the reviewer lookup tools.
---

# vc-update: 심사역 현황 문서 최신화

`docs/reviewer_panel_current_state.md`는 심사역 패널을 다시 검토할 때 가장 먼저 읽는 문서다. 코드와 어긋나면 다음 사람이 틀린 전제로 판단하게 되므로, 심사역에 의미 있는 변경이 생길 때마다 이 문서를 맞춘다.

## 무엇이 "의미 있는 변경"인가

반영한다:
- 페르소나 추가·삭제·`active` 변경, `profile`/`focus_points`/`example_judgments` 수정, 근거 문서 수 변화
- 심사역 프롬프트 문구나 `PROMPT_VERSION` 변경, 근거 범주(`EVIDENCE_CATEGORIES`)·검증 규칙 변경
- 패널 흐름 변경: 라운드 구성, 도구 허용 범위, 실패 처리, 호출 수·비용 구조
- 선례 카드 추가·재생성, 검색 방식 변경
- 조회 도구나 그 스킬의 추가·변경, 심사역이 기대는 `claude_cli` 동작(턴 한도, 웹검색 허용, 타임아웃 등)
- 심사역 품질을 잰 새 측정 결과(골든셋, A/B 실행, 전파 실험)와 그 판정. 도입하지 않기로 한 결정도 포함한다. 왜 안 했는지가 다음 사람에게 가장 비싼 정보다.

반영하지 않는다: 동작이 바뀌지 않는 리팩터링, 테스트만 바뀐 변경, 오탈자, 심사역과 무관한 단계(문서 렌더링, HWP 등).

판단이 애매하면 반영하는 쪽이 낫다. 다만 한 줄로 끝날 변경을 이력 섹션 하나로 부풀리지는 않는다.

## 절차

1. **사실부터 뽑는다.** 프로젝트 루트에서 실행한다:
   ```
   python .claude/skills/vc-update/snapshot.py
   ```
   문서 머리말의 기준 커밋 이후 심사역 관련 경로에서 바뀐 커밋과 미커밋 변경, 그리고 문서에 들어가는 현재 수치(페르소나별 버전·근거 문서 수·예시 수·[긍정] 예시 수, 카드 수, `PROMPT_VERSION`, 검색 상한)를 출력한다.

2. **바뀐 게 없으면 멈춘다.** 감지된 변경이 없고, 대화에서도 새 측정 결과가 나오지 않았다면 "반영할 변경 없음"이라고 보고하고 문서를 건드리지 않는다.

3. **무엇이 왜 바뀌었는지 읽는다.** 감지된 커밋은 `git show <커밋>`으로, 미커밋 변경은 `git diff -- <경로>`로 읽는다. 커밋 메시지만 믿지 말고 실제 변경을 본다. 측정 결과는 대화나 실행 결과 파일에 있는 실제 숫자를 쓴다.

4. **문서를 고친다.** 아래 구조를 유지한다.
   - **머리말**: `최종 갱신 YYYY-MM-DD`와 `코드 기준: 커밋 \`<HEAD 짧은 해시>\``. 이 커밋 표기 형식은 snapshot.py가 다음 실행 때 기준점으로 읽으므로 형식을 바꾸지 않는다. 반영한 변경이 아직 커밋 전이면 "커밋 `<HEAD>` + 미커밋 변경"이라고 적고, 커밋된 뒤 다음 실행에서 해시를 갱신한다.
   - **최근 변경 요약 표**: 날짜, 변경 한 줄, 커밋. 최근 것 위주로 유지한다.
   - **구조 요약**: 흐름이나 도구 범위가 바뀌었을 때만 고친다.
   - **현재 페르소나 표와 메모**: 숫자는 snapshot.py 출력 그대로 옮긴다. 이번 변경분은 굵게 표시하고 표 아래에 무엇이 굵은지 적는다.
   - **재검토 시 참고할 지점**: 해소된 지점은 고치거나 빼고, 새로 드러난 약점은 추가한다.
   - **변경 이력**: 최신이 위. 항목마다 무엇이 바뀌었나, 왜, 무엇으로 확인했나, 무엇을 아직 모르나를 적는다. 예전 항목은 지우지 않는다. 기록 자체가 틀렸다면 그 자리에서 정정하고 "정정:"이라고 밝힌다.

5. **검증한다.**
   - snapshot.py를 다시 돌려 문서의 모든 수치가 출력과 같은지 하나씩 대조한다.
   - `git diff --check -- docs/reviewer_panel_current_state.md`로 공백 문제가 없는지 본다.
   - 이 문서 말고 다른 파일을 고치지 않았는지 `git status`로 확인한다.

6. **보고한다.** 무엇을 반영했는지, 정정한 것이 있으면 무엇인지 짧게 알린다. 커밋은 사용자가 요청할 때만 한다.

## 쓰는 방식

- **숫자는 파일에서.** 기억이나 이전 대화의 숫자를 옮기지 않는다. 손으로 세다가 틀려서 문서와 커밋 메시지에 잘못 남은 적이 있다.
- **모르는 것은 모른다고.** 측정하지 않은 조건, 기록이 없어 확인할 수 없는 과거 동작은 그렇게 적는다. 측정 결과에는 표본 크기와 한계를 함께 쓴다.
- **판정과 근거를 분리.** "도입하지 않음" 같은 결정에는 그 결정을 내린 측정과 그 측정의 한계를 같이 남긴다. 그래야 조건이 바뀌었을 때 다시 검토할 수 있다.
- 한국어로, 짧게. 코드 위치는 파일 경로와 함수명으로 적는다.
