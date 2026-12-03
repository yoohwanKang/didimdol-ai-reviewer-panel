"""Thin CLI entry point - parses args into a ReportRequest and calls the
engine. Keep all real logic in kaia_report.pipeline / kaia_report.* so a
future web backend can reuse it without duplicating this wiring.
"""
import sys
from pathlib import Path

import typer

from kaia_report.models import ReportRequest
from kaia_report.pipeline import generate_report


def _use_utf8_console() -> None:
    """Make Korean output survive a legacy console codepage.

    A Korean Windows console defaults to cp949, which cannot encode the
    typographic dashes that appear in conflict notes - so printing the
    "담당자 확인 필요" list would raise UnicodeEncodeError and take the whole
    command down *after* the report was already written. The codepage is
    switched where possible and the streams are reconfigured with
    `errors="replace"` so that, worst case, one character renders wrong
    instead of the run failing.
    """
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - not available in every host
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - already wrapped, or not a TextIO
            pass


_use_utf8_console()

app = typer.Typer(help="KAIA 기업진단리포트 생성기")


@app.command()
def check() -> None:
    """설정된 LLM 백엔드를 점검하고, 무엇이 제한되는지 보여줍니다.

    모델을 실제로 호출하지 않습니다 - 유료 백엔드에서 점검 자체가 과금되면
    점검을 꺼리게 되고, 그러면 아무도 하지 않습니다.
    """
    from kaia_report.config import settings
    from kaia_report.narrative.providers import build_provider

    typer.echo(f"provider: {settings.llm_provider}")
    try:
        provider = build_provider()
    except Exception as exc:  # noqa: BLE001
        typer.echo(f"  백엔드를 구성하지 못했습니다: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"  {provider.describe()}")

    caps = provider.capabilities
    # Branched per provider, not "anthropic or else": only `openai_compat` has
    # an endpoint to probe. `claude_cli` has no free health check at all -
    # asking it anything spends a subscription turn - so the honest answer is
    # to say what would confirm it rather than to invent a check.
    if settings.llm_provider == "anthropic":
        has_key = settings.anthropic_api_key is not None
        typer.echo(f"  API 키: {'설정됨' if has_key else '없음 — .env에 ANTHROPIC_API_KEY 필요'}")
    elif settings.llm_provider == "openai_compat":
        typer.echo(f"  엔드포인트 확인: {_probe(provider.base_url)}")
    else:
        typer.echo(
            "  인증 확인: 이 백엔드는 무료 점검 수단이 없습니다 "
            "(호출 1회가 구독 사용량을 씁니다). `claude` 로그인 상태는 터미널에서 확인하세요."
        )

    typer.echo("\n제한 사항:")
    limits = []
    if not caps.tools and not caps.embedded_skill_tools:
        limits.append("도구 호출 불가 → 심사역이 선례·내부DB·공시를 조회하지 않고 판단합니다")
    if not caps.vision:
        limits.append("이미지 판독 불가 → 스캔된 재무제표 페이지를 읽지 못합니다")
    if not caps.server_web_search:
        limits.append("웹 검색 불가 → 공통 웹 리서치를 건너뜁니다")
    if not caps.prompt_cache:
        limits.append("프롬프트 캐시 없음 → 심사역 3인이 같은 근거를 각자 전송합니다")
    if limits:
        for line in limits:
            typer.echo(f"  - {line}")
        typer.echo("\n  제한된 항목은 모두 리포트의 '담당자 확인 필요' 목록에 기록됩니다.")
    else:
        typer.echo("  없음 — 전체 기능 사용 가능")

    typer.echo("\n외부 소스:")
    typer.echo(f"  DART: {_check_dart()}")


def _check_dart() -> str:
    """One real DART call, so "설정됨" never stands in for "동작함".

    Deliberately hits the API rather than just reporting whether a key is
    present: a key in `.env` says nothing about whether it is registered,
    whether the host is reachable, or whether we are being blocked - and each
    of those failures looks identical from the outside until something is
    actually asked. `company.json` on a known company costs one call out of
    20,000 a day and answers all three.
    """
    from kaia_report.config import settings
    from kaia_report.tools.dart_cache import corp_code_cache

    if settings.dart_api_key is None:
        return "키 없음 — .env에 DART_API_KEY를 넣으면 공시·재무를 조회합니다 (없어도 리포트는 생성됩니다)"

    from kaia_report.tools.dart_http import HttpDartClient
    from kaia_report.tools.dart_status import DartError, DartTransportError

    index = corp_code_cache().load()
    index_note = f"기업목록 {index.index.size:,}건 ({index.source})"

    try:
        # retries=0: report the first answer instead of waiting out a
        # backoff to reach the same conclusion.
        with HttpDartClient(retries=0) as client:
            profile = client.company_profile("00126380")  # 삼성전자
    except DartTransportError as exc:
        return f"연결 실패 — {exc}. 방화벽 또는 DART 점검 여부를 확인하세요. ({index_note})"
    except DartError as exc:
        return f"조회 거부 — {exc}. 키가 등록·유효한지 확인하세요. ({index_note})"
    except Exception as exc:  # noqa: BLE001
        return f"점검 실패 — {type(exc).__name__}: {exc} ({index_note})"

    if profile is None:
        return f"응답은 왔지만 기준 기업을 찾지 못했습니다 (DART 응답 형식 변경 가능). {index_note}"
    return f"정상 — {profile.corp_name} 조회 확인 · {index_note}"


def _probe(base_url: str) -> str:
    """Ask the endpoint what models it has. Cheap, and free everywhere."""
    import httpx2

    try:
        with httpx2.Client(timeout=5.0) as client:
            response = client.get(f"{base_url.rstrip('/')}/models")
    except Exception as exc:  # noqa: BLE001
        return f"연결 실패 ({type(exc).__name__}) — 서버가 실행 중인지 확인하세요"
    if response.status_code >= 400:
        return f"응답 {response.status_code}"
    try:
        names = [m.get("id", "?") for m in (response.json().get("data") or [])]
    except Exception:  # noqa: BLE001
        return "연결됨 (모델 목록을 읽지 못함)"
    return f"연결됨 · 사용 가능 모델 {len(names)}개: {', '.join(names[:6]) or '없음'}"


@app.command(hidden=True)
def batch(
    input_dir: Path = typer.Option(
        ..., "--input-dir", help="신청서가 들어 있는 폴더. 기업당 하위 폴더 1개를 권장합니다."
    ),
    output_dir: Path = typer.Option(None, "--output-dir", help="출력 폴더 (기본값: outputs/)"),
    formats: str = typer.Option(
        "docx,txt", "--formats",
        help="생성할 형식 (콤마 구분: docx,txt,hwp). hwp는 한글 설치·정상 동작이 필요하고 "
        "아직 기본값에서 제외되어 있습니다.",
    ),
    web_research: bool = typer.Option(
        True, "--web-research/--no-web-research", help="웹 리서치 사용 여부"
    ),
    resume: bool = typer.Option(
        True, "--resume/--fresh", help="이미 성공한 단계를 재사용합니다."
    ),
    max_concurrent: int = typer.Option(
        None, "--max-concurrent", help="동시에 진행할 리포트 수 (기본 3)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="무엇을 처리할지만 보여주고 실행하지 않습니다."
    ),
) -> None:
    """여러 건을 한 번에 생성합니다. 한 건이 실패해도 나머지는 계속 진행합니다.

    [아직 실사용 전 — `--help` 목록에서 숨김] 예비 보고서 1건을 생성해
    관리자가 검토·승인하는 지금 단계에서는 쓰이지 않습니다. 대량 처리가
    필요해질 때를 위해 코드는 남겨 뒀습니다.

    폴더 구성은 두 가지를 지원합니다:

    
      inputs/가나다랩/진단신청서.xlsx + IR.pdf + 사업계획서.hwp   (권장)
      inputs/가나다랩.xlsx                                       (첨부 없음)

    중단됐거나 일부가 실패했으면 같은 명령을 다시 실행하세요 — 이미 성공한
    단계는 재사용되고 실패한 지점부터 이어서 진행합니다.
    """
    from kaia_report.runtime.batch import (
        DEFAULT_MAX_CONCURRENT_REPORTS,
        discover_batch,
        run_batch,
        write_batch_summary,
    )

    items, problems = discover_batch(
        input_dir,
        output_dir=output_dir,
        formats=[f.strip() for f in formats.split(",")],
        use_web_research=web_research,
        resume=resume,
    )

    for problem in problems:
        typer.echo(f"  ! {problem}", err=True)

    if not items:
        typer.echo("처리할 신청서가 없습니다.", err=True)
        raise typer.Exit(code=1)

    typer.echo(f"{len(items)}건을 처리합니다:")
    for item in items:
        attached = f" + 첨부 {len(item.documents)}건" if item.documents else ""
        typer.echo(f"  {item.label}{attached}")

    if dry_run:
        typer.echo("")
        typer.echo("--dry-run: 실행하지 않았습니다.")
        return

    typer.echo("")

    def report_event(kind: str, payload) -> None:
        if kind == "start":
            typer.echo(f"  … {payload.label}")
            return
        mark = {"completed": "완료", "failed": "실패", "stale": "만료"}.get(payload.status, "?")
        detail = f" ({payload.error})" if payload.error else ""
        reused = f" · 재사용 {len(payload.reused_stages)}단계" if payload.reused_stages else ""
        typer.echo(
            f"  {mark} {payload.label} {payload.duration_s:.0f}초{reused}{detail}"
        )

    outcome = run_batch(
        items,
        max_concurrent=max_concurrent or DEFAULT_MAX_CONCURRENT_REPORTS,
        on_event=report_event,
    )

    typer.echo("")
    for line in outcome.summary_lines():
        typer.echo(line)

    target = Path(output_dir) if output_dir else None
    if target is None:
        from kaia_report.config import settings as _settings

        target = _settings.output_dir
    summary_path = write_batch_summary(outcome, target)
    typer.echo("")
    typer.echo(f"요약: {summary_path}")

    if outcome.failed:
        # A non-zero exit so a scheduled run is visibly not clean, while the
        # reports that did succeed are already written.
        raise typer.Exit(code=1)


@app.command()
def runs(
    limit: int = typer.Option(10, "--limit", help="표시할 실행 개수"),
    run_id: str = typer.Option(None, "--run-id", help="한 실행의 단계별 상세를 봅니다"),
) -> None:
    """저장된 실행 이력을 봅니다 — 어디까지 됐고, 무엇이 재사용됐고, 얼마나 썼는지.

    50건 배치에서 "3건이 실패했다"만 알면 아무것도 못 합니다. 어느 단계에서,
    어떤 이유로 멈췄는지가 다음 행동을 결정합니다.
    """
    from kaia_report.runtime.store import SqliteJobStore

    with SqliteJobStore() as store:
        if run_id:
            record = store.load_run(run_id)
            if record is None:
                tombstone = store.purged(run_id)
                if tombstone is not None:
                    typer.echo(
                        f"{run_id} ({tombstone['company']})는 보관 기간이 지나 "
                        f"{tombstone['purged_at']}에 삭제되었습니다.",
                        err=True,
                    )
                else:
                    typer.echo(f"그런 실행이 없습니다: {run_id}", err=True)
                raise typer.Exit(code=1)
            typer.echo(f"{record.run_id}  {record.company}  [{record.status}]")
            typer.echo(f"  기준일 {record.as_of} · 시작 {record.created_at}")
            for step in store.steps(record.run_id):
                mark = {"completed": "✓", "failed": "✗", "running": "…"}.get(step.status, "?")
                label = step.stage if not step.key else f"{step.stage}:{step.key}"
                took = f" {step.duration_ms}ms" if step.duration_ms is not None else ""
                typer.echo(f"  {mark} {label}{took}")
                if step.error:
                    typer.echo(f"      {step.error}")
            usage = store.usage_totals(record.run_id)
            cost = "미측정" if usage["cost_usd"] is None else f"${usage['cost_usd']:.2f}"
            typer.echo(
                f"  LLM {usage['calls']}회 · 입력 {usage['input_tokens']:,} "
                f"· 출력 {usage['output_tokens']:,} · 비용 {cost}"
            )
            return

        recent = store.recent_runs(limit)
        if not recent:
            typer.echo("저장된 실행이 없습니다. `generate`를 --resume(기본값)으로 실행하면 기록됩니다.")
            return
        for record in recent:
            steps = store.steps(record.run_id)
            failed = sum(1 for s in steps if s.status == "failed")
            done = sum(1 for s in steps if s.status == "completed")
            usage = store.usage_totals(record.run_id)
            note = f" · 실패 {failed}건" if failed else ""
            typer.echo(
                f"{record.run_id}  {record.company:<16} [{record.status}] "
                f"단계 {done}완료{note} · LLM {usage['calls']}회 · {record.created_at}"
            )
        typer.echo("\n한 실행의 상세: kaia-report runs --run-id <run_id>")


def _load_checklist(manifest) -> "ReviewChecklist":
    from kaia_report.review.checklist import load_checklist

    return load_checklist(getattr(manifest, "checklist", None))


def _open_review(run_id: str):
    """The run, its manifest and its checklist - or a clean exit saying why not.

    Read from the recorded manifest rather than recomputed: an approval has to
    be about the checklist that was actually produced with the report, not one
    derived again later from possibly-changed inputs.
    """
    from kaia_report.audit.manifest import MANIFEST_NAME, read_manifest
    from kaia_report.review.approval import ApprovalStore
    from kaia_report.runtime.store import job_store

    store = job_store()
    run = store.load_run(run_id)
    if run is None:
        typer.echo(f"그런 실행이 없습니다: {run_id}", err=True)
        typer.echo("  `kaia-report runs`로 목록을 확인하세요.", err=True)
        raise typer.Exit(code=1)

    manifest_path = store.run_dir(run_id) / MANIFEST_NAME
    if not manifest_path.exists():
        typer.echo(f"이 실행에는 감사기록이 없습니다 ({manifest_path}).", err=True)
        typer.echo("  --resume 없이 생성된 실행은 검토·승인할 수 없습니다.", err=True)
        raise typer.Exit(code=1)

    manifest = read_manifest(manifest_path)
    return store, run, manifest, _load_checklist(manifest), ApprovalStore(store)


@app.command()
def review(
    run_id: str = typer.Option(None, "--run-id", help="검토할 실행. 생략하면 대기 목록을 봅니다."),
) -> None:
    """이 리포트를 전달하기 전에 확인해야 할 것을 보여줍니다.

    체크리스트는 실행 기록에서 결정론적으로 도출된 것이며, 모델이 작성한 것이
    아닙니다. 차단 항목이 하나라도 남아 있으면 승인할 수 없습니다.
    """
    from kaia_report.review.approval import ApprovalStore
    from kaia_report.runtime.store import job_store

    if not run_id:
        approvals = ApprovalStore(job_store())
        waiting = approvals.awaiting()
        fixes = approvals.needs_fix()
        if not waiting and not fixes:
            typer.echo("검토 요청된 리포트가 없습니다.")
            typer.echo("  `kaia-report review --run-id <id>`로 특정 실행을 확인할 수 있습니다.")
            return
        if waiting:
            typer.echo(f"승인 대기 {len(waiting)}건 (승인자가 확인할 것):")
            for record in waiting:
                typer.echo(f"  {record.run_id}  제출 {record.actor} · {record.at}")
        if fixes:
            if waiting:
                typer.echo("")
            typer.echo(f"반려됨, 수정 필요 {len(fixes)}건 (검토자가 고칠 것):")
            for record in fixes:
                note = f" — {record.note}" if record.note else ""
                typer.echo(f"  {record.run_id}  반려 {record.actor} · {record.at}{note}")
        return

    _store, run, manifest, checklist, approvals = _open_review(run_id)

    typer.echo(f"{run.company} · {run_id}")
    for line in manifest.summary_lines():
        typer.echo(f"  {line}")

    typer.echo("")
    for line in checklist.summary_lines():
        typer.echo(line)

    typer.echo("")
    typer.echo("현재 상태:")
    for line in approvals.current(run_id).summary_lines():
        typer.echo(f"  {line}")

    appendix = _appendix_path(manifest)
    if appendix:
        typer.echo("")
        typer.echo(f"내부 검토 부록: {appendix}")
        typer.echo("  (심사역 원본 의견 · 출처 표 · 불일치 상세 — 투자사 전달 금지)")

    # State-aware, so the hint matches whoever's turn it actually is - a
    # 검토자 sees "submit" (draft, or after a rejection), a 승인자 sees
    # "approve/reject" (submitted). Separated roles only work in practice if
    # each side is told their own next action, not a single fixed hint.
    state = approvals.current(run_id).state
    typer.echo("")
    if state in ("draft", "rejected"):
        typer.echo(f"제출: kaia-report submit --run-id {run_id}")
    elif state == "submitted" and checklist.deliverable:
        typer.echo(f"승인: kaia-report approve --run-id {run_id}")
        typer.echo(f"반려: kaia-report reject --run-id {run_id} --note <사유>")
    elif state == "submitted":
        typer.echo(f"차단 항목이 있어 승인할 수 없습니다. 반려: kaia-report reject --run-id {run_id} --note <사유>")


def _appendix_path(manifest):
    from kaia_report.review.appendix import APPENDIX_FILENAME

    for artifact in manifest.artifacts:
        candidate = Path(artifact.path).parent / APPENDIX_FILENAME
        if candidate.exists():
            return candidate
    return None


@app.command()
def submit(
    run_id: str = typer.Option(..., "--run-id", help="제출할 실행"),
    actor: str = typer.Option(
        "", "--actor", help="담당자 이름 (선택 — 생략하면 '관리자'로 기록됩니다)"
    ),
    note: str = typer.Option("", "--note", help="메모 (선택)"),
) -> None:
    """검토자가 초안(직접 수정했다면 그 수정본)을 승인자에게 넘깁니다.

    검토자와 승인자가 다른 사람인 흐름의 첫 단계입니다 - 이 명령을 실행해야
    `kaia-report review`의 승인 대기 목록에 나타납니다. 초안을 워드에서
    직접 고친 뒤 실행해도 되고, 고치지 않고 그대로 넘겨도 됩니다: 현재
    파일 내용의 해시가 이 시점에 찍힙니다. 반려된 실행에도 다시 쓸 수
    있습니다(사유를 고친 뒤 재제출).

    한 사람이 검토와 승인을 모두 한다면 이 명령 없이 바로 `approve`를
    실행해도 됩니다 - `approve`는 아직 제출 전이면 자동으로 제출부터
    처리합니다.
    """
    from kaia_report.review.approval import ApprovalRefused
    from kaia_report.review.approval import submit as do_submit

    _store, run, manifest, checklist, approvals = _open_review(run_id)
    artifacts = {a.format: Path(a.path) for a in manifest.artifacts}

    try:
        record = do_submit(
            approvals, run_id, actor=actor, checklist=checklist, artifacts=artifacts, note=note,
        )
    except ApprovalRefused as exc:
        typer.echo(f"제출할 수 없습니다: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"검토 요청됨: {run.company} · {run_id}")
    for line in record.summary_lines():
        typer.echo(f"  {line}")
    typer.echo("")
    typer.echo(f"승인자 확인: kaia-report review --run-id {run_id}")


@app.command()
def approve(
    run_id: str = typer.Option(..., "--run-id", help="승인할 실행"),
    actor: str = typer.Option(
        "", "--actor", help="담당자 이름 (선택 — 생략하면 '관리자'로 기록됩니다)"
    ),
    note: str = typer.Option("", "--note", help="승인 의견 (선택)"),
) -> None:
    """리포트를 관리자가 검토했다고 표시하고, 전달용 파일을 released/ 폴더로 내보냅니다.

    차단 항목이 남아 있으면 거부됩니다. 승인 시점의 체크리스트 해시와 산출물
    해시가 기록되므로, 이후 파일이 변경되면 `verify`가 잡아냅니다.

    KAIA 결정(2026-09-10): 승인자 이름 기재는 필요 없습니다 — --actor를 생략해도
    됩니다. 대신 시스템이 강제하는 것은 "관리자가 이 명령을 실행해야만 전달용
    파일이 생성된다"는 것입니다. `generate`가 만드는 초안은 그 자체로는 전달용이
    아니고, released/ 폴더의 파일만 이 명령을 거쳐야 존재합니다.
    """
    from kaia_report.review.approval import ApprovalRefused
    from kaia_report.review.approval import approve as do_approve
    from kaia_report.review.approval import submit as do_submit
    from kaia_report.review.release import ReleaseRefused, release_artifacts
    from kaia_report.review.sources import SOURCES_FILENAME

    _store, run, manifest, checklist, approvals = _open_review(run_id)
    artifacts = {a.format: Path(a.path) for a in manifest.artifacts}

    current = approvals.current(run_id)
    try:
        # Submitting first when nobody has: approving your own report without
        # a submit step is the normal single-operator case, and forcing two
        # commands for it would only teach people to skip the review.
        if current.state in ("draft", "approved"):
            if current.state == "draft":
                do_submit(
                    approvals, run_id, actor=actor, checklist=checklist,
                    artifacts=artifacts, note="검토 시작",
                )
        record = do_approve(
            approvals, run_id, actor=actor, checklist=checklist,
            artifacts=artifacts, note=note,
        )
        out_dir = next(iter(artifacts.values())).parent
        released = release_artifacts(
            record, out_dir=out_dir, sources_path=out_dir / SOURCES_FILENAME
        )
    except (ApprovalRefused, ReleaseRefused) as exc:
        typer.echo(f"승인할 수 없습니다: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"승인됨: {run.company} · {run_id}")
    for line in record.summary_lines():
        typer.echo(f"  {line}")
    typer.echo("")
    typer.echo("투자사에 전달할 파일 (released/):")
    for fmt, path in released.items():
        typer.echo(f"  {fmt}: {path}")
    typer.echo("  (그 외 폴더의 파일은 초안·내부용입니다 — 함께 보내지 마세요.)")


@app.command()
def reject(
    run_id: str = typer.Option(..., "--run-id", help="반송할 실행"),
    actor: str = typer.Option(
        "", "--actor", help="담당자 이름 (선택 — 생략하면 '관리자'로 기록됩니다)"
    ),
    note: str = typer.Option(..., "--note", help="반송 사유. 필수입니다."),
) -> None:
    """리포트를 반송합니다. 사유가 기록의 전부이므로 필수입니다."""
    from kaia_report.review.approval import ApprovalRefused
    from kaia_report.review.approval import reject as do_reject
    from kaia_report.review.approval import submit as do_submit

    _store, run, _manifest, checklist, approvals = _open_review(run_id)
    try:
        if approvals.current(run_id).state == "draft":
            do_submit(approvals, run_id, actor=actor, checklist=checklist, note="검토 시작")
        record = do_reject(approvals, run_id, actor=actor, note=note, checklist=checklist)
    except ApprovalRefused as exc:
        typer.echo(f"반송할 수 없습니다: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"반송됨: {run.company} · {run_id}")
    for line in record.summary_lines():
        typer.echo(f"  {line}")


@app.command()
def verify(
    run_id: str = typer.Option(..., "--run-id", help="확인할 실행"),
) -> None:
    """산출물이 기록과 같은지 두 가지 기준으로 확인합니다.

    (1) 승인된 파일이 **승인 당시**의 내용과 같은지 - 다르면 승인 이후
    수정된 것이므로 경고입니다. (2) 지금 파일이 **최초 생성(AI 렌더)**
    시점의 내용과 같은지 - 이건 검토자가 초안을 정상적으로 고쳤다면
    당연히 다르므로, 참고사항일 뿐 경고가 아닙니다. 이 둘을 하나로
    합치면 정상적인 검토 편집이 "승인 이후 변조된 파일"처럼 보입니다.
    """
    from kaia_report.audit.manifest import verify_artifacts
    from kaia_report.review.approval import verify_released

    _store, run, manifest, _checklist, approvals = _open_review(run_id)

    typer.echo(f"{run.company} · {run_id}")
    record = approvals.current(run_id)
    typer.echo(f"  상태: {record.state}")

    released_problems = verify_released(approvals, run_id)
    render_diffs = verify_artifacts(manifest)

    if not released_problems and not render_diffs:
        typer.echo("  산출물이 기록과 일치합니다.")
        return

    if released_problems:
        typer.echo("  승인 이후 변경됨 (확인 필요):")
        for problem in released_problems:
            typer.echo(f"    ! {problem}", err=True)

    if render_diffs:
        typer.echo(
            "  최초 생성 시점과 다름 (검토자가 정상적으로 수정했다면 당연한 결과 - 경고 아님):"
        )
        for diff in render_diffs:
            typer.echo(f"    · {diff}")


@app.command()
def serve(
    port: int = typer.Option(8765, "--port", help="열 포트 (기본 8765)"),
) -> None:
    """브라우저에서 쓰는 내부 화면을 띄웁니다 (초안 생성 · 검토 · 승인).

    이 PC에서만 접속됩니다(127.0.0.1). 사내 공유용이지 배포용이 아니라
    로그인이 없으므로, 접속할 수 있는 사람은 곧 승인할 수 있는 사람입니다.
    전달용 파일(released/)만 브라우저로 내려받을 수 있고, 내부 검토 부록은
    화면으로 나가지 않습니다.
    """
    from web.server import serve as run_server

    run_server(port=port)


@app.command()
def retention(
    days: int = typer.Option(None, "--days", help="보관 기간(일). 생략하면 설정값을 사용합니다."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="삭제하지 않고 대상만 봅니다."
    ),
) -> None:
    """보관 기간이 지난 실행 데이터를 삭제합니다.

    KAIA 결정(2026-09-10): 우선 한 달만 보관합니다. 실행의 내부 작업 파일
    (data/runs/<run_id>/), 감사기록(steps·llm_calls), 승인 이력, 산출물 폴더
    (outputs/<회사>_<날짜>/ — 초안과 released/ 포함), 그리고 웹 화면에서
    업로드한 엑셀(data/uploads/<날짜>/)이 함께 삭제됩니다.

    검토 대기(submitted) 중인 실행은 건너뜁니다 — 관리자가 아직 확인하지
    않은 리포트가 보관 기간만으로 사라지면 안 됩니다. 삭제된 실행은
    완전히 지워지지 않고 회사명·시각만 남긴 기록으로 표시됩니다
    (`kaia-report runs --run-id <id>`에서 확인 가능).
    """
    from kaia_report.config import settings
    from kaia_report.runtime.retention import purge_expired, purge_uploads
    from kaia_report.runtime.store import job_store

    retention_days = days if days is not None else settings.retention_days
    store = job_store()
    results = purge_expired(store, retention_days=retention_days, dry_run=dry_run)
    # The web UI's uploaded Excel files, which no run row points at.
    results += purge_uploads(retention_days=retention_days, dry_run=dry_run)

    if not results:
        typer.echo(f"보관 기간({retention_days}일)을 넘은 실행이 없습니다.")
        return

    verb = "대상" if dry_run else "삭제됨"
    for result in results:
        if result.skipped:
            typer.echo(f"  건너뜀 {result.run_id} ({result.company}) — {result.skipped_reason}")
            continue
        typer.echo(f"  {verb} {result.run_id} ({result.company}, {result.created_at})")
        for path in result.removed_paths:
            typer.echo(f"    - {path}")

    purged = sum(1 for r in results if not r.skipped)
    skipped = sum(1 for r in results if r.skipped)
    typer.echo(f"\n{'대상' if dry_run else '삭제'} {purged}건 · 건너뜀 {skipped}건")


@app.command(name="feedback-ingest")
def feedback_ingest(
    run_id: str = typer.Option(..., "--run-id", help="원본 리포트의 실행 ID"),
    edited: Path = typer.Option(..., "--edited", help="담당자가 고친 최종 docx 경로"),
    actor: str = typer.Option(..., "--actor", help="담당자 이름. 기록에 남습니다."),
    format: str = typer.Option("docx", "--format", help="비교할 산출물 형식"),
) -> None:
    """담당자가 고친 최종 docx를 AI 초안과 대조해 피드백으로 쌓습니다 (A11).

    AI 초안은 렌더 직후 아무도 손대지 않은 `ai_draft/` 사본입니다 - 제출
    시점의 파일이 아닙니다. 검토자가 첫 제출 전에 이미 고치는 것이 정상
    흐름이라, "첫 제출본"은 이미 사람이 고친 뒤일 수 있습니다. 자동으로
    프롬프트나 임계값을 고치지 않습니다 - `feedback-report`로 누적된
    패턴을 보고, 사람이 직접 반영 여부를 결정하세요.
    """
    from kaia_report.feedback.ingest import FeedbackIngestError, ingest_docx_feedback

    if not edited.exists():
        typer.echo(f"수정본 파일이 없습니다: {edited}", err=True)
        raise typer.Exit(code=1)

    _store, run, manifest, _checklist, approvals = _open_review(run_id)
    ai_draft = next((a for a in manifest.ai_draft if a.format == format), None)
    if ai_draft is None:
        typer.echo(
            f"이 실행에는 '{format}' 형식의 AI 초안 기록이 없습니다 (manifest.ai_draft).",
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        entry = ingest_docx_feedback(
            run_id, edited, actor=actor, approvals=approvals,
            ai_draft_path=Path(ai_draft.path), ai_draft_sha256=ai_draft.sha256,
            company_name=run.company, format=format,
        )
    except FeedbackIngestError as exc:
        typer.echo(f"피드백을 반영할 수 없습니다: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    changed = entry.changed_sections
    if not changed:
        typer.echo(f"{run.company} · {run_id} — 수정된 섹션이 없습니다.")
        return
    typer.echo(f"{run.company} · {run_id} — {len(changed)}개 섹션 수정 감지")
    for section in changed:
        typer.echo(f"  {section.field}: {', '.join(section.edit_classes)}")


@app.command(name="feedback-report")
def feedback_report(
    min_count: int = typer.Option(3, "--min-count", help="반복 패턴으로 표시할 최소 건수"),
) -> None:
    """누적된 피드백에서 반복되는 패턴을 사람이 읽을 제안으로 보여줍니다.

    자동 반영은 없습니다 — 여기 나온 신호를 보고 prompts.py / rules.py /
    checklist.py / 페르소나 JSON을 직접 고칠지는 사람이 결정합니다.
    """
    from kaia_report.feedback.proposal import render_proposal
    from kaia_report.feedback.store import load_entries

    entries = load_entries()
    typer.echo(render_proposal(entries, min_count=min_count))


@app.command(hidden=True)
def costs(
    run_id: str = typer.Option(None, "--run-id", help="한 리포트의 비용 상세"),
    months: int = typer.Option(6, "--months", help="월별 집계에 포함할 개월 수"),
    limit: int = typer.Option(10, "--limit", help="리포트별 목록 개수"),
) -> None:
    """무엇에 얼마가 들었는지 — 스테이지별·모델별·월별.

    [아직 실사용 전 — `--help` 목록에서 숨김] 구독 백엔드에서는 쌓이는
    비용 데이터가 실제 지출이 아닌 환산치뿐이라 지금 단계에서는 참고용도
    못 됩니다. 유료 API로 전환한 뒤 실측 예산 근거로 쓰기 위해 남겨
    뒀습니다.

    구독 백엔드로 돌린 실행의 금액은 실제 지불액이 아니라, 같은 작업을 유료
    API로 했을 때의 환산 비용입니다. 유료 전환에 필요한 예산을 추측이 아니라
    측정으로 답하기 위해 지금부터 쌓아 둡니다.
    """
    from kaia_report.config import settings as cfg
    from kaia_report.cost.pricing import price_table
    from kaia_report.cost.report import (
        MonthlyCost,
        budget_lines,
        per_report_lines,
        summarize_calls,
    )
    from kaia_report.runtime.store import job_store

    store = job_store()
    table = price_table()

    if run_id:
        run = store.load_run(run_id)
        if run is None:
            typer.echo(f"그런 실행이 없습니다: {run_id}", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"{run.company} · {run_id}")
        for line in summarize_calls(store.llm_calls(run_id)).summary_lines():
            typer.echo("  " + line if line else "")
        return

    calls = store.all_llm_calls()
    if not calls:
        typer.echo("기록된 모델 호출이 없습니다.")
        typer.echo("  --resume(기본값)으로 생성한 실행부터 비용이 기록됩니다.")
        return

    typer.echo("전체:")
    for line in summarize_calls(calls).summary_lines():
        typer.echo("  " + line if line else "")

    typer.echo("")
    rollup = [
        MonthlyCost(
            month=row["month"] or "?",
            runs=int(row["runs"] or 0),
            calls=int(row["calls"] or 0),
            cost_usd=float(row["cost_usd"] or 0.0),
            unpriced_calls=int(row["unpriced"] or 0),
        )
        for row in store.cost_by_month(months)
    ]
    for line in budget_lines(rollup, cfg.monthly_cost_budget_usd):
        typer.echo(line)

    rows = [r for r in store.cost_by_run(limit) if int(r.get("calls") or 0)]
    if rows:
        typer.echo("")
        for line in per_report_lines(rows):
            typer.echo(line)

    if table.unpriced_models:
        typer.echo("")
        typer.echo(f"가격표 {table.version} — 단가 미등록 모델:")
        for name in table.unpriced_models:
            typer.echo(f"  {name}")
        typer.echo(
            "  Console의 요금 페이지에서 확인한 값을 data/pricing/anthropic.json에 "
            "넣고 version을 올리세요. 추측한 단가는 넣지 마세요 — 틀린 금액은 "
            "의심할 이유조차 남기지 않습니다."
        )

    typer.echo("")
    typer.echo(
        f"리포트당 상한: 경고 ${cfg.report_cost_warn_usd:.2f} / "
        f"중단 ${cfg.report_cost_abort_usd:.2f} (.env로 조정)"
    )


@app.command(name="eval", hidden=True)
def eval_cmd(
    record: bool = typer.Option(
        False, "--record", help="실제 백엔드로 한 번 실행해 응답을 녹음합니다 (비용 발생)."
    ),
    extend: bool = typer.Option(
        False, "--extend", help="기존 녹음은 재생하고 없는 것만 추가로 녹음합니다."
    ),
    case: list[str] = typer.Option([], "--case", help="특정 케이스만 실행 (여러 번 지정 가능)"),
    root: Path = typer.Option(None, "--root", help="골든셋 폴더 (기본값: data/golden_set)"),
    output_dir: Path = typer.Option(None, "--output-dir", help="산출물 폴더"),
) -> None:
    """골든셋을 실행하고 채점합니다.

    [아직 실사용 전 — `--help` 목록에서 숨김] 기본 모드(재생)가 필요로 하는
    녹음 파일(data/golden_set/*/cassette.json)이 아직 없어 `--record` 없이는
    바로 실패합니다. 프롬프트 회귀를 자동으로 잡을 수 있게 되면 다시 쓸
    것을 염두에 두고 남겨 뒀습니다.

    기본은 재생(replay)입니다 — 녹음된 응답으로 돌기 때문에 무료이고 오프라인이며,
    같은 입력에 같은 결과가 나옵니다. 프롬프트를 고친 뒤 이걸 돌리면 무엇이
    달라졌는지 문서 수준까지 비교할 수 있습니다.

    --record는 실제 모델을 호출합니다. 골든 케이스는 과거 기업이므로 웹 검색은
    항상 꺼진 상태로 실행됩니다 (결과 누출 방지).
    """
    from kaia_report.eval.cassette import CassetteEmpty, CassetteMiss
    from kaia_report.eval.runner import run_golden_set

    if record and extend:
        typer.echo("--record와 --extend는 함께 쓸 수 없습니다.", err=True)
        raise typer.Exit(code=1)
    mode = "record" if record else ("extend" if extend else "replay")

    if mode in ("record", "extend"):
        from kaia_report.config import settings as cfg

        typer.echo(
            f"주의: 실제 백엔드({cfg.llm_provider})를 호출합니다. "
            "웹 검색은 결과 누출 방지를 위해 강제로 꺼집니다."
        )

    try:
        run = run_golden_set(
            mode=mode, root=root, output_dir=output_dir, only=case,
        )
    except CassetteEmpty as exc:
        typer.echo(f"{exc}", err=True)
        raise typer.Exit(code=1) from exc
    except CassetteMiss as exc:
        typer.echo(f"{exc}", err=True)
        raise typer.Exit(code=1) from exc

    for line in run.summary_lines():
        typer.echo(line)

    if run.scorecard.scores:
        typer.echo("")
        for score in run.scorecard.scores:
            for line in score.summary_lines():
                typer.echo(line)

    if run.scorecard.failed or run.problems:
        raise typer.Exit(code=1)


@app.command()
def generate(
    excel: Path = typer.Option(..., "--excel", help="스타트업 데이터 Excel 파일 경로"),
    document: list[Path] = typer.Option(
        [],
        "--document",
        "-d",
        help="첨부 문서 (IR deck, 사업계획서, 재무제표 등). 여러 번 지정할 수 있습니다.",
    ),
    documents_dir: Path = typer.Option(
        None, "--documents-dir", help="첨부 문서가 들어 있는 폴더 (하위 폴더는 읽지 않습니다)"
    ),
    formats: str = typer.Option(
        "docx,txt", "--formats",
        help="생성할 형식 (콤마 구분: docx,txt,hwp). hwp는 한글 설치·정상 동작이 필요하고 "
        "아직 기본값에서 제외되어 있습니다.",
    ),
    output_dir: Path = typer.Option(None, "--output-dir", help="출력 폴더 (기본값: outputs/)"),
    web_research: bool = typer.Option(
        True, "--web-research/--no-web-research", help="웹 리서치 사용 여부"
    ),
    resume: bool = typer.Option(
        True,
        "--resume/--fresh",
        help="이미 성공한 단계를 재사용합니다. --fresh는 같은 입력이어도 처음부터 다시 실행합니다.",
    ),
):
    """기업 진단 리포트 초안을 생성합니다. 이 초안은 그 자체로 전달용이 아닙니다.

    순서: generate(이 명령) → 검토자가 초안을 확인·수정 → submit → 승인자가
    approve 또는 reject. approve가 성공해야만 released/ 폴더에 투자사
    전달용 파일이 생깁니다 - generate가 만드는 파일을 곧바로 보내지 마세요.
    """
    document_paths = list(document)
    if documents_dir is not None:
        if not documents_dir.is_dir():
            typer.echo(f"문서 폴더를 찾을 수 없습니다: {documents_dir}", err=True)
            raise typer.Exit(code=1)
        document_paths.extend(sorted(p for p in documents_dir.iterdir() if p.is_file()))

    request = ReportRequest(
        excel_path=excel,
        document_paths=document_paths,
        output_dir=output_dir,
        formats=[f.strip() for f in formats.split(",")],
        use_web_research=web_research,
        # `--fresh` still records the run - it only declines to reuse what an
        # earlier attempt produced - so a deliberate redo keeps its manifest.
        resume=True,
        force_rerun=not resume,
    )
    try:
        result = generate_report(request)
    except Exception as e:
        typer.echo(f"리포트 생성 실패: {e}", err=True)
        if resume:
            # The run store is the point: the stages that already succeeded are
            # still there, so the fix is to run the same command again rather
            # than to start over and pay for them twice.
            typer.echo(
                "  이미 성공한 단계는 저장되어 있습니다. 원인을 고친 뒤 같은 명령을 "
                "다시 실행하면 실패한 단계부터 이어서 진행합니다.",
                err=True,
            )
        raise typer.Exit(code=1) from e

    typer.echo(f"초안 완료: {result.company_name}")
    typer.echo("  (아래는 초안입니다 — 투자사에 전달하지 마세요. 관리자 검토·승인 후")
    typer.echo(f"   released/ 폴더에 전달용 파일이 생성됩니다: kaia-report approve --run-id <id>)")
    for fmt, path in result.output_files.items():
        typer.echo(f"  {fmt}: {path}")
    if result.sources_path:
        # Report content, not an internal note: the official form has no
        # 자료 출처 및 추가 확인사항 section, so it ships as its own file - and a
        # file nobody is told about is a file nobody opens.
        typer.echo(f"  자료 출처 및 추가 확인사항: {result.sources_path}")
    if result.run_id:
        typer.echo(f"  run_id: {result.run_id}")
    if result.manifest_path:
        typer.echo(f"  감사기록: {result.manifest_path}")
    if result.reused_stages:
        # Said out loud: a resume that cannot be seen is indistinguishable
        # from a resume that is not happening.
        typer.echo(f"  이전 실행에서 재사용: {', '.join(result.reused_stages)}")
    if result.cost_note:
        typer.echo(f"  비용: {result.cost_note}")

    if result.fact_check and not result.fact_check.passed:
        typer.echo("주의: 팩트체크에서 다음 항목이 발견되었습니다:")
        for issue in result.fact_check.issues:
            typer.echo(f"  - [{issue.section}] {issue.problematic_text}: {issue.reason}")

    # Derived from what actually happened during ingestion, not from the
    # model's account of it - so this is the list a person has to clear before
    # the report leaves KAIA.
    if result.open_items:
        typer.echo(f"\n담당자 확인 필요 ({len(result.open_items)}건):")
        for item in result.open_items:
            typer.echo(f"  - {item}")


if __name__ == "__main__":
    app()
