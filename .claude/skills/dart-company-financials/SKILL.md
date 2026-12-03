---
name: dart-company-financials
description: Look up a named company that is NOT the startup under review (typically a competitor) in DART and get its recent annual revenue/profit. Use this when writing "경쟁사 분석" and you need a competitor's actual sales or profitability instead of guessing.
---

# Looking up a competitor's DART financials

Run this exact command, filling in only the arguments you need (never modify other files or run other commands). `--help` is not needed — every argument is listed below:

```
".venv/Scripts/python.exe" "scripts/dart_company_financials_cli.py" --company-name "<기업명>"
```

- `--company-name` (필수) — 조회할 기업명. **심사 대상 기업이 아니라 경쟁사 등 비교 대상 기업명**입니다.
- `--ceo-name` (선택) — 동명이인 기업이 여럿일 때만 구분용으로 붙이세요.

The command prints a JSON object:
- `status: "ok"` with `profile`(corp_code, corp_name, ceo_nm, corp_cls, ...)와 `annual_accounts`(연도별
  손익 항목, 각 항목은 `account_nm`/`thstrm_amount`) — 이 값들을 그대로 인용하세요.
- `status: "not_found"` — DART에 등록되지 않은 기업입니다. 비상장 중소기업에서는 흔한 결과이니 그 사실
  그대로 "미공시"로 쓰고, 매출·수익성을 추정해서 채우지 마세요.
- `status: "ambiguous"` — 동명 기업이 여럿입니다. `candidates`를 보고 `--ceo-name`으로 좁혀서 한 번 더
  조회하거나, 특정할 수 없다는 사실을 그대로 쓰세요.
- `status: "not_filed"` — DART에는 등록되어 있으나 정기보고서 재무가 없습니다(정기보고 대상이 아닐 수
  있음). 이 역시 유효한 결과이니 그대로 쓰세요.

Never invent a competitor's revenue or profit figure - only report numbers this command actually returned.
