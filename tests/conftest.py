"""Shared fixtures.

The tests run on a developer machine that now has a real `.env` with real
credentials in it. That is a hazard in two directions.

**A test can start asserting the opposite of what it was written to check.**
"Behaviour when no key is configured" quietly inverts the day someone adds a
key, and the failure looks like a code regression rather than what it is.

**And the suite can start touching the network without anyone deciding to.**
`build_tool_context()` in `auto` mode builds a live `HttpDartClient` whenever
a DART key exists, so the moment the key landed in `.env` the default context
became one download away from the wire. The project's standing rule is that
the suite passes with no network at all, and a rule that depends on a machine
happening to lack credentials is not a rule.

So credential absence is the default for every test, applied automatically.
A test that wants a key sets one explicitly - which also makes it obvious in
the diff that it is doing so.
"""
import pytest


@pytest.fixture(autouse=True)
def offline_credentials(monkeypatch):
    """No credentials, for every test, whatever the machine has."""
    from kaia_report import config

    monkeypatch.setattr(config.settings, "dart_api_key", None)
    monkeypatch.setattr(config.settings, "anthropic_api_key", None)
    return config.settings


@pytest.fixture
def no_ambient_key(offline_credentials):
    """Explicit name for tests whose subject *is* the missing credential."""
    return offline_credentials


@pytest.fixture(autouse=True)
def close_run_stores():
    """Release the memoised run stores after each test.

    The store is shared per directory for the life of the process, which is
    right in production and wrong across a test session: each test uses its
    own `tmp_path`, so the handles would accumulate and - on Windows - keep
    the temporary directories locked against cleanup.
    """
    yield
    from kaia_report.runtime.store import close_job_stores

    close_job_stores()
