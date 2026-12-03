---
name: kaia-portfolio-lookup
description: Look up a company, founder, or co-investor in KAIA's internal investment history. Use this when judging whether a founder or co-investor has a prior track record with KAIA.
---

# Looking up KAIA's internal investment history

Run this exact command, filling in only the arguments you need (never modify other files or run other commands). `--help` is not needed — every argument is listed below:

```
".venv/Scripts/python.exe" "scripts/portfolio_lookup_cli.py" --company-name "<기업명>"
```

셋 다 선택이지만 최소 하나는 있어야 의미가 있습니다. 필요한 것만 붙이세요:
- `--company-name` — 조회할 기업명.
- `--ceo-name` — 조회할 대표/창업자 이름.
- `--coinvestor-name` — 함께 투자한 이력을 확인할 투자사 이름.

The command prints a JSON object with `records` (each a `company_alias`, `invested`, `rounds`, `status`, ...) and `coinvestor`. Use only what it returns as grounding - never invent a record.
