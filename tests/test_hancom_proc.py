"""The 한글 timeout supervisor.

No test here needs 한글 installed, and none touches the real process table:
the worker command is a substitute script and the process lister/killer are
injected. That is the only way to test the case that matters - a render that
never returns - since the real failure takes 27 minutes and produces no
output at all.
"""
import json
import sys
import textwrap
from pathlib import Path

import pytest

from kaia_report.documents.field_schema import ReportFields
from kaia_report.runtime.hancom_proc import (
    HancomRenderError,
    HancomTimeout,
    list_hancom_pids,
    render_hwp,
    render_hwp_isolated,
)


def _script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake_worker.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _worker(script: Path):
    """A stand-in for the real worker, handed the same (request, result)."""

    def build(request: Path, result: Path) -> list[str]:
        return [sys.executable, str(script), str(request), str(result)]

    return build


@pytest.fixture
def fields():
    return ReportFields.dummy()


# --- the ordinary path ------------------------------------------------------


def test_a_successful_render_returns_the_path(tmp_path, fields):
    """The substitute worker writes the result file the real one writes."""
    out = tmp_path / "report.hwp"
    script = _script(
        tmp_path,
        f"""
        import json, sys
        from pathlib import Path
        Path(sys.argv[2]).write_text(
            json.dumps({{"ok": True, "output_path": {str(out)!r}}}), encoding="utf-8"
        )
        """,
    )
    outcome = render_hwp_isolated(
        fields, out, worker_command=_worker(script), pid_lister=lambda: set()
    )

    assert outcome.ok is True
    assert outcome.timed_out is False
    assert outcome.output_path == out
    assert outcome.killed_pids == []


def test_the_payload_crosses_the_process_boundary_intact(tmp_path, fields):
    """Korean field values have to survive the hand-off, which is why the
    request is a UTF-8 file rather than argv - argv's encoding on Windows
    depends on the console codepage.

    Verified by having the substitute worker echo its own request back.
    """
    echo = tmp_path / "echo.json"
    script = _script(
        tmp_path,
        f"""
        import json, sys
        from pathlib import Path
        request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        Path({str(echo)!r}).write_text(
            json.dumps(request, ensure_ascii=False), encoding="utf-8"
        )
        Path(sys.argv[2]).write_text(json.dumps({{"ok": True}}), encoding="utf-8")
        """,
    )

    outcome = render_hwp_isolated(
        fields,
        tmp_path / "out.hwp",
        tmp_path / "tpl.hwp",
        worker_command=_worker(script),
        pid_lister=lambda: set(),
    )

    assert outcome.ok is True
    sent = json.loads(echo.read_text(encoding="utf-8"))
    assert sent["fields"]["company_name"] == fields.company_name
    assert "테스트" in sent["fields"]["company_name"]  # the Korean really arrived
    assert sent["output_path"].endswith("out.hwp")
    assert sent["template_path"].endswith("tpl.hwp")


def test_the_real_worker_command_targets_the_worker_module(tmp_path):
    """The default command must be a `-m` module launch on this interpreter,
    so the child inherits the venv rather than whatever `python` resolves to."""
    from kaia_report.runtime.hancom_proc import _worker_command

    argv = _worker_command(tmp_path / "req.json", tmp_path / "res.json")

    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "kaia_report.documents.hwp_worker"]
    assert argv[3:] == [str(tmp_path / "req.json"), str(tmp_path / "res.json")]


# --- the failure this module exists for ------------------------------------


def test_a_hanging_render_is_killed_and_reported(tmp_path, fields):
    """The real failure: 한글 blocks forever on an invisible dialog, with no
    exception and no output. A retry would just wait again."""
    script = _script(
        tmp_path,
        """
        import time
        time.sleep(60)
        """,
    )

    outcome = render_hwp_isolated(
        fields,
        tmp_path / "r.hwp",
        worker_command=_worker(script),
        timeout_s=0.5,
        pid_lister=lambda: set(),
        sleep=lambda _s: None,
    )

    assert outcome.ok is False
    assert outcome.timed_out is True
    assert "재시도는 의미가 없습니다" in outcome.error
    assert outcome.duration_s < 30  # killed, not waited out


