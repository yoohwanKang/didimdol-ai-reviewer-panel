---
name: kaia-peer-benchmark
description: Get KAIA's internal peer benchmark statistics (median revenue, median funding, follow-on rate) for a given industry and stage. Use this when judging whether a company's numbers are typical for its peer group.
---

# Getting KAIA's peer benchmark statistics

Run this exact command (never modify other files or run other commands). `--help` is not needed — every argument is listed below:

```
".venv/Scripts/python.exe" "scripts/peer_benchmark_cli.py" --industry "<업종>"
```

- `--industry` (필수) — 업종. 예: `물류 SaaS`
- `--stage` (선택) — 투자 단계. 예: `seed`, `series_a`. 생략하면 업종 전체 통계.

The command prints a JSON object with `peer_count`, `median_revenue_krw`, `median_funding_krw`, `followon_rate_pct`. A `status` of `not_found` means no usable benchmark exists for that industry/stage (including when the peer sample is too small to anonymise) - do not invent numbers in that case.
