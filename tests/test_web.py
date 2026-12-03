"""The web UI, driven over a real socket.

`web/server.py` puts the mandatory-review gate behind buttons, and three of
its rules are the kind that look fine in a code read and fail in use, so they
are pinned here rather than assumed:

- **No auto-submit on approve.** The CLI approves a `draft` by submitting it
  first (one operator, two commands). A button that did the same would make
  검토자 and 승인자 the same click, which is the one thing the gate exists to
  prevent.
- **Only `released/` is downloadable.** The draft folder also holds the
  internal appendix (투자사 전달 금지) and the untouched `ai_draft/` copy.
- **Progress is baselined.** `run_id` is content-addressed, so a re-run of the
  same Excel inherits the previous attempt's step rows; without a baseline the
  screen reports 완료 before anything has run.

The AI stages are faked at the same boundary `tests/test_cli.py` uses.
"""
import json
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest

from kaia_report import pipeline
from kaia_report.ingestion.dossier import ExternalFindings
from kaia_report.narrative.panel import PanelResult, ReviewerAssessment
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.narrative.verify import FactCheckResult
from kaia_report.research.schema import ResearchFindings
from tests.fakes import judgment_fields, narrative_fields

from web import server as web

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"


@pytest.fixture(autouse=True)
def _fake_ai_stages(monkeypatch):
    assessments = [
        ReviewerAssessment(reviewer_type=name, **judgment_fields("근거 있는 판단입니다."))
        for name in ("신중형", "성장낙관형", "실행력중심형")
    ]
    monkeypatch.setattr(
        pipeline, "prefetch_external",
        lambda data, **_: ExternalFindings(research=ResearchFindings(background_summary="리서치")),
    )
    monkeypatch.setattr(
        pipeline, "run_panel",
        lambda data, metrics, dossier, **_: PanelResult(
            initial_assessments=assessments, final_assessments=assessments, traces=[]
        ),
    )
    monkeypatch.setattr(
        pipeline, "write_sections",
        lambda data, metrics, panel_result, dossier: NarrativeSections(
            **narrative_fields("◦ AI가 쓴 문장입니다. " * 3)
        ),
    )
    monkeypatch.setattr(
        pipeline, "fact_check",
        lambda narrative, data, metrics, dossier=None, traces=None, panel=None: FactCheckResult(
            passed=True
        ),
    )


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """A fresh store, output dir and upload dir per test - never the real ones."""
    from kaia_report.config import settings
    from kaia_report.runtime import store as store_mod

    monkeypatch.setattr(settings, "data_root", tmp_path / "data_root")
    monkeypatch.setattr(settings, "output_dir", tmp_path / "outputs")
    store_mod._stores.clear()
    web._job = None
    yield
    web._job = None
    store_mod._stores.clear()


@pytest.fixture
def client(tmp_path):
    """The real handler on a real ephemeral port."""
    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class Client:
        port = server.server_address[1]

        def request(self, method, path, body=None, headers=None):
            conn = HTTPConnection("127.0.0.1", self.port, timeout=120)
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            payload = response.read()
            conn.close()
            return response.status, payload

        def json(self, method, path, body=None):
            encoded = json.dumps(body).encode("utf-8") if body is not None else None
            status, payload = self.request(
                method, path, encoded,
                {"Content-Type": "application/json"} if encoded else None,
            )
            return status, json.loads(payload) if payload else {}

    yield Client()
    server.shutdown()
    server.server_close()


def _generate(client) -> str:
    """Run one report through the web endpoint and return its run_id."""
    status, started = client.request(
        "POST",
        f"/api/generate?filename=sample.xlsx&formats=docx,txt&web_research=0",
        FIXTURE.read_bytes(),
    )
    assert status == 200, started
    run_id = json.loads(started)["run_id"]

    job = web.current_job()
    for _ in range(1200):  # the fake stages finish in well under a second
        if job.done:
            break
        threading.Event().wait(0.05)
    assert job.done, "생성이 끝나지 않았습니다"
    assert not job.error, job.error
    return run_id


# --- one at a time ----------------------------------------------------------


def test_a_second_generate_is_refused_while_one_is_running(client):
    web._job = web.Job(run_id="busy", filename="이전.xlsx", started_at="2026-09-14T09:00:00")

    status, body = client.request(
        "POST", "/api/generate?filename=x.xlsx", FIXTURE.read_bytes()
    )

    assert status == 409
    assert "이미 리포트를 생성 중입니다" in json.loads(body)["error"]


# --- the review handoff -----------------------------------------------------


