"""Thin CLI wrapper around MockInvestmentHistoryStore, invoked by the
`kaia-portfolio-lookup` Claude Code skill
(.claude/skills/kaia-portfolio-lookup/SKILL.md).

Same mechanism as scripts/precedent_search_cli.py - see that file's docstring
and narrative/providers/claude_cli.py's module docstring for why this exists
as a skill rather than a registered Anthropic tool.
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kaia_report.tools.context import build_tool_context
from kaia_report.tools.investment_db import PortfolioLookupResult
from kaia_report.tools.schema import SourceStatus
from kaia_report.tools.skill_cli import skill_parser


def main() -> None:
    parser = skill_parser()
    parser.add_argument("--company-name", dest="company_name", default=None)
    parser.add_argument("--ceo-name", dest="ceo_name", default=None)
    parser.add_argument("--coinvestor-name", dest="coinvestor_name", default=None)
    args = parser.parse_args()

    context = build_tool_context()
    store = context.investment_store

    records = []
    if args.company_name:
        record = store.lookup_company(args.company_name, args.ceo_name)
        if record:
            records.append(record)
    if args.ceo_name:
        records.extend(store.lookup_founder(args.ceo_name))
    coinvestor = store.lookup_coinvestor(args.coinvestor_name) if args.coinvestor_name else None
    found = bool(records or coinvestor)

    result = PortfolioLookupResult(
        status=SourceStatus.OK if found else SourceStatus.NOT_FOUND,
        source=context.source,
        note="" if found else "내부 투자이력에서 해당 기록을 찾지 못했습니다.",
        records=records,
        coinvestor=coinvestor,
    )
    print(result.model_dump_json(exclude_none=True))


if __name__ == "__main__":
    main()
