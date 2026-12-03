"""The internal web UI: the same review line as the CLI, in a browser.

**127.0.0.1 only, deliberately** (KAIA decision, 2026-09-14). Not a deployment
- an internal tool on the operator's own machine - and the bind address is
what the rest of this file is allowed to assume. Two consequences worth
stating, because both would be defects if the bind ever widened:

- **No authentication.** Anyone who can reach the port can approve a report.
  That is exactly one person here.
- **The 검토자 edits the draft on disk.** No upload round-trip for revised
  files: `POST /api/runs/<id>/open` opens the draft folder in Explorer and the
  reviewer edits `report.docx` in place, which is what `submit` then stamps.

**Only `released/` is downloadable over HTTP.** The draft directory also holds
the internal appendix (심사역 원본 의견 · 불일치 상세 — 투자사 전달 금지) and
the untouched `ai_draft/` copy. Serving "any file under out_dir" would make the
internal working paper one forwardable link, so the download endpoint is scoped
to the one directory that exists *because* an administrator approved it.

**No new dependencies.** stdlib `http.server` plus one static page. The work is
a single blocking thread and `SqliteJobStore` is a synchronous singleton behind
an `RLock`, so an async framework would be ceremony around a lock - and
`pyproject.toml`'s licensing note ("offered as a network service") argues
against growing the dependency list for a thing that now *is* one.

The pipeline is untouched: `generate_report()` is called exactly as the CLI
calls it, and progress is read from the run store rather than pushed from the
pipeline (see `_progress`).
"""
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from kaia_report import pipeline
from kaia_report.audit.manifest import MANIFEST_NAME, read_manifest
from kaia_report.config import settings
from kaia_report.models import ReportRequest
from kaia_report.review.approval import (
    ApprovalRefused,
    ApprovalStore,
)
from kaia_report.review.approval import approve as do_approve
from kaia_report.review.approval import reject as do_reject
from kaia_report.review.approval import submit as do_submit
from kaia_report.review.checklist import load_checklist
from kaia_report.review.release import RELEASED_DIRNAME, ReleaseRefused, release_artifacts
from kaia_report.review.sources import SOURCES_FILENAME
from kaia_report.runtime.runner import StaleRunError
from kaia_report.runtime.store import job_store

APP_HTML = Path(__file__).parent / "app.html"
DEFAULT_PORT = 8765

# The pipeline's stage names, in the order `generate_report` runs them.
STAGE_LABELS = {
    "extract": "자료 읽기",
    "prefetch": "기초 리서치",
    "panel": "심사역 패널 (3인 · 2라운드)",
    "sections": "종합 작성",
    "factcheck": "팩트체크",
    "render": "문서 생성",
}
STAGES = tuple(STAGE_LABELS)
# 1 research + 3 reviewers x 2 rounds + 1 synthesis + 1 fact-check. Shown
# during `panel`, which is one step row that sits still for most of the run.
EXPECTED_LLM_CALLS = 9


