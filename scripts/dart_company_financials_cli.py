"""Thin CLI wrapper around DartClient, invoked by the `dart-company-financials`
Claude Code skill (.claude/skills/dart-company-financials/SKILL.md).

Same mechanism as scripts/dart_read_filing_cli.py. Replicates
tools/registry.py's `dart_company_financials` closure (resolve by name, then
pull recent annual accounts) rather than importing it, since that closure is
bound to one reviewer's collector/budget/cache and this process is not a
reviewer round.
"""
import sys
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kaia_report.tools.context import build_tool_context
from kaia_report.tools.dart import DartAnnualAccounts, DartCompanyFinancials, resolve_company
from kaia_report.tools.dart_status import DartTransportError
from kaia_report.tools.registry import COMPETITOR_FINANCIALS_YEARS
from kaia_report.tools.schema import SourceStatus
from kaia_report.tools.skill_cli import dart_recently_unreachable, mark_dart_unreachable, skill_parser


def main() -> None:
    parser = skill_parser()
    parser.add_argument("--company-name", dest="company_name", required=True)
    parser.add_argument("--ceo-name", dest="ceo_name", default=None)
    args = parser.parse_args()

    context = build_tool_context()
    source = context.dart_source
    down = dart_recently_unreachable() if source == "live" else None
    if down is not None:
        result = DartCompanyFinancials(
            status=SourceStatus.UNAVAILABLE,
            source=source,
            note=f"DART에 연결할 수 없어 확인하지 못했습니다(최근 조회에서도 실패: {down}).",
        )
        print(result.model_dump_json(exclude_none=True))
        return
    try:
        resolution = resolve_company(context.dart_client, args.company_name, args.ceo_name, source=source)
        if resolution.status is not SourceStatus.OK or resolution.corp_code is None:
            result = DartCompanyFinancials(
                status=resolution.status,
                source=source,
                note=resolution.note,
                candidates=resolution.candidates,
            )
        else:
            today = date.today()
            accounts: list[DartAnnualAccounts] = []
            for offset in range(1, COMPETITOR_FINANCIALS_YEARS + 1):
                found = context.dart_client.annual_accounts(resolution.corp_code, str(today.year - offset))
                if found is not None:
                    accounts.append(found)
            result = DartCompanyFinancials(
                status=SourceStatus.OK if accounts else SourceStatus.NOT_FILED,
                source=source,
                note="" if accounts else "재무제표 신고 이력이 없습니다 (정기보고 대상이 아닐 수 있습니다).",
                corp_code=resolution.corp_code,
                profile=resolution.profile,
                annual_accounts=accounts,
            )
    except Exception as exc:  # a transport/circuit-breaker failure must not crash the skill
        if isinstance(exc, DartTransportError):
            mark_dart_unreachable(type(exc).__name__)
        result = DartCompanyFinancials(
            status=SourceStatus.UNAVAILABLE,
            source=source,
            note=f"DART 조회 중 오류가 발생해 확인하지 못했습니다: {type(exc).__name__}",
        )
    print(result.model_dump_json(exclude_none=True))


if __name__ == "__main__":
    main()
