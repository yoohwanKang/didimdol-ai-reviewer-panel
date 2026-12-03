"""Lanes and the batch scheduler.

The batch's job is survivability, not throughput: an overnight run of fifty
reports has fifty chances to hit one bad Excel or one hung 한글, and what is
tested here is that any one of those costs exactly one report.
"""
import json
import threading
import time
from pathlib import Path

import pytest

from kaia_report.models import ReportRequest, ReportResult
from kaia_report.runtime.batch import (
    BatchItem,
    discover_batch,
    run_batch,
    write_batch_summary,
)
from kaia_report.runtime.lanes import HANCOM_LANE_LIMIT, lane, lane_stats, reset_lanes
from kaia_report.runtime.runner import StaleRunError


@pytest.fixture(autouse=True)
def clean_lanes():
    reset_lanes()
    yield
    reset_lanes()


def _result(name="테스트스타트업", **overrides) -> ReportResult:
    base = dict(
        company_name=name,
        output_files={"docx": Path(f"outputs/{name}/report.docx")},
        open_items=[],
        run_id="run-1",
        reused_stages=[],
    )
    base.update(overrides)
    return ReportResult(**base)


def _item(label: str, excel: Path | None = None) -> BatchItem:
    return BatchItem(
        label=label,
        request=ReportRequest(excel_path=excel or Path(f"{label}.xlsx"), formats=["docx"]),
    )


# --- lanes ------------------------------------------------------------------


