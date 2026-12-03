"""Runs the golden set and prints the scorecard.

Usage:
  python scripts/run_golden_set.py                        # replay everything (free)
  python scripts/run_golden_set.py replay case_a case_b    # replay just these
  python scripts/run_golden_set.py extend case_a case_b    # record only these against
                                                            # the configured backend,
                                                            # keep everything else as-is
  python scripts/run_golden_set.py record                  # re-record everything
                                                            # (rare - overwrites the cassette)
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaia_report.eval.runner import run_golden_set  # noqa: E402

mode = sys.argv[1] if len(sys.argv) > 1 else "replay"
only = sys.argv[2:]

run = run_golden_set(mode=mode, only=only)
for score in run.scorecard.scores:
    for line in score.summary_lines():
        print(line)
    print()
for line in run.summary_lines():
    print(line)