class WebError(Exception):
    """A message meant for the operator's screen, with the status to send."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# --- the one running job ----------------------------------------------------


@dataclass
class Job:
    """The single generate slot.

    One at a time, refused rather than queued: a report is 6-15 minutes and
    the LLM concurrency ceiling is already process-wide, so a second
    simultaneous run buys nothing and makes "what is happening right now"
    unanswerable.
    """

    run_id: str
    filename: str
    started_at: str
    # `run_id` is content-addressed, so re-running the same Excel lands on the
    # same id - and `steps()`/`llm_calls()` return that run's whole history.
    # Progress counts only rows written after these marks; without them a
    # re-run renders as "완료" the instant it starts.
    step_baseline: int = 0
    llm_baseline: int = 0
    done: bool = False
    error: str = ""
    # A StaleRunError is the one failure with a specific remedy (force a fresh
    # run), so the UI needs to tell it apart from a generic failure.
    stale: bool = False
    company: str = ""


_job: Job | None = None
_job_lock = threading.Lock()


def current_job() -> Job | None:
    with _job_lock:
        return _job


def _upload_dir() -> Path:
    """Today's upload folder.

    Date-partitioned so `runtime/retention.py` can age uploads out on the same
    one-month clock as the reports made from them - an applicant's raw Excel
    outliving its report would break the retention decision it was collected
    under.
    """
    return settings.data_root / "data" / "uploads" / date.today().isoformat()


def start_generate(
    *,
    excel_bytes: bytes,
    filename: str,
    formats: list[str],
    use_web_research: bool = True,
    force_rerun: bool = False,
) -> Job:
    global _job

    with _job_lock:
        if _job is not None and not _job.done:
            raise WebError(
                f"이미 리포트를 생성 중입니다 ({_job.filename}, {_job.started_at} 시작). "
                "끝난 뒤에 다시 시도하세요.",
                status=409,
            )

    safe_name = pipeline._sanitize_for_path(Path(unquote(filename)).name) or "upload.xlsx"
    upload_dir = _upload_dir()
    upload_dir.mkdir(parents=True, exist_ok=True)
    excel_path = upload_dir / safe_name
    excel_path.write_bytes(excel_bytes)

    request = ReportRequest(
        excel_path=excel_path,
        formats=formats,
        use_web_research=use_web_research,
        # Without `resume` nothing is recorded: no run row, no manifest, and
        # `run_id` comes back empty - which would leave the report impossible
        # to review or approve at all. The CLI does the same (cli/main.py).
        resume=True,
        force_rerun=force_rerun,
    )
    # Private, but from inside the same codebase: the run's identity is derived
    # from its inputs, so it is knowable before the run starts - which is what
    # lets the browser poll this run's progress from the first second.
    run_id = pipeline._run_id(request)

    store = job_store()
    job = Job(
        run_id=run_id,
        filename=safe_name,
        started_at=datetime.now().isoformat(timespec="seconds"),
        step_baseline=max((s.row_id or 0 for s in store.steps(run_id)), default=0),
        llm_baseline=len(store.llm_calls(run_id)),
    )

    with _job_lock:
        _job = job
    threading.Thread(target=_run_job, args=(job, request), daemon=True).start()
    return job


def _run_job(job: Job, request: ReportRequest) -> None:
    try:
        result = pipeline.generate_report(request)
        job.company = result.company_name
    except StaleRunError as exc:
        job.error = str(exc)
        job.stale = True
    except Exception as exc:  # noqa: BLE001 - the screen is the error channel
        job.error = f"{type(exc).__name__}: {exc}"
    finally:
        job.done = True


# --- reading a run ----------------------------------------------------------


def _progress(run_id: str, *, step_baseline: int = 0, llm_baseline: int = 0) -> dict:
    store = job_store()
    latest = {}
    for step in store.steps(run_id):
        if (step.row_id or 0) > step_baseline:
            latest[step.stage] = step

    # A resumed stage writes no row at all, so it would otherwise show as
    # pending while a later stage runs. Anything before the furthest stage
    # reached is reported as reused rather than left looking unstarted.
    reached = max((STAGES.index(s) for s in latest if s in STAGES), default=-1)

    stages = []
    for index, stage in enumerate(STAGES):
        step = latest.get(stage)
        if step is not None:
            status = step.status
        elif index < reached:
            status = "reused"
        else:
            status = "pending"
        stages.append(
            {
                "stage": stage,
                "label": STAGE_LABELS[stage],
                "status": status,
                "error": (step.error or "") if step is not None else "",
            }
        )
    return {
        "stages": stages,
        "llm_calls": max(0, len(store.llm_calls(run_id)) - llm_baseline),
        "llm_expected": EXPECTED_LLM_CALLS,
    }


def _job_state() -> dict:
    job = current_job()
    if job is None:
        return {"running": False}
    return {
        "running": not job.done,
        "run_id": job.run_id,
        "filename": job.filename,
        "started_at": job.started_at,
        "done": job.done,
        "error": job.error,
        "stale": job.stale,
        "company": job.company,
        **_progress(job.run_id, step_baseline=job.step_baseline, llm_baseline=job.llm_baseline),
    }


def _open_review(run_id: str):
    """The run, its manifest and the checklist recorded with it.

    Reimplements `cli/main.py::_open_review` because that one exits the process
    on a miss. Same two refusals, same reason: an approval has to be about the
    checklist produced *with* the report, not one recomputed later.
    """
    store = job_store()
    run = store.load_run(run_id)
    if run is None:
        tomb = store.purged(run_id)
        if tomb:
            raise WebError(
                f"보관 기간이 지나 삭제된 실행입니다 ({tomb['company']}, {tomb['purged_at']} 삭제).",
                status=404,
            )
        raise WebError(f"그런 실행이 없습니다: {run_id}", status=404)

    manifest_path = store.run_dir(run_id) / MANIFEST_NAME
    if not manifest_path.exists():
        raise WebError(f"이 실행에는 감사기록이 없습니다 ({manifest_path}).", status=409)

    manifest = read_manifest(manifest_path)
    return store, run, manifest, load_checklist(manifest.checklist), ApprovalStore(store)


def _out_dir(run, manifest) -> Path | None:
    if run.output_dir:
        return Path(run.output_dir)
    for artifact in manifest.artifacts:
        return Path(artifact.path).parent
    return None


def _run_status(run) -> str:
    """`running` survives a crash, so it cannot be trusted on its own.

    `finish_run` is only ever called with `"completed"` (pipeline.py), which
    means a failed or interrupted run keeps `status="running"` forever. A run
    in that state with no live job behind it was interrupted, and saying so
    beats a progress bar that never moves.
    """
    if run.status != "running":
        return run.status
    job = current_job()
    if job is not None and job.run_id == run.run_id and not job.done:
        return "running"
    return "interrupted"


def list_runs(limit: int = 20) -> list[dict]:
    store = job_store()
    approvals = ApprovalStore(store)
    rows = []
    for run in store.recent_runs(limit):
        rows.append(
            {
                "run_id": run.run_id,
                "company": run.company,
                "created_at": run.created_at,
                "status": _run_status(run),
                "state": approvals.current(run.run_id).state,
            }
        )
    return rows


def run_detail(run_id: str) -> dict:
    store, run, manifest, checklist, approvals = _open_review(run_id)
    current = approvals.current(run_id)
    out_dir = _out_dir(run, manifest)

    released = []
    if out_dir is not None:
        released_dir = out_dir / RELEASED_DIRNAME
        if released_dir.is_dir():
            released = sorted(p.name for p in released_dir.iterdir() if p.is_file())

    return {
        "run_id": run_id,
        "company": run.company,
        "created_at": run.created_at,
        "status": _run_status(run),
        "state": current.state,
        "out_dir": str(out_dir) if out_dir else "",
        "manifest_lines": manifest.summary_lines(),
        "checklist": {
            "deliverable": checklist.deliverable,
            "items": [
                {"severity": i.severity, "category": i.category, "message": i.message,
                 "where": i.where}
                for i in checklist.items
            ],
        },
        "history": [
            {"state": r.state, "actor": r.actor, "at": r.at, "note": r.note}
            for r in approvals.history(run_id)
        ],
        "released": released,
        "progress": _progress(run_id),
    }


# --- the three decisions ----------------------------------------------------


def act(run_id: str, action: str, *, actor: str = "", note: str = "") -> dict:
    store, run, manifest, checklist, approvals = _open_review(run_id)
    artifacts = {a.format: Path(a.path) for a in manifest.artifacts}
    state = approvals.current(run_id).state

    try:
        if action == "submit":
            do_submit(
                approvals, run_id, actor=actor, checklist=checklist,
                artifacts=artifacts, note=note,
            )
            message = f"검토 요청됨: {run.company}"

        elif action == "approve":
            # No auto-submit, unlike the CLI. There it is a convenience for the
            # single operator typing both commands; here it would collapse
            # 검토자 and 승인자 into one button, which is the one thing the
            # mandatory-review gate exists to prevent.
            if state != "submitted":
                raise WebError("제출된 리포트만 승인할 수 있습니다. 먼저 [검토 완료 · 제출]을 누르세요.")
            record = do_approve(
                approvals, run_id, actor=actor, checklist=checklist,
                artifacts=artifacts, note=note,
            )
            out_dir = _out_dir(run, manifest)
            if out_dir is None:
                raise WebError("산출물 폴더를 찾을 수 없어 전달용 파일을 만들 수 없습니다.")
            released = release_artifacts(
                record, out_dir=out_dir, sources_path=out_dir / SOURCES_FILENAME
            )
            message = f"승인됨: {run.company} · 전달용 파일 {len(released)}건"

        elif action == "reject":
            if not note.strip():
                raise WebError("반려 사유는 필수입니다. 기록에 남는 것이 사유뿐입니다.")
            if state != "submitted":
                raise WebError("제출된 리포트만 반려할 수 있습니다.")
            do_reject(approvals, run_id, actor=actor, note=note, checklist=checklist)
            message = f"반려됨: {run.company}"

        else:
            raise WebError(f"알 수 없는 동작입니다: {action}", status=404)

    except (ApprovalRefused, ReleaseRefused) as exc:
        raise WebError(str(exc), status=409) from exc

    return {"message": message, "detail": run_detail(run_id)}


def open_folder(run_id: str) -> dict:
    """Open the draft folder in the file manager.

    The review step is "open report.docx and edit it", and this is the whole
    reason no upload round-trip exists: the browser and the files are on the
    same machine.
    """
    _store, run, manifest, _checklist, _approvals = _open_review(run_id)
    out_dir = _out_dir(run, manifest)
    if out_dir is None or not out_dir.is_dir():
        raise WebError("산출물 폴더를 찾을 수 없습니다.", status=404)
    if not hasattr(os, "startfile"):
        raise WebError(f"이 환경에서는 폴더를 열 수 없습니다. 경로: {out_dir}")
    os.startfile(out_dir)  # noqa: S606 - a path this process itself recorded
    return {"message": f"폴더를 열었습니다: {out_dir}"}


def released_file(run_id: str, name: str) -> Path:
    """One approved deliverable, or a refusal.

    The only files this server hands out. `released/` has no subdirectories, so
    requiring the resolved parent to be exactly that directory rejects
    traversal, absolute paths and nested names in one comparison.
    """
    _store, run, manifest, _checklist, _approvals = _open_review(run_id)
    out_dir = _out_dir(run, manifest)
    if out_dir is None:
        raise WebError("산출물 폴더를 찾을 수 없습니다.", status=404)

    released_dir = (out_dir / RELEASED_DIRNAME).resolve()
    target = (released_dir / name).resolve()
    if target.parent != released_dir or not target.is_file():
        raise WebError("전달용 파일이 아닙니다.", status=404)
    return target


# --- HTTP -------------------------------------------------------------------

_CONTENT_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".hwp": "application/x-hwp",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}
# A browser will happily hold a connection open on an upload this size; the
# cap is here so a mis-pointed request cannot fill memory.
MAX_UPLOAD_BYTES = 64 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 delimits a response by closing the connection, which leaves
    # `fetch()` waiting on a keep-alive it was promised. 1.1 + an explicit
    # Content-Length on every response is what makes the page work at all.
    protocol_version = "HTTP/1.1"
    # socketserver has no read timeout of its own, so a browser's speculative
    # pre-connect would otherwise hold a worker thread indefinitely.
    timeout = 30

    server_version = "kaia-report"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        # The page polls every few seconds; logging every 200 would bury the
        # one line that matters.
        if args and str(args[1]).startswith(("4", "5")):
            super().log_message(fmt, *args)

    # --- plumbing ---------------------------------------------------------

    def _send(self, body: bytes, status: int = 200, content_type: str = "application/json", extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict | list, status: int = 200) -> None:
        self._send(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"), status)

    def _fail(self, exc: Exception) -> None:
        status = exc.status if isinstance(exc, WebError) else 500
        self._send_json({"error": str(exc)}, status)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD_BYTES:
            raise WebError(f"파일이 너무 큽니다 ({length // 1024 // 1024}MB).", status=413)
        chunks = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _json_body(self) -> dict:
        raw = self._body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebError("요청을 읽을 수 없습니다.") from exc

    # --- routes -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's contract
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        try:
            if not parts:
                self._send(APP_HTML.read_bytes(), content_type="text/html; charset=utf-8")
            elif parts == ["api", "runs"]:
                self._send_json(list_runs())
            elif parts == ["api", "job"]:
                self._send_json(_job_state())
            elif len(parts) == 3 and parts[:2] == ["api", "runs"]:
                self._send_json(run_detail(parts[2]))
            elif len(parts) == 5 and parts[:2] == ["api", "runs"] and parts[3] == "released":
                path = released_file(parts[2], unquote(parts[4]))
                self._send(
                    path.read_bytes(),
                    content_type=_CONTENT_TYPES.get(path.suffix, "application/octet-stream"),
                    extra={"Content-Disposition": f'attachment; filename="{path.name}"'},
                )
            else:
                self._send_json({"error": "없는 주소입니다."}, 404)
        except Exception as exc:  # noqa: BLE001 - every failure is a screen message
            self._fail(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        query = parse_qs(parsed.query)
        try:
            if parts == ["api", "generate"]:
                formats = [f for f in (query.get("formats", ["docx,txt"])[0]).split(",") if f]
                job = start_generate(
                    excel_bytes=self._body(),
                    filename=query.get("filename", ["upload.xlsx"])[0],
                    formats=formats,
                    use_web_research=query.get("web_research", ["1"])[0] != "0",
                    force_rerun=query.get("force", ["0"])[0] == "1",
                )
                self._send_json({"run_id": job.run_id, "started_at": job.started_at})
            elif len(parts) == 4 and parts[:2] == ["api", "runs"]:
                run_id, action = parts[2], parts[3]
                if action == "open":
                    self._send_json(open_folder(run_id))
                else:
                    payload = self._json_body()
                    self._send_json(
                        act(
                            run_id, action,
                            actor=str(payload.get("actor", "")),
                            note=str(payload.get("note", "")),
                        )
                    )
            else:
                self._send_json({"error": "없는 주소입니다."}, 404)
        except Exception as exc:  # noqa: BLE001
            self._fail(exc)


def build_server(port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Bound to 127.0.0.1, never 0.0.0.0 - see the module docstring."""
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


def serve(port: int = DEFAULT_PORT) -> None:
    server = build_server(port)
    print(f"http://127.0.0.1:{port}  (Ctrl+C로 종료)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


__all__ = ["DEFAULT_PORT", "Handler", "Job", "WebError", "build_server", "serve"]
