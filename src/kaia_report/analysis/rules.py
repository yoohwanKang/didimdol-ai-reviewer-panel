"""Scoring thresholds for rule-based metrics.

PROVISIONAL: these thresholds are engineering placeholders, not validated
investment criteria. Real thresholds/weights need a separate conversation
with KAIA's investment/analyst staff (see plan open questions) - don't treat
the grades this module produces as authoritative until that happens.

**Every threshold here is recorded in each report's manifest.** A grade like
"런웨이 우려" is produced by these constants and by nothing else, so a report
whose manifest does not carry them cannot be reproduced or explained six
months later: the same input would grade differently the moment a number
below changes, with nothing in the record to say so. `RULES_VERSION` is
bumped by hand whenever a threshold moves - it is what makes a stored panel
assessment either reusable or correctly invalidated.
"""

# Bump whenever any threshold below changes. Feeds the metrics stage's
# fingerprint, so a change re-runs the grading and everything downstream of it
# rather than reusing assessments written against the old boundaries.
RULES_VERSION = "2026-09-07.1"

GROWTH_RATE_EXCELLENT_PCT = 50.0
GROWTH_RATE_MODERATE_PCT = 15.0

RUNWAY_HEALTHY_MONTHS = 12.0
RUNWAY_URGENT_MONTHS = 6.0


def snapshot() -> dict[str, object]:
    """Every threshold, for the manifest.

    Assembled by reading this module rather than by listing names by hand: a
    threshold added later would silently miss a hand-written list, and the
    failure mode is a manifest that looks complete while omitting the constant
    that decided the grade.
    """
    values = {
        name: value
        for name, value in sorted(globals().items())
        if name.isupper()
        and name != "RULES_VERSION"  # already the key above
        and not name.startswith("_")
        and isinstance(value, (int, float, str))
    }
    return {"rules_version": RULES_VERSION, "thresholds": values}


__all__ = [
    "GROWTH_RATE_EXCELLENT_PCT",
    "GROWTH_RATE_MODERATE_PCT",
    "RULES_VERSION",
    "RUNWAY_HEALTHY_MONTHS",
    "RUNWAY_URGENT_MONTHS",
    "snapshot",
]
