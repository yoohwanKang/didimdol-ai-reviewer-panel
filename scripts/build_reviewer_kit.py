"""심사역 패널을 다른 Claude Code 프로젝트에 그대로 꽂을 수 있는 스킬로 조립한다.

받는 쪽 입장에서 가장 빠른 경로는 "이 저장소를 이해하고 필요한 부분을 떼어
가기"가 아니라 **"폴더 하나를 자기 저장소에 복사하기"**다. 상대도 Claude Code를
쓴다면 스킬이 그 프로젝트의 네이티브 확장 지점이고, 코드 통합이 아예 필요 없다.

만들어지는 것:

    reviewer-panel/
      SKILL.md                 패널 운영법 (Claude가 읽고 따르는 본문)
      personas/<id>.md         5개 성향, 프롬프트에 바로 넣을 형태
      precedents/cards.jsonl   선례 558장
      precedents/search.py     표준 라이브러리만 쓰는 단독 검색기

페르소나 본문은 `prompts._persona_block`을 그대로 불러 쓴다 — 렌더링을 베껴
쓰면 이 저장소가 프롬프트를 고칠 때 넘겨준 쪽만 옛 형태로 남는다.

카드 파일(396KB)을 저장소에 중복 보관하지 않으려고, 조립은 필요할 때 돌린다.

사용:
  python scripts/build_reviewer_kit.py --out <상대 저장소>/.claude/skills
  python scripts/build_reviewer_kit.py --out dist            # 먼저 내용만 확인
"""
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaia_report.narrative.personas import load_reviewer_personas  # noqa: E402
from kaia_report.narrative.prompts import _persona_block  # noqa: E402

CARDS = ROOT / "data" / "reviewer_precedents" / "cards.jsonl"
SEARCH = ROOT / "scripts" / "portable_precedent_search.py"

SKILL_MD = """---
name: reviewer-panel
description: 스타트업 심사 리포트를 쓰거나 검토할 때, 한 명이 아니라 성향이 다른 심사역 5명의 패널로 판단한다. 실제 투자심사의견서에서 추출한 성향과 선례 558장을 근거로 쓴다. 리포트 초안을 작성·검토하거나 투자 판단을 정리할 때 사용한다.
---

# 심사역 패널로 검토하기

리포트를 모델 한 명이 쓰면 한 가지 시각만 남는다. 이 스킬은 **성향이 다른 심사역 5명**이 같은 자료를 각자 보고, 서로의 판단을 보고 재고한 뒤, 그 과정을 합쳐 쓰게 한다.

5개 성향은 지어낸 것이 아니라 **실제 투자심사의견서·멘토링 일지 591건에서 추출**했고, 선례 카드도 같은 코퍼스에서 뽑은 "상황 → 이 성향은 이렇게 판단한다" 패턴이다.

## 절차

**1차 — 5명이 각자 독립적으로 판단한다.**
`personas/` 아래 5개 파일을 **하나씩** 읽고, 그 성향이 되어 자료 전체를 검토한다. 분업하지 않는다 — 각 심사역이 모든 항목을 혼자 다 본다. 실제 파트너가 메모 한 편을 완결하는 방식이다.
판단마다 근거와 확신도(high/medium/low)를 적고, 확신이 낮으면 무엇을 더 확인해야 하는지를 함께 남긴다.

**2차 — 서로의 1차 판단을 보여주고 재고하게 한다.**
남이 그렇게 봤다는 이유만으로 확신을 올리지 않는다. 판단을 바꾸려면 **자료에 근거한 이유**를 대야 하고, 바꾸지 않는 것도 선택지다. 의견이 갈린 채로 남는 것이 평균으로 뭉개는 것보다 낫다.

**3차 — 종합한다.**
최종 입장만 나열하지 않는다. **판단이 어떻게 바뀌었는지**를 쓴다. 5명 중 1명만 짚은 지적도 근거가 있으면 최종 리포트에 남긴다 — 소수 의견이 사라지지 않는 것이 패널을 쓰는 이유다.

## 선례 조회

판단을 벼릴 비슷한 과거 사례가 필요하면:

```
python precedents/search.py --cards precedents/cards.jsonl --situation "<쟁점 하나>" --k 3
```

**쟁점 하나만 적는다.** 업종·투자단계·회사 규모·재무 수치는 넣지 않는다. 그런 말은 거의 모든 카드에 들어 있어서 정작 그 카드를 찾아내는 결정적인 단어가 묻힌다.

- 좋음: `구축비는 일회성인데 정기 수익으로 계산했다`
- 나쁨: `고객 2곳뿐인 제조 데이터 통합 플랫폼 SaaS, 연환산 정기수익 주장과 계약 내역이 맞지 않음`

**쟁점이 여러 개면 한 번에 묶지 말고 나눠서 2~3회 실행한다.** 뭉친 질의는 맞는 선례를 10위 밖으로 밀어낸다(실측). 조회는 로컬 파일 검색이라 가볍다.

`similarity`가 0.2 안팎으로 낮거나 `total_found`가 작으면 그 상황을 다룬 선례가 없을 수 있다. **억지로 끌어다 쓰지 말고 선례 없이 판단한다.**

## 지킬 것

- 돌려받은 `precedent_id`와 그 내용만 근거로 쓴다. **선례나 그 번호를 지어내지 않는다.**
- 숫자는 자료에 있는 것만 쓴다. 계산이 필요하면 계산 과정을 남긴다.
- 자료로 뒷받침되지 않는 것은 "기업 주장이며 미확인"으로 표시한다. 기업 자기평가를 확인된 사실처럼 옮기지 않는다.
- 내부 필드명·도구 이름·조회 과정은 투자사가 읽는 문서에 쓰지 않는다.

## 이 패널의 한계 (받는 쪽이 알아야 할 것)

- 합성 결함 세트에서 패널 전체 검출 10/10이지만, **실제 제출 자료로 검증한 적은 없다.** "모든 결함을 잡는다"고 말할 수 없다.
- 선례 카드에 공백이 있다(예: "대표 1인에게 모든 역할이 몰린 회사"). 검색을 고쳐도 없는 카드는 나오지 않는다.
- 성향은 **익명 아키타입**이다. 특정 심사역을 모사하지 않는다.
"""

