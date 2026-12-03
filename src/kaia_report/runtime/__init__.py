"""Process and batch supervision.

Everything here exists because a 50-report batch has failure modes a single
report does not: one hung 한글 instance, one stage that has to resume, one
source that must stay switched off for the rest of the run.
"""
