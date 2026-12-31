"""The reflection retries a day until its review is written, then leaves it alone.

Nothing here calls Claude, shows a notification or touches real notes or state.

Run:
    python tests/test_reflect_retry.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / ".claude" / "scripts"))

import memory_reflect as mr  # noqa: E402

TODAY = datetime.now().date()


def ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


def main() -> int:
    failures = 0

    def check(label: str, ok: bool) -> None:
        nonlocal failures
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}")

    with tempfile.TemporaryDirectory() as tmp:
        mr.VAULT_ROOT = mr.DAILY_DIR = Path(tmp)
        mr.LOG_FILE = Path(tmp) / "state" / "reflect.log"
        mr.STATE_FILE = Path(tmp) / "state" / "reflect-state.json"
        mr.CLAUDE_TIMEOUT_SECONDS = 0.2
        toasts: list[str] = []
        sys.modules["notifier"] = types.SimpleNamespace(notify=lambda title, body="": toasts.append(body))
        calls: list[str] = []

        async def works(day: str, *_: str) -> str:
            calls.append(day)
            mr.write_review(day, "<review>- done</review>")
            return "REFLECT_OK: files_edited=1"

        async def sleeps(day: str, *_: str) -> str:
            calls.append(day)
            await asyncio.sleep(5)
            return ""

        async def claims(day: str, *_: str) -> str:
            calls.append(day)
            return "REFLECT_OK: files_edited=1"

        def run(fake, *args: str) -> tuple[int, list[str]]:
            calls.clear()
            mr.invoke_reflect = fake
            argv, stdout, stderr = sys.argv, sys.stdout, sys.stderr
            sys.argv = ["memory_reflect.py", *args]
            sys.stdout = sys.stderr = None  # as under pythonw.exe
            try:
                code = mr.main()
            finally:
                sys.argv, sys.stdout, sys.stderr = argv, stdout, stderr
            return code, list(calls)

        def reset(state: dict | None = None) -> None:
            for old in Path(tmp).glob("*.md"):
                old.unlink()
            for n in range(1, 6):
                (Path(tmp) / f"{ago(n)}.md").write_text("log", encoding="utf-8")
            mr.STATE_FILE.unlink(missing_ok=True)
            if state is not None:
                mr._save_state(state)

        # The review itself.
        reset()
        path = Path(tmp) / f"{ago(1)}.md"
        quoted = "same line\nsame line\n## Yesterday in review\nsame line"  # a saved conversation
        path.write_bytes(quoted.encode())
        check("a quoted heading isn't a review", not mr.has_review(ago(1)))
        added = mr.write_review(ago(1), "Hi\n<review>\n## Yesterday in review\n### Decisions\n- one\n</review>\nBye")
        text = path.read_bytes().decode()
        check("the review goes at the end, and the log is kept", added and mr.has_review(ago(1)) and text ==
              f"{quoted}\n\n<!-- daily-reflection {ago(1)} -->\n## Yesterday in review\n\n### Decisions\n- one\n")
        check("it is written once", not mr.write_review(ago(1), "<review>- two</review>")
              and path.read_bytes().decode() == text)
        check("half a review isn't written", not mr.write_review(ago(2), "<review>\n- one")
              and not mr.write_review(ago(2), "<review> </review>") and not mr.has_review(ago(2)))
        path.write_bytes(b"a\r\n")
        mr.write_review(ago(1), "<review>- one\n- two</review>")
        check("Windows line endings are kept", path.read_bytes().count(b"\n") == path.read_bytes().count(b"\r\n") == 7)

        reset()
        check("first ever run: only yesterday", run(sleeps) == (1, [ago(1)]))
        check("a failed day is tried again", run(works) == (0, [ago(1)]))
        check("a finished day isn't repeated", run(works) == (0, []))
        size = mr.LOG_FILE.stat().st_size
        run(works)
        check("an idle run logs nothing", mr.LOG_FILE.stat().st_size == size)
        check("--date repeats a finished day", run(works, "--date", ago(1)) == (0, [ago(1)]))

        reset({"since": ago(2), "done": [], "attempts": {}})
        check("the oldest unfinished day comes first", run(works)[1] == [ago(2)] and run(works)[1] == [ago(1)])
        check("days before tracking began are left alone", run(works)[1] == [])
        reset({"since": ago(5), "done": [ago(2)], "attempts": {}})
        check("it goes back three days at most",
              run(works)[1] == [ago(3)] and run(works)[1] == [ago(1)] and run(works)[1] == [])

        reset({"since": ago(1), "done": [], "attempts": {}})
        check("a claimed success without a review isn't finished", run(claims) == (1, [ago(1)]))
        for _ in range(mr.MAX_ATTEMPTS - 1):
            run(claims)
        check("it gives up after the last attempt, with one warning", run(claims) == (0, []) and len(toasts) == 1)

        reset({"since": ago(1), "done": [], "attempts": {}})
        (Path(tmp) / f"{ago(1)}.md").unlink()
        check("no daily log: finished without Claude",
              run(works) == (0, []) and ago(1) in json.loads(mr.STATE_FILE.read_text(encoding="utf-8"))["done"])

        reset({"since": ago(1), "done": [], "attempts": {}})
        run(works, "--dry-run")
        check("a dry run records nothing", mr._load_state()["attempts"] == {})
        mr.STATE_FILE.write_text("{broken", encoding="utf-8")
        check("a damaged state file restarts at yesterday", run(works) == (0, [ago(1)]))
        reset()
        mr.STATE_FILE = Path(tmp)  # a folder, so saving fails
        check("if attempts can't be recorded, Claude isn't called", run(works) == (1, []))

    print("\nall green" if not failures else f"\n{failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