def test_a_draft_cannot_be_approved_without_being_submitted(client):
    """The CLI auto-submits here; the browser must not, or one click is both
    the review and the approval."""
    run_id = _generate(client)

    status, body = client.json("POST", f"/api/runs/{run_id}/approve", {"actor": "", "note": ""})

    assert status == 400
    assert "제출된 리포트만 승인할 수 있습니다" in body["error"]
    detail_status, detail = client.json("GET", f"/api/runs/{run_id}")
    assert detail_status == 200
    assert detail["state"] == "draft"
    assert detail["released"] == []


def test_submit_then_approve_produces_the_released_files(client):
    run_id = _generate(client)

    submitted_status, _ = client.json("POST", f"/api/runs/{run_id}/submit", {})
    approved_status, approved = client.json("POST", f"/api/runs/{run_id}/approve", {})

    assert submitted_status == 200
    assert approved_status == 200, approved
    assert approved["detail"]["state"] == "approved"
    assert "report.docx" in approved["detail"]["released"]


def test_reject_without_a_reason_is_refused(client):
    run_id = _generate(client)
    client.json("POST", f"/api/runs/{run_id}/submit", {})

    status, body = client.json("POST", f"/api/runs/{run_id}/reject", {"note": "   "})

    assert status == 400
    assert "반려 사유는 필수" in body["error"]


# --- downloads --------------------------------------------------------------


def test_only_released_files_can_be_downloaded(client):
    """The draft folder holds the internal appendix and the untouched AI draft.
    Neither is reachable, and neither is any path that climbs out."""
    run_id = _generate(client)
    client.json("POST", f"/api/runs/{run_id}/submit", {})
    client.json("POST", f"/api/runs/{run_id}/approve", {})

    ok, _ = client.request("GET", f"/api/runs/{run_id}/released/report.docx")
    assert ok == 200

    for name in ("..%2Freport.docx", "..%2Fai_draft%2Freport.docx", "%2Fetc%2Fpasswd"):
        status, _ = client.request("GET", f"/api/runs/{run_id}/released/{name}")
        assert status == 404, name


def test_the_appendix_is_not_served_even_after_approval(client):
    from kaia_report.review.appendix import APPENDIX_FILENAME

    run_id = _generate(client)
    client.json("POST", f"/api/runs/{run_id}/submit", {})
    client.json("POST", f"/api/runs/{run_id}/approve", {})

    status, _ = client.request(
        "GET", f"/api/runs/{run_id}/released/{APPENDIX_FILENAME}"
    )

    assert status == 404


# --- progress ---------------------------------------------------------------


def test_a_rerun_does_not_inherit_the_previous_attempts_progress(client):
    """Same bytes means the same content-addressed run_id, so `steps()` still
    holds the finished rows of the run before this one."""
    run_id = _generate(client)
    from kaia_report.runtime.store import job_store

    baseline = max(s.row_id for s in job_store().steps(run_id))

    fresh = web._progress(run_id, step_baseline=baseline)

    assert {s["status"] for s in fresh["stages"]} == {"pending"}
    assert fresh["llm_calls"] == 0
    # Without the baseline the same call reports the old run as finished.
    assert any(s["status"] == "completed" for s in web._progress(run_id)["stages"])


def test_a_resumed_stage_is_reported_as_reused_not_pending(client):
    """A reused stage writes no step row at all, so a positional read is the
    only thing that keeps an earlier stage from looking unstarted."""
    run_id = _generate(client)
    from kaia_report.runtime.store import job_store

    store = job_store()
    rows = store.steps(run_id)
    # Keep only the last stage's row, as a resume that reused everything before it.
    last = rows[-1]
    progress = web._progress(run_id, step_baseline=last.row_id - 1)

    statuses = {s["stage"]: s["status"] for s in progress["stages"]}
    assert statuses[last.stage] == "completed"
    assert statuses["extract"] == "reused"
    assert "pending" not in [statuses[s] for s in web.STAGES[: web.STAGES.index(last.stage)]]


# --- an interrupted run is not a running one --------------------------------


def test_a_run_left_running_with_no_live_job_reads_as_interrupted(client):
    run_id = _generate(client)
    from kaia_report.runtime.store import job_store

    store = job_store()
    store.finish_run(run_id, "running")  # what a crash leaves behind
    web._job = None

    _status, detail = client.json("GET", f"/api/runs/{run_id}")

    assert detail["status"] == "interrupted"


# --- uploads age out with everything else -----------------------------------


def test_uploaded_excels_are_purged_on_the_same_clock(tmp_path):
    from datetime import datetime, timedelta

    from kaia_report.runtime.retention import purge_uploads

    uploads = tmp_path / "uploads"
    old = uploads / "2026-01-01"
    recent = uploads / datetime.now().date().isoformat()
    for folder in (old, recent):
        folder.mkdir(parents=True)
        (folder / "sample.xlsx").write_bytes(b"applicant data")

    results = purge_uploads(root=uploads, now=datetime.now() + timedelta(days=1))

    assert len(results) == 1
    assert not old.exists()
    assert recent.exists()
