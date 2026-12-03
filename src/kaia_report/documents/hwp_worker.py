"""The 한글 render, run as its own short-lived process.

Entry point for `runtime/hancom_proc.py`. Nothing here knows about timeouts:
it renders one report and exits, and the supervisor is what decides how long
that may take. Keeping the two apart is the point - a timeout cannot be
enforced from inside a process that is blocked on a COM call.

The result is written to a **file**, not to stdout. `pyhwpx` and the COM layer
underneath it are free to print whatever they like, and a supervisor that
parsed stdout would eventually read a warning as a corrupt result. stdout and
stderr are captured purely as diagnostics for the error message.
"""
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        print("usage: python -m kaia_report.documents.hwp_worker <request.json> <result.json>",
              file=sys.stderr)
        return 2

    request_path, result_path = Path(argv[0]), Path(argv[1])
    result: dict = {"ok": False, "error": "worker did not run"}
    try:
        payload = json.loads(request_path.read_text(encoding="utf-8"))
        from kaia_report.documents.field_schema import ReportFields
        from kaia_report.documents.hwp_generator import generate_hwp

        fields = ReportFields.model_validate(payload["fields"])
        template = payload.get("template_path")
        written = generate_hwp(
            fields,
            Path(payload["output_path"]),
            Path(template) if template else None,
        )
        result = {"ok": True, "output_path": str(written)}
    except BaseException as exc:  # noqa: BLE001 - the process boundary is the handler
        # Deliberately BaseException: a COM failure can surface as almost
        # anything, and an unwritten result file is indistinguishable from a
        # hang. Naming the error is worth more than a clean traceback nobody
        # will see, and the traceback still reaches stderr below.
        import traceback

        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        traceback.print_exc(file=sys.stderr)
    finally:
        try:
            result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:  # pragma: no cover - the temp dir vanished
            print(f"result 파일을 쓰지 못했습니다: {exc}", file=sys.stderr)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
