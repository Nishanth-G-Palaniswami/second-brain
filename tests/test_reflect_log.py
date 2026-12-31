"""The daily reflection records why it failed, without recording note text.

Run:
    python tests/test_reflect_log.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / ".claude" / "scripts"))

import memory_reflect as mr  # noqa: E402

SECRET = "private note text"


async def _slow(*_: str) -> str:
    mr._progress.update(messages=2, tools=["Read"])
    await asyncio.sleep(5)
    return ""


async def _broken(*_: str) -> str:
    exc = ValueError(SECRET)
    exc.exit_code = 1
    raise exc


async def _fine(day: str, *_: str) -> str:
    mr.write_review(day, "<review>\n- done\n</review>")
    return f"{SECRET}\nREFLECT_OK: files_edited=2"


async def _unconfirmed(*_: str) -> str:
    return "I ran out of turns"


def main() -> int:
    failures = 0

    def check(label: str, ok: bool) -> None:
        nonlocal failures
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}")

    with tempfile.TemporaryDirectory() as tmp:
        mr.LOG_FILE = Path(tmp) / "state" / "reflect.log"
        mr.STATE_FILE = Path(tmp) / "state" / "reflect-state.json"
        mr.DAILY_DIR = Path(tmp)
        mr.VAULT_ROOT = Path(tmp)  # main() rolls HABITS.md over, so never point this at real notes
        (Path(tmp) / "2026-01-01.md").write_text(SECRET, encoding="utf-8")
        mr.CLAUDE_TIMEOUT_SECONDS = 0.2
        argv, stdout, stderr = sys.argv, sys.stdout, sys.stderr

        def run(fake) -> tuple[int, dict]:
            mr.invoke_reflect = fake
            sys.argv = ["memory_reflect.py", "--date", "2026-01-01"]
            sys.stdout = sys.stderr = None  # as under pythonw.exe
            try:
                code = mr.main()
            finally:
                sys.argv, sys.stdout, sys.stderr = argv, stdout, stderr
            return code, json.loads(mr.LOG_FILE.read_text(encoding="utf-8").splitlines()[-1])

        code, last = run(_slow)
        check("timeout is logged with progress",
              code == 1 and last["event"] == "timeout" and last["tools"] == ["Read"])
        code, last = run(_broken)
        check("failure is logged with type and exit code",
              code == 1 and last["event"] == "failed" and last["error"] == "ValueError" and last["exit_code"] == 1)
        check("the cause is a fixed word", last["kind"] == "other"
              and mr._error_fields(Exception("Command failed with exit code 1"))["kind"] == "claude exited"
              and mr._error_fields(Exception("You've hit your limit"))["kind"] == "usage limit")
        check("progress from an earlier run is not repeated", "tools" not in last)
        code, last = run(_fine)
        check("success is logged", code == 0 and last["event"] == "finished" and last["confirmed"] is True)
        code, last = run(_unconfirmed)
        check("an unconfirmed run counts as failed", code == 1 and last["confirmed"] is False)
        check("note text is never logged", SECRET not in mr.LOG_FILE.read_text(encoding="utf-8"))

        mr.LOG_MAX_BYTES = 10
        run(_fine)
        check("a large log is rotated", mr.LOG_FILE.with_suffix(".log.1").is_file())
        mr.LOG_FILE = Path(tmp)  # a folder, so writing fails
        mr.invoke_reflect = _fine
        sys.argv = ["memory_reflect.py", "--date", "2026-01-01"]
        try:
            code = mr.main()
        finally:
            sys.argv = argv
        check("a failed log write doesn't break the run", code == 0)

    print("\nall green" if not failures else f"\n{failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
