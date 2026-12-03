"""Thin CLI wrapper around MockPrecedentStore, invoked by the `search-precedents`
Claude Code skill (.claude/skills/search-precedents/SKILL.md).

Exists because the claude_cli backend cannot receive our Anthropic-shaped
`search_precedents` tool definition (see narrative/providers/claude_cli.py's
module docstring) - the CLI's own agent loop calls this script via Bash
instead, and `providers/claude_cli.py` recovers a `ToolCallRecord` from the
JSON this script prints, so the audit trail treats it the same as any other
tool call.
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kaia_report.config import settings
from kaia_report.tools.precedents import MockPrecedentStore, PrecedentQuery
from kaia_report.tools.skill_cli import skill_parser


def main() -> None:
    parser = skill_parser()
    parser.add_argument("--situation", required=True)
    parser.add_argument("--k", type=int, default=3)
    args = parser.parse_args()

    store = MockPrecedentStore(settings.reviewer_precedents_path)
    result = store.search(
        PrecedentQuery(situation=args.situation, k=args.k)
    )
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
