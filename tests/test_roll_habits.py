"""The daily habits rollover: nothing is lost, and running it twice changes nothing.

Run:
    python tests/test_roll_habits.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / ".claude" / "scripts"))

import memory_reflect as mr  # noqa: E402

HEAD = "---\ntype: habits\n---\n\n# Habits\n\n## Pillars\n\n### 1. main-project\nText\n\n"
TODAY = "## Today \u2014 2026-01-05\n\n- [x] main-project\n- [ ] learning\n- [ ] inbox-size\n\n"
NOTES = "**Notes:**\n_A real note._\n\n---\n\n"
OLD = "### 2026-01-04\n\n- [ ] main-project\n\n_Older note._\n\n<!-- end -->\n"
HISTORY = "## History\n\n_Newest first._\n\n"
FRESH = ("## Today \u2014 2026-01-09\n\n- [ ] main-project\n- [ ] learning\n- [ ] inbox-size\n\n"
         f"**Notes:**\n{mr.HABITS_PLACEHOLDER}\n\n---\n\n")
MOVED = "### 2026-01-05\n\n- [x] main-project\n- [ ] learning\n- [ ] inbox-size\n\n_A real note._\n\n"


def main() -> int:
    failures = 0

    def check(label: str, ok: bool) -> None:
        nonlocal failures
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}")

    with tempfile.TemporaryDirectory() as tmp:
        vault = Path(tmp)
        path = vault / "HABITS.md"
        day = date(2026, 1, 9)

        def roll(text: str, today: date = day) -> tuple[object, str]:
            path.write_bytes(text.encode("utf-8"))
            try:
                changed: object = mr.roll_habits(vault, today)
            except ValueError:
                changed = "refused"
            return changed, path.read_bytes().decode("utf-8")

        original = HEAD + TODAY + NOTES + HISTORY + OLD
        expected = HEAD + FRESH + HISTORY + MOVED + OLD
        changed, text = roll(original)
        check("the old checklist tops History, checks and note intact", changed is True and text == expected)
        changed, text = roll(expected)
        check("a second run changes nothing", changed is False and text == expected)
        changed, text = roll(expected, date(2026, 1, 10))
        check("an unused notes line isn't archived", changed is True and text.count(mr.HABITS_PLACEHOLDER) == 1)
        check("a date in the future is left alone", roll(original, date(2026, 1, 1)) == (False, original))
        changed, text = roll(original.replace("\n", "\r\n"))
        check("Windows line endings are kept", changed is True and text == expected.replace("\n", "\r\n"))
        changed, text = roll(HEAD + TODAY + NOTES + "## History\n")
        check("an empty History works", changed is True and text.endswith("## History\n\n" + MOVED.rstrip("\n") + "\n"))
        for label, bad in {
            "no History": HEAD + TODAY,
            "two Today sections": HEAD + TODAY + TODAY + HISTORY,
            "no date": original.replace(" \u2014 2026-01-05", ""),
            "no checklist": HEAD + "## Today \u2014 2026-01-05\n\nText\n\n---\n\n" + HISTORY,
        }.items():
            check(f"{label}: refused, file untouched", roll(bad) == ("refused", bad))
        check("no temporary file is left behind", [p.name for p in vault.iterdir()] == ["HABITS.md"])
        path.unlink()
        check("a missing file is not an error", mr.roll_habits(vault, day) is False)

        # main() with no daily log: roll over, skip Claude.
        async def must_not_run(*_: str) -> str:
            raise AssertionError("Claude was called")

        path.write_bytes(original.encode("utf-8"))
        mr.VAULT_ROOT, mr.HABITS_FILE, mr.DAILY_DIR = vault, path, vault / "daily"
        mr.LOG_FILE = vault / "reflect.log"
        mr.STATE_FILE = vault / "reflect-state.json"
        mr.invoke_reflect = must_not_run
        now = datetime.now().date()
        argv = sys.argv
        try:
            sys.argv = ["memory_reflect.py", "--dry-run"]
            mr.main()
            check("a dry run doesn't touch the file", path.read_bytes().decode("utf-8") == original)
            sys.argv = ["memory_reflect.py", "--date", (now - timedelta(days=1)).isoformat()]
            code = mr.main()
        finally:
            sys.argv = argv
        events = [json.loads(line)["event"] for line in mr.LOG_FILE.read_text(encoding="utf-8").splitlines()]
        check("no daily log: rolled over, Claude skipped",
              code == 0 and events == ["habits", "skipped"]
              and f"## Today \u2014 {now.isoformat()}" in path.read_text(encoding="utf-8"))

    print("\nall green" if not failures else f"\n{failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