def test_a_timeout_harvests_only_the_hancom_it_started(tmp_path, fields):
    """The safety property. A `Hwp.exe` that existed before launch is
    somebody's open document; killing it would close their unsaved work.
    Only the PIDs that appeared while our child ran may be touched.
    """
    script = _script(tmp_path, "import time\ntime.sleep(60)")
    killed: list[tuple[int, bool]] = []
    snapshots = iter([{1000, 1001}, {1000, 1001, 5000, 5001}])

    outcome = render_hwp_isolated(
        fields,
        tmp_path / "r.hwp",
        worker_command=_worker(script),
        timeout_s=0.5,
        pid_lister=lambda: next(snapshots),
        killer=lambda pid, tree=False: killed.append((pid, tree)),
        sleep=lambda _s: None,
    )

    assert outcome.timed_out is True
    assert outcome.killed_pids == [5000, 5001]
    assert killed == [(5000, True), (5001, True)]
    # The pre-existing instances are untouched.
    assert 1000 not in [pid for pid, _ in killed]
    assert 1001 not in [pid for pid, _ in killed]


def test_the_kill_is_a_tree_kill(tmp_path, fields):
    """python spawns Hwp.exe as a separate process; killing only the child
    leaves 한글 holding its document lock for the next report to trip over."""
    script = _script(tmp_path, "import time\ntime.sleep(60)")
    killed: list[tuple[int, bool]] = []
    snapshots = iter([set(), {7777}])

    render_hwp_isolated(
        fields,
        tmp_path / "r.hwp",
        worker_command=_worker(script),
        timeout_s=0.5,
        pid_lister=lambda: next(snapshots),
        killer=lambda pid, tree=False: killed.append((pid, tree)),
        sleep=lambda _s: None,
    )

    assert killed == [(7777, True)]


def test_an_unreadable_process_list_kills_nothing(tmp_path, fields):
    """`list_hancom_pids` returns an empty set when it cannot read the table,
    so "we do not know which are ours" must mean nothing is killed rather
    than everything."""
    script = _script(tmp_path, "import time\ntime.sleep(60)")
    killed: list[int] = []

    outcome = render_hwp_isolated(
        fields,
        tmp_path / "r.hwp",
        worker_command=_worker(script),
        timeout_s=0.5,
        pid_lister=lambda: set(),
        killer=lambda pid, tree=False: killed.append(pid),
        sleep=lambda _s: None,
    )

    assert outcome.timed_out is True
    assert killed == []


# --- failures that are not timeouts ----------------------------------------


def test_a_reported_render_error_keeps_its_reason(tmp_path, fields):
    """A real error must not be dressed up as a timeout: one is worth
    retrying by hand, the other never is."""
    script = _script(
        tmp_path,
        """
        import json, sys
        from pathlib import Path
        Path(sys.argv[2]).write_text(
            json.dumps({"ok": False, "error": "HWP open failed for template"}),
            encoding="utf-8",
        )
        sys.exit(1)
        """,
    )

    outcome = render_hwp_isolated(
        fields,
        tmp_path / "r.hwp",
        worker_command=_worker(script),
        pid_lister=lambda: set(),
    )

    assert outcome.ok is False
    assert outcome.timed_out is False
    assert "HWP open failed" in outcome.error


def test_a_worker_that_dies_without_a_result_is_named_and_cleaned_up(tmp_path, fields):
    """A crashed worker leaves no result file - the same on-disk state as a
    hang - so it is distinguished by the process having exited, and any 한글
    it left behind is still harvested."""
    script = _script(
        tmp_path,
        """
        import sys
        print("무언가 잘못되었습니다", file=sys.stderr)
        sys.exit(3)
        """,
    )
    killed: list[int] = []
    snapshots = iter([set(), {4242}])

    outcome = render_hwp_isolated(
        fields,
        tmp_path / "r.hwp",
        worker_command=_worker(script),
        pid_lister=lambda: next(snapshots),
        killer=lambda pid, tree=False: killed.append(pid),
        sleep=lambda _s: None,
    )

    assert outcome.ok is False
    assert outcome.timed_out is False
    assert "exit=3" in outcome.error
    assert "무언가 잘못되었습니다" in outcome.stderr_tail
    assert killed == [4242]