def test_the_hancom_lane_admits_exactly_one():
    """한글 is COM automation against a desktop app: two at once contend for
    the same document lock and the loser hangs rather than erroring. This is
    the constraint the whole lane model exists for."""
    assert HANCOM_LANE_LIMIT == 1

    concurrent = []
    peak = {"n": 0}
    guard = threading.Lock()

    def work():
        with lane("hancom").hold():
            with guard:
                concurrent.append(1)
                peak["n"] = max(peak["n"], len(concurrent))
            time.sleep(0.02)
            with guard:
                concurrent.pop()

    threads = [threading.Thread(target=work) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert peak["n"] == 1, f"한글 레인에 동시 {peak['n']}개가 들어갔습니다"


def test_a_wider_lane_lets_work_overlap():
    """The ceiling is per lane, not global - otherwise the 한글 limit of one
    would serialise the LLM work too, and the batch would take days."""
    concurrent = []
    peak = {"n": 0}
    guard = threading.Lock()

    def work():
        with lane("cpu").hold():
            with guard:
                concurrent.append(1)
                peak["n"] = max(peak["n"], len(concurrent))
            time.sleep(0.03)
            with guard:
                concurrent.pop()

    threads = [threading.Thread(target=work) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert peak["n"] > 1


def test_a_lane_is_released_even_when_the_work_raises():
    """Otherwise one exception would take the 한글 slot out of the batch for
    good, and every later report would block forever."""
    with pytest.raises(RuntimeError):
        with lane("hancom").hold():
            raise RuntimeError("boom")

    # The slot is free: this would hang if it were not.
    with lane("hancom").hold():
        pass


def test_the_same_lane_name_is_one_ceiling():
    """Process-wide, not per batch: the ceiling belongs to the machine."""
    assert lane("hancom") is lane("hancom")


def test_lane_stats_record_waiting():
    def work():
        with lane("hancom").hold():
            time.sleep(0.02)

    threads = [threading.Thread(target=work) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    stats = {s.name: s for s in lane_stats()}["hancom"]
    assert stats.entered == 3
    assert stats.waited_s > 0  # somebody queued
    assert stats.peak_waiting >= 1


# --- discovery --------------------------------------------------------------


def test_a_folder_per_company_becomes_one_item_with_its_attachments(tmp_path):
    folder = tmp_path / "가나다랩"
    folder.mkdir()
    (folder / "진단신청서.xlsx").write_bytes(b"x")
    (folder / "IR.pdf").write_bytes(b"x")
    (folder / "사업계획서.hwp").write_bytes(b"x")

    items, problems = discover_batch(tmp_path)

    assert problems == []
    assert len(items) == 1
    assert items[0].label == "가나다랩"
    assert items[0].excel.name == "진단신청서.xlsx"
    assert {p.name for p in items[0].documents} == {"IR.pdf", "사업계획서.hwp"}
    assert len(items[0].request.document_paths) == 2


def test_two_spreadsheets_in_one_folder_is_refused_not_guessed(tmp_path):
    """Picking one would silently diagnose the company from the wrong form."""
    folder = tmp_path / "라마바테크"
    folder.mkdir()
    (folder / "신청서_v1.xlsx").write_bytes(b"x")
    (folder / "신청서_v2.xlsx").write_bytes(b"x")

    items, problems = discover_batch(tmp_path)

    assert items == []
    assert any("Excel이 2개" in p for p in problems)


def test_every_bad_folder_is_reported_at_once(tmp_path):
    """An operator pointing at fifty folders needs to see all the problems in
    one run, not discover them one failed run at a time."""
    (tmp_path / "좋은회사").mkdir()
    (tmp_path / "좋은회사" / "a.xlsx").write_bytes(b"x")
    (tmp_path / "엑셀없음").mkdir()
    (tmp_path / "엑셀없음" / "IR.pdf").write_bytes(b"x")
    (tmp_path / "중복").mkdir()
    (tmp_path / "중복" / "a.xlsx").write_bytes(b"x")
    (tmp_path / "중복" / "b.xlsx").write_bytes(b"x")

    items, problems = discover_batch(tmp_path)

    assert [i.label for i in items] == ["좋은회사"]
    assert len(problems) == 2


def test_a_flat_folder_of_spreadsheets_works_and_says_so(tmp_path):
    """A folder-per-company layout misread as flat would produce reports with
    no attachments and no error, and they would look fine - so the fallback
    announces itself."""
    (tmp_path / "가나다랩.xlsx").write_bytes(b"x")
    (tmp_path / "라마바테크.xlsx").write_bytes(b"x")

    items, problems = discover_batch(tmp_path)

    assert sorted(i.label for i in items) == ["가나다랩", "라마바테크"]
    assert all(not i.documents for i in items)
    assert any("첨부 문서 없이" in p for p in problems)


def test_excel_lock_files_are_ignored(tmp_path):
    """Excel leaves `~$name.xlsx` next to an open workbook; treating it as an
    application would add a phantom report to every batch."""
    folder = tmp_path / "가나다랩"
    folder.mkdir()
    (folder / "신청서.xlsx").write_bytes(b"x")
    (folder / "~$신청서.xlsx").write_bytes(b"x")

    items, problems = discover_batch(tmp_path)

    assert problems == []
    assert len(items) == 1


def test_a_missing_input_directory_is_reported_not_raised(tmp_path):
    items, problems = discover_batch(tmp_path / "없는폴더")

    assert items == []
    assert any("입력 폴더가 없습니다" in p for p in problems)


def test_discovery_passes_the_options_through(tmp_path):
    (tmp_path / "a.xlsx").write_bytes(b"x")

    items, _ = discover_batch(
        tmp_path, formats=["docx"], use_web_research=False, resume=False,
        output_dir=tmp_path / "out",
    )

    request = items[0].request
    assert request.formats == ["docx"]
    assert request.use_web_research is False
    assert request.resume is False
    assert request.output_dir == tmp_path / "out"


# --- isolation: the whole point ---------------------------------------------


def test_one_failure_does_not_end_the_batch():
    items = [_item(name) for name in ("a", "b", "c", "d")]

    def generate(request):
        if request.excel_path.stem == "b":
            raise RuntimeError("이 Excel은 읽을 수 없습니다")
        return _result(request.excel_path.stem)

    outcome = run_batch(items, generate=generate, max_concurrent=2)

    assert len(outcome.completed) == 3
    assert len(outcome.failed) == 1
    assert outcome.failed[0].label == "b"
    assert "읽을 수 없습니다" in outcome.failed[0].error


def test_a_failure_keeps_its_type_and_message():
    """"3건 실패" on its own tells an operator nothing they can act on."""
    outcome = run_batch(
        [_item("a")],
        generate=lambda r: (_ for _ in ()).throw(ValueError("컬럼 '매출액'을 찾지 못했습니다")),
    )

    assert outcome.failed[0].error == "ValueError: 컬럼 '매출액'을 찾지 못했습니다"


def test_a_stale_run_is_its_own_status_with_the_fix_named():
    """Not a failure of this report - a refusal to date week-old evidence as
    today's. The fix is a flag, not a bug hunt, so it is called out apart."""
    outcome = run_batch(
        [_item("a")],
        generate=lambda r: (_ for _ in ()).throw(StaleRunError("30일 전에 시작됐습니다")),
    )

    assert outcome.outcomes[0].status == "stale"
    assert "--fresh" in outcome.outcomes[0].error
    assert outcome.completed == []


def test_a_keyboard_interrupt_is_not_swallowed():
    """Ctrl+C must stop the batch, not be recorded as one item failing.

    `except Exception` is what makes this true - `KeyboardInterrupt` derives
    from `BaseException`, so it passes straight through.
    """
    with pytest.raises(KeyboardInterrupt):
        run_batch(
            [_item("a")],
            generate=lambda r: (_ for _ in ()).throw(KeyboardInterrupt()),
        )


def test_the_order_of_the_summary_follows_the_input():
    """An operator scans the summary against their own list, not against
    whatever finished first."""
    labels = [f"회사{i}" for i in range(6)]

    def generate(request):
        # Reverse the completion order on purpose.
        time.sleep(0.02 if request.excel_path.stem == "회사0" else 0.0)
        return _result(request.excel_path.stem)

    outcome = run_batch([_item(x) for x in labels], generate=generate, max_concurrent=3)

    assert [o.label for o in outcome.outcomes] == labels


def test_reports_actually_run_concurrently():
    peak = {"n": 0}
    running = []
    guard = threading.Lock()

    def generate(request):
        with guard:
            running.append(1)
            peak["n"] = max(peak["n"], len(running))
        time.sleep(0.05)
        with guard:
            running.pop()
        return _result(request.excel_path.stem)

    run_batch([_item(f"c{i}") for i in range(6)], generate=generate, max_concurrent=3)

    assert 1 < peak["n"] <= 3


def test_the_concurrency_cap_is_respected():
    peak = {"n": 0}
    running = []
    guard = threading.Lock()

    def generate(request):
        with guard:
            running.append(1)
            peak["n"] = max(peak["n"], len(running))
        time.sleep(0.03)
        with guard:
            running.pop()
        return _result(request.excel_path.stem)

    run_batch([_item(f"c{i}") for i in range(8)], generate=generate, max_concurrent=2)

    assert peak["n"] <= 2


def test_an_empty_batch_is_not_an_error():
    outcome = run_batch([], generate=lambda r: _result())

    assert outcome.outcomes == []
    assert outcome.completed == []


# --- accounting -------------------------------------------------------------


def test_open_items_are_totalled_across_the_batch():
    def generate(request):
        return _result(request.excel_path.stem, open_items=["확인1", "확인2"])

    outcome = run_batch([_item("a"), _item("b")], generate=generate)

    assert outcome.total_open_items == 4


def test_reused_stages_are_reported():
    """A resumed batch is a legitimate batch, and how much was reused is what
    tells an operator the re-run was cheap."""
    def generate(request):
        return _result(request.excel_path.stem, reused_stages=["panel", "sections"])

    outcome = run_batch([_item("a")], generate=generate)

    assert outcome.reused_any is True
    assert any("재사용된 스테이지 2개" in line for line in outcome.summary_lines())


def test_the_summary_names_every_unfinished_item():
    def generate(request):
        if request.excel_path.stem in {"b", "d"}:
            raise RuntimeError("실패 사유")
        return _result(request.excel_path.stem)

    outcome = run_batch([_item(x) for x in "abcd"], generate=generate)
    text = "\n".join(outcome.summary_lines())

    assert "2/4건 완료" in text
    assert "- b [failed] RuntimeError: 실패 사유" in text
    assert "- d [failed]" in text


def test_progress_events_fire_for_every_item():
    events = []
    run_batch(
        [_item("a"), _item("b")],
        generate=lambda r: _result(r.excel_path.stem),
        on_event=lambda kind, payload: events.append((kind, payload.label)),
        max_concurrent=1,
    )

    assert events == [("start", "a"), ("finish", "a"), ("start", "b"), ("finish", "b")]


def test_progress_events_fire_for_a_failure_too():
    events = []
    run_batch(
        [_item("a")],
        generate=lambda r: (_ for _ in ()).throw(RuntimeError("x")),
        on_event=lambda kind, payload: events.append(kind),
    )

    assert events == ["start", "finish"]


def test_the_summary_file_records_what_needs_attention(tmp_path):
    """For the overnight case: nobody is watching the console, and the next
    morning the question is which items need a person."""
    def generate(request):
        stem = request.excel_path.stem
        if stem == "b":
            raise RuntimeError("한글이 응답하지 않았습니다")
        return _result(stem, open_items=[f"{stem} 매출 확인"], reused_stages=["panel"])

    outcome = run_batch([_item("a"), _item("b")], generate=generate)
    path = write_batch_summary(outcome, tmp_path)

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["completed"] == 1
    assert payload["total"] == 2
    by_label = {i["label"]: i for i in payload["items"]}
    assert by_label["a"]["open_items"] == ["a 매출 확인"]
    assert by_label["a"]["reused_stages"] == ["panel"]
    assert by_label["b"]["status"] == "failed"
    assert "한글이 응답하지 않았습니다" in by_label["b"]["error"]
    assert "lanes" in payload