README_MD = """# 심사역 패널 스킬

{persona_count}개 성향 · 선례 {card_count}장 · 조립 {built_at}

이 폴더를 `.claude/skills/` 아래에 두면 바로 쓸 수 있다. 설치할 패키지는 없다
(`precedents/search.py`는 표준 라이브러리만 쓴다).

원본: `{origin}` — 설계·측정 이력은 그쪽 `docs/reviewer_panel_current_state.md`,
도입 경로 전체는 `docs/reviewer_panel_handoff.md` 참고.

패널 흐름까지 코드로 돌리고 싶으면(2차 토론·종합·팩트체크·승인 라인) 원본
저장소의 경로 B/C를 보라. 이 스킬은 코드 통합 없이 쓰는 경로 A다.
"""


def build(out_dir: Path) -> Path:
    kit = out_dir / "reviewer-panel"
    (kit / "personas").mkdir(parents=True, exist_ok=True)
    (kit / "precedents").mkdir(parents=True, exist_ok=True)

    (kit / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")

    personas = load_reviewer_personas()
    for persona in personas:
        body = (
            f"# {persona.name}\n\n"
            f"아래 성향이 되어 자료 전체를 검토한다.\n\n"
            f"{_persona_block(persona)}\n\n"
            f"[검색 힌트] {persona.search_hint}\n"
        )
        (kit / "personas" / f"{persona.reviewer_id}.md").write_text(body, encoding="utf-8")

    shutil.copy2(CARDS, kit / "precedents" / "cards.jsonl")
    shutil.copy2(SEARCH, kit / "precedents" / "search.py")

    card_count = sum(1 for line in CARDS.read_text(encoding="utf-8").splitlines() if line.strip())
    from datetime import date

    (kit / "README.md").write_text(
        README_MD.format(
            persona_count=len(personas),
            card_count=card_count,
            built_at=date.today().isoformat(),
            origin="kaia-report",
        ),
        encoding="utf-8",
    )
    return kit


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="스킬을 놓을 디렉터리 (보통 <저장소>/.claude/skills)")
    args = parser.parse_args()

    kit = build(Path(args.out))
    files = sorted(p for p in kit.rglob("*") if p.is_file())
    total = sum(p.stat().st_size for p in files)
    print(f"조립 완료: {kit}")
    for path in files:
        print(f"  {path.relative_to(kit)}  ({path.stat().st_size:,}B)")
    print(f"\n{len(files)}개 파일 · {total / 1024:.0f}KB")
    print("받는 쪽은 이 폴더를 자기 저장소의 .claude/skills/ 아래에 두기만 하면 된다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
