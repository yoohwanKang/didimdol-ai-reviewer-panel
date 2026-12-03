"""Thin CLI wrapper around MockInvestmentHistoryStore.peer_benchmark, invoked
by the `kaia-peer-benchmark` Claude Code skill
(.claude/skills/kaia-peer-benchmark/SKILL.md).

Same mechanism as scripts/precedent_search_cli.py.
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kaia_report.tools.context import build_tool_context
from kaia_report.tools.skill_cli import skill_parser


def main() -> None:
    parser = skill_parser()
    parser.add_argument("--industry", required=True)
    parser.add_argument("--stage", default=None)
    args = parser.parse_args()

    context = build_tool_context()
    result = context.investment_store.peer_benchmark(args.industry, args.stage)
    print(result.model_dump_json(exclude_none=True))


if __name__ == "__main__":
    main()
