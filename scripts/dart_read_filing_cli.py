"""Thin CLI wrapper around DartClient.filing_document, invoked by the
`dart-read-filing` Claude Code skill (.claude/skills/dart-read-filing/SKILL.md).

Same mechanism as scripts/precedent_search_cli.py. Uses build_tool_context()
rather than constructing a client directly so this reads live DART data
whenever the pipeline itself would (settings.dart_api_key present, tool_mode
not forced to "mock") - see tools/context.py::_build_dart.
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kaia_report.tools.context import build_tool_context
from kaia_report.tools.dart import DartFilingContent
from kaia_report.tools.registry import FILING_TEXT_LIMIT
from kaia_report.tools.schema import SourceStatus
from kaia_report.tools.dart_status import DartTransportError
from kaia_report.tools.skill_cli import dart_recently_unreachable, mark_dart_unreachable, skill_parser


def main() -> None:
    parser = skill_parser()
    parser.add_argument("--rcept-no", dest="rcept_no", required=True)
    parser.add_argument("--reason", default="")
    args = parser.parse_args()

    context = build_tool_context()
    source = context.dart_source
    down = dart_recently_unreachable() if source == "live" else None
    if down is not None:
        result = DartFilingContent(
            status=SourceStatus.UNAVAILABLE,
            source=source,
            note=f"DART에 연결할 수 없어 확인하지 못했습니다(최근 조회에서도 실패: {down}).",
            rcept_no=args.rcept_no,
        )
        print(result.model_dump_json(exclude_none=True))
        return
    try:
        text = context.dart_client.filing_document(args.rcept_no)
    except Exception as exc:  # a transport/circuit-breaker failure must not crash the skill
        if isinstance(exc, DartTransportError):
            mark_dart_unreachable(type(exc).__name__)
        result = DartFilingContent(
            status=SourceStatus.UNAVAILABLE,
            source=source,
            note=f"DART 조회 중 오류가 발생해 확인하지 못했습니다: {type(exc).__name__}",
            rcept_no=args.rcept_no,
        )
        print(result.model_dump_json(exclude_none=True))
        return

    if text is None:
        result = DartFilingContent(
            status=SourceStatus.NOT_FOUND,
            source=source,
            note=f"접수번호 {args.rcept_no}의 공시 본문을 가져오지 못했습니다.",
            rcept_no=args.rcept_no,
        )
    else:
        truncated = len(text) > FILING_TEXT_LIMIT
        result = DartFilingContent(
            status=SourceStatus.OK,
            source=source,
            rcept_no=args.rcept_no,
            extracted_text=text[:FILING_TEXT_LIMIT],
            truncated=truncated,
            note="본문이 길어 앞부분만 제공합니다." if truncated else "",
        )
    print(result.model_dump_json(exclude_none=True))


if __name__ == "__main__":
    main()
