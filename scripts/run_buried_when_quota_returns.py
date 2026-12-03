"""Runs the buried-evidence measurement as soon as the subscription quota is back.

Started detached, so it outlives the Claude Code session that launched it.

**Why per case, not one run of six.** A usage limit that lands mid-run would
otherwise record five reviewers' worth of failures as if they were a result -
a damaged row in data/eval_runs/r1.jsonl looks exactly like a real one later.
So the quota is probed before each case and the set advances one case at a
time: a limit hit costs the current case at worst, and the remaining cases
simply wait.

**The probe is a real call**, the cheapest one that still exercises auth: the
CLI's own `-p` path with a one-word prompt. `--version` would pass while the
account is limited, which is precisely the state being waited out.

Reset time comes from the CLI's own message when it is there (it reports a
unix timestamp), and falls back to a fixed wait when it is not - the message
format is not a contract.

Run:  pythonw scripts\\run_buried_when_quota_returns.py        (detached)
Log:  %TEMP%\\kaia_eval\\buried_<date>\\waiter.log
Stop: taskkill /f /im python.exe  (or close the process in Task Manager)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

CASES = [
    "hard_in_metric_confusion",
    "hard_in_contract_vs_revenue",
    "hard_in_intent_vs_payment",
    "hard_out_key_person",
    "hard_out_project_as_recurring",
    "hard_control_clean",
]
NOTE = "결함 매장 조건: 근거가 88쪽 첨부 50% 지점에 있음 (짧은 조건 대비)"
OUT_ROOT = Path(os.environ.get("TEMP", ".")) / "kaia_eval" / f"buried_{datetime.now():%Y%m%d}"
LOG = OUT_ROOT / "waiter.log"

RETRY_WAIT_S = 15 * 60
GIVE_UP_AFTER_H = 24
LEDGER = ROOT / "data" / "eval_runs" / "r1.jsonl"

# Measured 2026-10-14: starting five CLI sessions at once immediately after a
# usage limit reset left three of them unable to open a session at all (no
# turns, no cost). Both knobs below exist because of that run - neither is a
# guess about the cause, and neither is free to raise without re-measuring.
CONCURRENCY = 2
COOLDOWN_AFTER_PROBE_S = 120
RETRIES_PER_CASE = 2


def log(message: str) -> None:
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {message}"
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    print(line, flush=True)


def quota_wait_seconds() -> float:
    """0 when a call goes through, else how long to wait before trying again."""
    executable = shutil.which("claude")
    if not executable:
        log("claude 실행 파일을 찾지 못했습니다 - PATH 확인 필요.")
        return RETRY_WAIT_S
    try:
        probe = subprocess.run(
            [executable, "-p", "--output-format", "json", "--disallowed-tools", "WebSearch"],
            input="ok",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            cwd=str(ROOT),
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        log(f"probe 실패({type(exc).__name__}) - {RETRY_WAIT_S // 60}분 후 재시도")
        return RETRY_WAIT_S

    blob = (probe.stdout or "") + (probe.stderr or "")
    if probe.returncode == 0 and '"is_error":true' not in blob.replace(" ", ""):
        return 0.0

    # "Claude AI usage limit reached|1760432400" - the epoch is the useful part.
    match = re.search(r"limit reached\D*(\d{10})", blob)
    if match:
        seconds = max(float(match.group(1)) - time.time() + 60, 60.0)
        log(f"사용 한도 - {datetime.fromtimestamp(float(match.group(1))):%m-%d %H:%M} 복구 예정, 대기")
        return seconds
    log(f"probe 비정상(code={probe.returncode}) - {RETRY_WAIT_S // 60}분 후 재시도: {blob.strip()[:160]}")
    return RETRY_WAIT_S


def wait_for_quota(deadline: datetime) -> bool:
    while datetime.now() < deadline:
        wait = quota_wait_seconds()
        if wait == 0:
            return True
        time.sleep(min(wait, (deadline - datetime.now()).total_seconds(), 3600))
    return False


def run_case(case_id: str) -> int:
    command = [
        sys.executable,
        str(ROOT / "scripts" / "run_r1_ab.py"),
        "--arm", "buried",
        "--root", str(ROOT / "data" / "golden_set_hard_buried"),
        "--out", str(OUT_ROOT),
        "--only", case_id,
        "--note", NOTE,
        "--concurrency", str(CONCURRENCY),
    ]
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(command, cwd=str(ROOT), env=environment,
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    for line in (result.stdout or "").splitlines():
        if line.strip():
            log(f"  {line.rstrip()}")
    if result.returncode != 0:
        log(f"  (종료 코드 {result.returncode}) {(result.stderr or '').strip()[:300]}")
    return result.returncode


def ledger_rows() -> int:
    return sum(1 for _ in LEDGER.open(encoding="utf-8")) if LEDGER.is_file() else 0


def already_recorded() -> set:
    """Cases this set has a comparable row for. Makes a restart resume rather
    than re-run: the 2026-10-15 stop left three cases done and three not, and
    starting over would have paid for the three again."""
    if not LEDGER.is_file():
        return set()
    done = set()
    for line in LEDGER.open(encoding="utf-8"):
        row = json.loads(line)
        if row.get("arm") == "buried":
            done.add(row["case"])
    return done


def main() -> int:
    deadline = datetime.now() + timedelta(hours=GIVE_UP_AFTER_H)
    skip = already_recorded()
    pending = [c for c in CASES if c not in skip]
    if skip:
        log(f"이미 기록된 케이스 건너뜀: {', '.join(sorted(skip))}")
    log(f"대기 시작 · 남은 케이스 {len(pending)}건 · 동시 세션 {CONCURRENCY} · 결과 {OUT_ROOT}")
    done = 0
    for case_id in pending:
        # A run that loses too many reviewers is not written to the ledger
        # (run_r1_ab.MIN_REVIEWERS_FOR_LEDGER), so "did the ledger grow" is the
        # honest success test - not the subprocess exit code, which is 0 either way.
        for attempt in range(1, RETRIES_PER_CASE + 2):
            if not wait_for_quota(deadline):
                log(f"{GIVE_UP_AFTER_H}시간 안에 한도가 복구되지 않아 중단 (남은 {len(pending) - done}건)")
                return 1
            if attempt == 1:
                log(f"한도 확인 후 {COOLDOWN_AFTER_PROBE_S}초 대기")
                time.sleep(COOLDOWN_AFTER_PROBE_S)
            before = ledger_rows()
            log(f"{case_id} 시작 (시도 {attempt})")
            run_case(case_id)
            if ledger_rows() > before:
                done += 1
                break
            if attempt <= RETRIES_PER_CASE:
                log(f"  기록되지 않음 - {COOLDOWN_AFTER_PROBE_S}초 후 재시도")
                time.sleep(COOLDOWN_AFTER_PROBE_S)
        else:
            log(f"  {case_id}: {RETRIES_PER_CASE + 1}회 모두 기록 실패 - 건너뜀")
    ledger = ROOT / "data" / "eval_runs" / "r1.jsonl"
    rows = sum(1 for _ in ledger.open(encoding="utf-8")) if ledger.is_file() else 0
    log(f"완료 · {done}건 실행 · 기록 누적 {rows}줄 ({ledger.relative_to(ROOT)})")
    log("다음: r1.jsonl에서 arm=buried 행을 짧은 조건 행과 비교")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