def test_a_missing_worker_executable_is_reported_not_raised(tmp_path, fields):
    outcome = render_hwp_isolated(
        fields,
        tmp_path / "r.hwp",
        worker_command=lambda _req, _res: [str(tmp_path / "does-not-exist.exe")],
        pid_lister=lambda: set(),
    )

    assert outcome.ok is False
    assert "실행하지 못했습니다" in outcome.error


# --- the raising wrapper the single-report path uses ------------------------


def test_the_single_report_wrapper_raises_a_timeout(tmp_path, fields):
    script = _script(tmp_path, "import time\ntime.sleep(60)")

    with pytest.raises(HancomTimeout):
        render_hwp(
            fields,
            tmp_path / "r.hwp",
            worker_command=_worker(script),
            timeout_s=0.5,
            pid_lister=lambda: set(),
            sleep=lambda _s: None,
        )


def test_the_single_report_wrapper_raises_render_errors_separately(tmp_path, fields):
    script = _script(
        tmp_path,
        """
        import json, sys
        from pathlib import Path
        Path(sys.argv[2]).write_text(json.dumps({"ok": False, "error": "템플릿 없음"}),
                                     encoding="utf-8")
        """,
    )

    with pytest.raises(HancomRenderError, match="템플릿 없음"):
        render_hwp(
            fields,
            tmp_path / "r.hwp",
            worker_command=_worker(script),
            pid_lister=lambda: set(),
        )


# --- the real process lister, on its own -----------------------------------


def test_the_process_lister_does_not_raise_on_this_machine():
    """It must be safe to call whether or not 한글 is installed or running."""
    pids = list_hancom_pids()

    assert isinstance(pids, set)
    assert all(isinstance(p, int) for p in pids)


def test_the_process_lister_is_empty_when_the_query_fails(monkeypatch):
    import kaia_report.runtime.hancom_proc as proc

    def boom(*_a, **_k):
        raise OSError("tasklist unavailable")

    monkeypatch.setattr(proc.subprocess, "run", boom)
    monkeypatch.setattr(proc.sys, "platform", "win32")

    assert proc.list_hancom_pids() == set()


def test_a_successful_render_still_harvests_leaked_hancom(tmp_path, fields):
    """`quit()` returns normally and leaks anyway - measured at four orphans
    on the dev machine, two of them over ninety hours old. Harvesting only on
    failure would let a monthly batch accumulate gigabytes.
    """
    out = tmp_path / "report.hwp"
    script = _script(
        tmp_path,
        f"""
        import json, sys
        from pathlib import Path
        Path(sys.argv[2]).write_text(
            json.dumps({{"ok": True, "output_path": {str(out)!r}}}), encoding="utf-8"
        )
        """,
    )
    killed: list[int] = []
    snapshots = iter([{111}, {111, 222}])

    outcome = render_hwp_isolated(
        fields,
        out,
        worker_command=_worker(script),
        pid_lister=lambda: next(snapshots),
        killer=lambda pid, tree=False: killed.append(pid),
        sleep=lambda _s: None,
    )

    assert outcome.ok is True
    assert outcome.killed_pids == [222]
    assert killed == [222]  # and never the pre-existing 111


def test_the_success_harvest_can_be_switched_off(tmp_path, fields):
    """For a machine where somebody is using 한글 by hand at the same time."""
    out = tmp_path / "report.hwp"
    script = _script(
        tmp_path,
        f"""
        import json, sys
        from pathlib import Path
        Path(sys.argv[2]).write_text(
            json.dumps({{"ok": True, "output_path": {str(out)!r}}}), encoding="utf-8"
        )
        """,
    )
    killed: list[int] = []

    outcome = render_hwp_isolated(
        fields,
        out,
        worker_command=_worker(script),
        pid_lister=lambda: {111, 222},
        killer=lambda pid, tree=False: killed.append(pid),
        sleep=lambda _s: None,
        harvest_on_success=False,
    )

    assert outcome.ok is True
    assert killed == []
