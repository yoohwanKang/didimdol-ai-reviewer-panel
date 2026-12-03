---
name: dart-read-filing
description: Read the full body of one specific DART (전자공시) filing by its receipt number. Use this only when the filing list already provided names a specific rcept_no worth reading in full - not for discovering filings.
---

# Reading a DART filing's body

Run this exact command (never modify other files or run other commands). `--help` is not needed — every argument is listed below:

```
".venv/Scripts/python.exe" "scripts/dart_read_filing_cli.py" --rcept-no "<접수번호>" --reason "<확인 사유>"
```

- `--rcept-no` (필수) — 접수번호. 반드시 위에 제공된 공시목록에 실제로 있는 번호여야 합니다.
- `--reason` (선택) — 이 공시를 확인해야 하는 이유. 감사기록에 남습니다.

`rcept_no` must be a number that already appears in the filing list you were given - never guess one. The command prints a JSON object with `extracted_text` (may be truncated - `truncated` says so) or a `not_found` status if the body could not be fetched.
