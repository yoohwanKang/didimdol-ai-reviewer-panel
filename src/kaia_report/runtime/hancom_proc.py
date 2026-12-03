"""Running 한글 under a hard timeout, and cleaning up after it.

**Retry logic is useless against this failure and a timeout is the only
defence.** 한글's automation hangs rather than erroring: when
`register_module()` fails to find its security-bypass DLL, the next
open/save call blocks forever on an invisible confirmation dialog. This
project has already lost 27+ minutes to exactly that - no exception, no
crash, no output. A timeout cannot be enforced from inside the process that
is blocked on the COM call, so the render runs as a child process and this
module is what holds the clock.

Three things follow from that, and the third is the one worth being careful
about:

**One process per render, not one per batch.** A 한글 instance that has hung
once cannot be trusted again, and a short-lived process makes "kill it" a
complete recovery rather than a partial one.

**A timeout kills the tree, not the process.** `python` spawns `Hwp.exe` as a
separate process; killing only the child leaves the 한글 instance holding its
document lock, and the next report in the batch inherits the problem.

**Orphans are harvested by difference, never by name.** Any `Hwp.exe` that
appeared *while our child was running* is ours to remove. Any that existed
beforehand belongs to the person using the machine, and killing it would
close their unsaved document. So the PID list is snapshotted before launch
and only the newcomers are touched. On the eventual shared Windows worker
this distinction stops being a courtesy and becomes the difference between a
cleanup and an incident.

**The harvest runs after a success too, because `quit()` leaks.** Measured on
the development machine: four orphaned `Hwp.exe` processes were running, two
of them for over ninety hours, at 40-95MB each - left behind by
`hwp.quit(save=False)` calls that returned normally. It is intermittent, not
constant, which is exactly what makes it accumulate unnoticed; fifty reports
a month would reach gigabytes. The cost of harvesting on success is a
seconds-wide window in which a person opening 한글 by hand during a render
would have it closed. That is a real cost, and it is the smaller one - and it
disappears entirely on a dedicated worker, where nobody is using 한글
interactively.

A timeout is reported as a failed step, not raised as a batch failure: the
other forty-nine reports have nothing to do with this one hanging.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from kaia_report.config import settings
from kaia_report.documents.field_schema import ReportFields
from kaia_report.runtime.lanes import lane

# The 한글 process name. Verified against 한글 Office 2020's install tree
# (HOffice110/Bin/Hwp.exe); the converter and print-manager helpers are
# separate images and are not ours to kill.
HANCOM_IMAGE = "Hwp.exe"

# After the tree kill, how long to let the OS actually reap before harvesting.
_REAP_GRACE_S = 1.0


class HancomTimeout(RuntimeError):
    """한글 did not finish in time and was killed."""


class HancomRenderError(RuntimeError):
    """한글 ran and failed. Distinct from a timeout: this one has a reason."""


@dataclass
class RenderOutcome:
    """What happened, in enough detail for the review checklist."""

    ok: bool
    output_path: Path | None = None
    error: str = ""
    timed_out: bool = False
    duration_s: float = 0.0
    # How long this render waited for the single 한글 slot. Reported so a
    # batch can tell "한글이 느리다" from "한글 차례를 기다렸다".
    lane_wait_s: float = 0.0
    # PIDs we killed. Recorded because "we had to kill 한글" is a fact the
    # operator should see accumulating, not one to swallow.
    killed_pids: list[int] = field(default_factory=list)
    stderr_tail: str = ""


# --- process inspection, injectable so the tests never touch the OS --------


def list_hancom_pids(image: str = HANCOM_IMAGE) -> set[int]:
    """PIDs of running 한글 processes, or an empty set if we cannot tell.

    Empty-on-failure is deliberate: an unreadable process list must mean "we
    do not know which ones are ours", and therefore that nothing gets killed.
    Guessing in the other direction ends someone's unsaved document.
    """
    if sys.platform != "win32":
        return set()
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()

    pids: set[int] = set()
    for line in completed.stdout.splitlines():
        parts = [p.strip('" ') for p in line.split('","')]
        if len(parts) < 2 or not parts[0].lower().startswith(image.lower()[:4]):
            continue
        try:
            pids.add(int(parts[1]))
        except ValueError:
            continue
    return pids


def kill_pid(pid: int, *, tree: bool = False) -> None:
    if sys.platform != "win32":  # pragma: no cover - Windows-only path
        return
    command = ["taskkill", "/F"] + (["/T"] if tree else []) + ["/PID", str(pid)]
    try:
        subprocess.run(command, capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _worker_command(request: Path, result: Path) -> list[str]:
    return [sys.executable, "-m", "kaia_report.documents.hwp_worker", str(request), str(result)]


def render_hwp_isolated(
    fields: ReportFields,
    output_path: Path,
    template_path: Path | None = None,
    *,
    timeout_s: float | None = None,
    # A factory, not a fixed argv: the supervisor owns the request and result
    # paths, so anything standing in for the worker has to be handed them.
    worker_command: Callable[[Path, Path], Sequence[str]] | None = None,
    pid_lister: Callable[[], set[int]] = list_hancom_pids,
    killer: Callable[..., None] = kill_pid,
    sleep: Callable[[float], None] = time.sleep,
    # Off only where a person is known to be using 한글 by hand at the same
    # time; see the module docstring for the trade-off this settles.
    harvest_on_success: bool = True,
) -> RenderOutcome:
    """Render one HWP report in a child process, killed if it hangs.

    Returns an outcome rather than raising, so a caller rendering fifty
    reports records this one as failed and moves on. `render_hwp` raises for
    the single-report path, where a silent failure would be worse.
    """
    timeout = timeout_s if timeout_s is not None else settings.hancom_timeout_s
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Taken here and nowhere else. 한글 is COM automation against a desktop
    # application: two renders at once contend for the same document lock and
    # the loser hangs rather than erroring, which is the failure this whole
    # module exists to prevent. Serialising it costs the batch about
    # seventeen minutes across fifty reports, against LLM stages measured in
    # hours - so the throughput lost is close to nothing.
    with lane("hancom").hold() as waited:
        return _render_once(
            fields, output_path, template_path,
            timeout=timeout, worker_command=worker_command, pid_lister=pid_lister,
            killer=killer, sleep=sleep, harvest_on_success=harvest_on_success,
            lane_wait_s=waited,
        )


def _render_once(
    fields: ReportFields,
    output_path: Path,
    template_path: Path | None,
    *,
    timeout: float,
    worker_command: Callable[[Path, Path], Sequence[str]] | None,
    pid_lister: Callable[[], set[int]],
    killer: Callable[..., None],
    sleep: Callable[[float], None],
    harvest_on_success: bool,
    lane_wait_s: float = 0.0,
) -> RenderOutcome:
    with tempfile.TemporaryDirectory(prefix="kaia-hwp-") as workdir:
        request_path = Path(workdir) / "request.json"
        result_path = Path(workdir) / "result.json"
        request_path.write_text(
            json.dumps(
                {
                    "fields": fields.model_dump(),
                    "output_path": str(output_path.resolve()),
                    "template_path": str(Path(template_path).resolve()) if template_path else None,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # Snapshotted *before* launch. Everything the harvest does depends on
        # this list being the "not ours" set.
        before = pid_lister()
        build = worker_command or _worker_command
        argv = list(build(request_path, result_path))

        # Without this the child writes stderr in the console codepage
        # (cp949 on a Korean Windows) while we decode UTF-8, so the Korean in
        # a COM error or a traceback - the part the operator has to read -
        # arrives as mojibake.
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

        started = time.monotonic()
        killed: list[int] = []
        timed_out = False
        stderr_text = ""
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                env=env,
            )
            stderr_text = completed.stderr or ""
            returncode = completed.returncode
        except subprocess.TimeoutExpired as expired:
            timed_out = True
            returncode = None
            stderr_text = _as_text(expired.stderr)
            # `subprocess.run` has already killed the immediate child by the
            # time it raises, but not the 한글 instance it spawned.
            killed.extend(_harvest(before, pid_lister, killer, sleep))
        except (OSError, subprocess.SubprocessError) as exc:
            return RenderOutcome(
                lane_wait_s=lane_wait_s,
                ok=False,
                error=f"HWP 워커를 실행하지 못했습니다: {type(exc).__name__}: {exc}",
                duration_s=time.monotonic() - started,
            )

        duration = time.monotonic() - started
        tail = "\n".join(stderr_text.strip().splitlines()[-8:])

        if timed_out:
            return RenderOutcome(
                lane_wait_s=lane_wait_s,
                ok=False,
                error=(
                    f"한글이 {timeout:.0f}초 안에 끝나지 않아 강제 종료했습니다. "
                    "재시도는 의미가 없습니다 — 한글은 오류가 아니라 보이지 않는 "
                    "대화상자에서 무한 대기합니다. 이 건은 실패로 기록하고 "
                    "담당자가 직접 확인해야 합니다."
                ),
                timed_out=True,
                duration_s=duration,
                killed_pids=killed,
                stderr_tail=tail,
            )

        result = _read_result(result_path)
        if result is None:
            # The worker neither wrote a result nor timed out: it died. Any
            # 한글 it left behind is still ours to clean up.
            killed.extend(_harvest(before, pid_lister, killer, sleep))
            return RenderOutcome(
                lane_wait_s=lane_wait_s,
                ok=False,
                error=(
                    f"HWP 워커가 결과를 남기지 않고 종료했습니다 (exit={returncode}). "
                    f"{tail or '표준 오류 출력 없음'}"
                ),
                duration_s=duration,
                killed_pids=killed,
                stderr_tail=tail,
            )

        # Even on success: `quit()` returns normally and still leaves the
        # process alive often enough to accumulate for days. The child has
        # exited by now, so anything of ours still running is an orphan.
        if harvest_on_success:
            killed.extend(_harvest(before, pid_lister, killer, sleep))

        if not result.get("ok"):
            return RenderOutcome(
                lane_wait_s=lane_wait_s,
                ok=False,
                error=str(result.get("error") or "알 수 없는 HWP 생성 오류"),
                duration_s=duration,
                killed_pids=killed,
                stderr_tail=tail,
            )
        return RenderOutcome(
            lane_wait_s=lane_wait_s,
            ok=True,
            output_path=Path(result.get("output_path") or output_path),
            duration_s=duration,
            killed_pids=killed,
            stderr_tail=tail,
        )


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _read_result(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _harvest(
    before: set[int],
    pid_lister: Callable[[], set[int]],
    killer: Callable[..., None],
    sleep: Callable[[float], None],
) -> list[int]:
    """Kill the 한글 processes that appeared while our child was running.

    The subtraction is the safety property: a PID present before launch is
    somebody's open document and is never touched, however long it has been
    idle. An unreadable process list yields an empty set and therefore no
    kills, which is the right way to fail here.
    """
    sleep(_REAP_GRACE_S)
    orphans = sorted(pid_lister() - before)
    for pid in orphans:
        killer(pid, tree=True)
    return orphans


def render_hwp(
    fields: ReportFields,
    output_path: Path,
    template_path: Path | None = None,
    **kwargs: object,
) -> Path:
    """The single-report path: same isolation, but failures raise.

    Drop-in for `documents.hwp_generator.generate_hwp` in `pipeline.GENERATORS`
    - one report that cannot produce its HWP has failed, and returning a path
    that is not there would be worse than saying so.
    """
    outcome = render_hwp_isolated(fields, output_path, template_path, **kwargs)  # type: ignore[arg-type]
    if outcome.ok and outcome.output_path is not None:
        return outcome.output_path
    if outcome.timed_out:
        raise HancomTimeout(outcome.error)
    raise HancomRenderError(outcome.error)


__all__ = [
    "HANCOM_IMAGE",
    "HancomRenderError",
    "HancomTimeout",
    "RenderOutcome",
    "kill_pid",
    "list_hancom_pids",
    "render_hwp",
    "render_hwp_isolated",
]
