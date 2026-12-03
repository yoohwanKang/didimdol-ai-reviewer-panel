---
name: search-precedents
description: Search KAIA's 558 anonymized past investment-review precedent cards for situations similar to the startup currently under review. Use this whenever judging a narrative section and a comparable past case would sharpen the judgment.
---

# Searching KAIA's precedent cards

Run this exact command, filling in your own arguments (never modify other files or run other commands). `--help` is not needed — every argument is listed below:

```
".venv/Scripts/python.exe" "scripts/precedent_search_cli.py" --situation "<쟁점 하나를 자연어로>" --k 3
```

- `--situation` (필수) — **쟁점 하나만** 적는다. 업종·투자단계·회사 규모·재무 수치는 넣지 말 것. 그런 말은 거의 모든 카드에 들어 있어서, 정작 그 카드를 찾아내는 결정적인 단어가 묻힌다.
  - 좋음: `구축비는 일회성인데 정기 수익으로 계산했다`
  - 나쁨: `고객 2곳뿐인 제조 데이터 통합 플랫폼 SaaS, 연환산 정기수익 주장과 계약 내역이 맞지 않음`
- `--k` (선택, 기본 3) — 가져올 선례 개수. 더 올려도 크게 도움이 되지 않는다. 못 찾는 선례는 4~8위에 있는 것이 아니라 아예 멀리 있다.

**쟁점이 여러 개면 한 번에 묶지 말고 쟁점마다 따로 실행한다** (보통 2~3회). 한 번에 묶으면 각 쟁점의 결정적인 단어가 서로를 희석시켜, 맞는 선례가 있어도 밀려난다. 조회는 로컬 파일 검색이라 가볍고, 횟수를 아낄 이유가 없다.

The command prints a JSON object with `hits` (each a `precedent_id`, `company_alias`, `situation_summary`, `reviewer_judgment`, `similarity`) and `total_found`. Use only the returned `precedent_id`s and their content as grounding — never invent a precedent or its id.

`similarity`가 낮거나(0.2 안팎) `total_found`가 작으면, 이 상황을 다룬 선례가 코퍼스에 없을 수 있다. 억지로 끌어다 쓰지 말고 선례 없이 판단한다.
