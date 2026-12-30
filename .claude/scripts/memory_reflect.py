"""Daily reflection — scheduled at 07:45 EST.

Reads yesterday's daily log and asks Claude to:
  * extract decisions, lessons, new facts, completed items, open loops
  * promote decisions/lessons to MEMORY.md (or the right project's decisions.md)
  * return a brief "Yesterday in review", which Python appends to yesterday's daily
    log so Obsidian preserves the summary inline

Python does the context gathering, rolls HABITS.md over to today's checklist and writes
the review; Claude does the judgement + the other writes.

Task Scheduler starts this every 30 minutes, because the laptop is often asleep at the
first start. Each run finishes the oldest unfinished day and exits at once when there is
none. STATE_FILE records which days are done.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".claude" / "scripts"))

from security.scheduled import scheduled_guard  # noqa: E402

VAULT_ROOT = Path(os.environ.get("SECOND_BRAIN_VAULT", str(Path.home() / "second-brain-vault")))
SOUL_FILE = VAULT_ROOT / "SOUL.md"
DAILY_DIR = VAULT_ROOT / "daily"
HABITS_FILE = VAULT_ROOT / "HABITS.md"
MEMORY_FILE = VAULT_ROOT / "MEMORY.md"
LOG_FILE = PROJECT_ROOT / ".claude" / "data" / "state" / "reflect.log"
STATE_FILE = PROJECT_ROOT / ".claude" / "data" / "state" / "reflect-state.json"
LOG_MAX_BYTES = 200_000

CLAUDE_TIMEOUT_SECONDS = 600  # Task Scheduler stops the whole task at 15 minutes
TOOLS = ["Read", "Write", "Edit"]
CATCH_UP_DAYS = 3   # older unfinished days are dropped
MAX_ATTEMPTS = 6    # per day, so a lasting fault can't use up the Claude allowance

HABITS_PLACEHOLDER = "_Add notes for the day here. They move to History with the checklist._"


ERROR_KINDS = {  # first match wins
    "login": ("authenticat", "log in", "/login", "401", "oauth", "api key"),
    "usage limit": ("usage limit", "rate limit", "rate_limit", "429", "hit your limit", "quota"),
    "overloaded": ("overloaded", "529", "503"),
    "prompt too long": ("too long", "context window"),
    "timeout": ("timeout", "timed out"),
    "network": ("connect", "network", "socket", "econn", "enotfound", "getaddrinfo", "dns"),
    "claude exited": ("exit code", "terminated process", "not found"),
}


# How far the current run got. A timeout cancels invoke_reflect, so it can't return this.
_progress: dict[str, object] = {}


def _log(event: str, **fields: object) -> None:
    """Append one JSON line to LOG_FILE. Task Scheduler runs this with pythonw.exe, which
    has no console. Never pass note text, prompts, responses or raw exception messages."""
    record = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "event": event, **fields}
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.is_file() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except OSError:
        pass  # logging must never break the run


def _error_fields(exc: BaseException) -> dict[str, object]:
    """What failed and where. Leaves out the message, which can quote note text."""
    frames = traceback.extract_tb(exc.__traceback__)[-4:]
    fields: dict[str, object] = {
        "error": type(exc).__name__,
        "where": [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames],
    }
    # The SDK often raises a bare Exception, so name the likely cause. Fixed words only.
    text = f"{exc} {getattr(exc, 'stderr', None) or ''}".lower()
    fields["kind"] = next((kind for kind, words in ERROR_KINDS.items() if any(w in text for w in words)), "other")
    for name in ("exit_code", "subtype", "api_error_status", "terminal_reason", "errno"):
        value = getattr(exc, name, None)
        if value is not None:
            fields[name] = value
    return fields


def _load_state() -> dict:
    """`since`: the first day this file tracks. `done`: finished days. `attempts`: per day."""
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {"since": str(state["since"]), "done": list(state["done"]), "attempts": dict(state["attempts"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {"since": "", "done": [], "attempts": {}}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["done"] = sorted(set(state["done"]))[-30:]
    state["attempts"] = {d: n for d, n in state["attempts"].items() if d not in state["done"]}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def next_day(state: dict, today: date) -> date | None:
    """The oldest recent day that isn't finished and has attempts left, or None."""
    days = [today - timedelta(days=n) for n in range(CATCH_UP_DAYS, 0, -1)]
    since = state["since"] or days[-1].isoformat()  # a new state file starts at yesterday
    for day in days:
        key = day.isoformat()
        if key >= since and key not in state["done"] and state["attempts"].get(key, 0) < MAX_ATTEMPTS:
            return day
    return None


def _warn_gave_up(day: str) -> None:
    _log("gave_up", date=day, attempts=MAX_ATTEMPTS)
    try:
        from notifier import notify
        notify("SecondBrain — daily reflection failed", f"Gave up on {day}. See reflect.log.")
    except Exception:  # noqa: BLE001 — a notification must never break the run
        pass


def _venv_env() -> dict[str, str]:
    """Prepend our venv's Scripts dir to PATH so Bash-tool calls in the
    reflection agent run the venv Python (where fastembed/sqlite-vec live)."""
    env = dict(os.environ)
    scripts_dir = str(Path(sys.executable).parent)
    env["PATH"] = scripts_dir + os.pathsep + env.get("PATH", "")
    return env


def _habits_today(text: str) -> tuple[date, str, re.Match] | None:
    """The Today section of HABITS.md: its date, its body and the match. None if unclear."""
    if len(re.findall(r"(?m)^## Today\b", text)) != 1 or len(re.findall(r"(?m)^## History[ \t]*$", text)) != 1:
        return None
    m = re.search(r"(?ms)^## Today\b[^\n\d]*(\d{4}-\d\d-\d\d)[ \t]*\n(.*?)(?=^---[ \t]*$|^## )", text)
    if not m or m.end() > re.search(r"(?m)^## History", text).start():
        return None
    try:
        return date.fromisoformat(m.group(1)), m.group(2), m
    except ValueError:
        return None


def roll_habits(vault_root: Path, today: date) -> bool:
    """Move an out-of-date Today checklist to the top of History and start a fresh one.

    Returns True if it changed the file. Safe to call on every run: it does nothing once the
    checklist carries today's date. Raises ValueError, and leaves the file alone, if the
    layout isn't the one it knows.
    """
    path = vault_root / "HABITS.md"
    if not path.is_file():
        return False
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")

    found = _habits_today(text)
    if found is None:
        raise ValueError("HABITS.md doesn't have one dated Today section followed by one History section")
    day, body, section = found
    if day >= today:
        return False
    items = re.findall(r"(?m)^[-*] \[[ xX]\] .+$", body)
    if not items:
        raise ValueError("HABITS.md has no checklist under Today")

    # History entries have no Notes label, and an untouched placeholder isn't a note.
    archived = body.replace(HABITS_PLACEHOLDER, "")
    archived = re.sub(r"(?m)^\*\*Notes:\*\*[ \t]*(?:\n|$)", "", archived)
    archived = re.sub(r"\n{3,}", "\n\n", archived).strip("\n")
    entry = f"### {day.isoformat()}\n\n{archived}\n\n"

    fresh = "\n".join(re.sub(r"\[[xX]\]", "[ ]", item, count=1) for item in items)
    heading = section.group(0).split("\n", 1)[0].replace(day.isoformat(), today.isoformat())
    before = text[:section.start()] + f"{heading}\n\n{fresh}\n\n**Notes:**\n{HABITS_PLACEHOLDER}\n\n"
    after = text[section.end():]

    # Newest first, below any introduction to the History section.
    start = re.search(r"(?m)^## History[ \t]*(?:\n|$)", after).end()
    first = re.search(r"(?m)^### |^## ", after[start:])
    if first:
        cut = start + first.start()
        after = after[:cut] + entry + after[cut:]
    else:
        after = after.rstrip("\n") + "\n\n" + entry.rstrip("\n") + "\n"

    new = before + after
    tmp = path.with_name(".HABITS.md.tmp")
    try:
        tmp.write_bytes((new.replace("\n", "\r\n") if crlf else new).encode("utf-8"))
        os.replace(tmp, path)  # the file is never half-written
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _review_marker(day: str) -> str:
    """Identifies a review Python wrote. The heading alone won't do: the daily logs hold
    saved conversations, which can quote it."""
    return f"<!-- daily-reflection {day} -->"


def has_review(day: str) -> bool:
    return _review_marker(day) in _read_or_empty(DAILY_DIR / f"{day}.md").splitlines()


def write_review(day: str, response: str) -> bool:
    """Append the <review> in Claude's response to the daily log, once. True if it was added.

    Claude can't do this reliably itself: its Edit tool needs text that appears only once,
    and a log can hold the same session several times.
    """
    m = re.search(r"(?s)<review>(.+?)</review>", response)
    body = re.sub(r"\A\s*#+ Yesterday in review[ \t]*\n", "", m.group(1)).strip() if m else ""
    if not body or has_review(day):
        return False
    path = DAILY_DIR / f"{day}.md"
    old = path.read_bytes()
    text = f"\n{_review_marker(day)}\n## Yesterday in review\n\n{body}\n"
    if old and not old.endswith(b"\n"):
        text = "\n" + text
    if b"\r\n" in old:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    with path.open("ab") as fh:
        fh.write(text.encode("utf-8"))
    return True


REFLECT_SYSTEM_PROMPT = """{soul}

You are running the **daily reflection** for {yesterday_date}. Mandate:

1. Read the daily log below. Extract, as crisp bullets:
   - **Decisions** made (with rationale)
   - **Lessons / insights** (what I'd do differently)
   - **New facts** worth remembering across sessions
   - **Completed** items
   - **Open loops** carrying forward
   If a category is empty, skip its heading. The log can hold the same session more than
   once; count it once.
   **Start your reply with this summary, before you use any tool**, between <review> and
   </review>. Use `###` for the headings and one tight bullet per item. A script adds it
   to the daily log.

2. **Promote** the important items:
   - Cross-cutting decisions and lessons → append as a dated section to
     `{vault}/MEMORY.md`, and add a one-line
     index entry under "Decisions" (keep MEMORY.md under 200 lines — prune
     the oldest entries if you'd push past that).
   - Project-specific decisions → append under a dated H2 in
     `{vault}/projects/<slug>/decisions.md`
     (create the file from a simple `# <slug> — decisions` header if missing).
   - Use Obsidian wikilinks `[[...]]` inside the vault.

3. **Habits**: do NOT edit HABITS.md. A script has already moved the old checklist
   to History and started a fresh one for {today_date}.

4. **Daily log**: do NOT edit anything in `{vault}/daily`. The script writes the review.

5. Do NOT invoke any skill. You own this workflow directly. Your only tools are
   Read, Write and Edit, limited to the vault. There is no shell or file search.
   You have about 8 minutes, so batch related changes into as few edits as you can.

6. An earlier attempt at this same day may have stopped partway. Read each file before
   you add to it. If it already covers an item from this log, don't add it again; only
   add what is missing.

7. Finish with one line:
     REFLECT_OK: files_edited=<count>
"""


def _read_or_empty(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


async def invoke_reflect(yesterday_date: str, today_date: str, yesterday_log: str) -> str:
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        HookMatcher,
        ResultMessage,
        TextBlock,
        ToolUseBlock,
    )

    soul = _read_or_empty(SOUL_FILE)
    system_prompt = REFLECT_SYSTEM_PROMPT.format(
        soul=soul,
        vault=VAULT_ROOT,
        yesterday_date=yesterday_date,
        today_date=today_date,
    )

    options = ClaudeAgentOptions(
        system_prompt=system_prompt,
        setting_sources=["project"],
        hooks={"PreToolUse": [HookMatcher(hooks=[scheduled_guard(PROJECT_ROOT, VAULT_ROOT)])]},
        tools=TOOLS,  # what Claude is offered; the guard above still checks every call
        allowed_tools=TOOLS,
        permission_mode="acceptEdits",
        cwd=str(PROJECT_ROOT),
        env=_venv_env(),
        skills=[],
        include_partial_messages=False,
        max_turns=30,
    )

    found = _habits_today(_read_or_empty(HABITS_FILE))
    habits_md = found[2].group(0).strip() if found else ""  # never the whole History
    memory_md = _read_or_empty(MEMORY_FILE)

    prompt = (
        f"Yesterday's date: {yesterday_date}\n"
        f"Today's date: {today_date}\n\n"
        f"### Yesterday's daily log (daily/{yesterday_date}.md)\n\n"
        f"{yesterday_log or '_(empty — no log for this date)_'}\n\n"
        f"### Today's habit checklist (for reference)\n\n"
        f"{habits_md or '_(missing)_'}\n\n"
        f"### Current MEMORY.md\n\n"
        f"{memory_md or '_(missing)_'}\n"
    )

    started = time.monotonic()
    _progress.update(prompt_chars=len(prompt), habits_chars=len(habits_md), memory_chars=len(memory_md),
                     messages=0, tools=[])

    chunks: list[str] = []
    async with ClaudeSDKClient(options=options) as client:
        await client.query(prompt)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                _progress.setdefault("first_message_s", round(time.monotonic() - started, 1))
                _progress["messages"] += 1
                for block in (msg.content or []):
                    if isinstance(block, TextBlock):
                        chunks.append(block.text)
                        # Written at once, so a later timeout can't lose it.
                        if write_review(yesterday_date, "\n".join(chunks)):
                            _progress["review_written"] = True
                    elif isinstance(block, ToolUseBlock):
                        _progress["tools"].append(block.name)
            elif isinstance(msg, ResultMessage):
                _progress.update(result=msg.subtype, is_error=msg.is_error, turns=msg.num_turns)
                if msg.is_error and msg.subtype == "success" and msg.result:
                    # The Claude API's own error, such as a usage limit or an expired login.
                    _progress["api_error"] = msg.result[:200]
    return "\n".join(chunks).strip()


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="reflect on this date instead of yesterday (YYYY-MM-DD)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the prompt context and exit without calling Claude")
    args = ap.parse_args()

    today = datetime.now().date()
    state = _load_state()
    # --date runs that day even if it is finished or out of attempts.
    pending = datetime.fromisoformat(args.date).date() if args.date else next_day(state, today)
    yesterday = pending or today - timedelta(days=1)
    today_str = today.isoformat()
    yesterday_str = yesterday.isoformat()

    log_path = DAILY_DIR / f"{yesterday_str}.md"
    yesterday_log = _read_or_empty(log_path)

    print(f"[reflect] yesterday={yesterday_str}  today={today_str}")
    print(f"[reflect] log bytes: {len(yesterday_log)}")

    if args.dry_run:
        print("--- (dry-run — not calling Claude or changing HABITS.md) ---")
        return 0

    # Before Claude, so the checklist is fresh even if the reflection fails.
    habits_ok = True
    try:
        if roll_habits(VAULT_ROOT, today):
            _log("habits", rolled=True)
    except (OSError, ValueError) as exc:
        habits_ok = False
        _log("habits_failed", **_error_fields(exc))
        print(f"[reflect] habits not rolled over: {exc}", file=sys.stderr)

    if pending is None:
        print("[reflect] every recent day is finished")
        return 0 if habits_ok else 1

    # Counted before Claude starts, so a run that is killed counts too.
    attempt = state["attempts"].get(yesterday_str, 0) + 1
    state["since"] = state["since"] or yesterday_str
    state["attempts"][yesterday_str] = attempt
    if not yesterday_log.strip():
        state["done"].append(yesterday_str)
    try:
        _save_state(state)
    except OSError as exc:
        # Without a record, every start would call Claude again.
        _log("failed", **_error_fields(exc))
        return 1

    if not yesterday_log.strip():
        _log("skipped", date=yesterday_str, reason="no daily log")
        print(f"[reflect] no daily log at {log_path} — nothing to reflect on")
        return 0 if habits_ok else 1

    started = time.monotonic()
    _progress.clear()
    _log("start", date=yesterday_str, attempt=attempt, log_chars=len(yesterday_log), timeout_s=CLAUDE_TIMEOUT_SECONDS)
    try:
        response = asyncio.run(
            asyncio.wait_for(
                invoke_reflect(yesterday_str, today_str, yesterday_log),
                timeout=CLAUDE_TIMEOUT_SECONDS,
            )
        )
    except asyncio.TimeoutError:
        _log("timeout", seconds=round(time.monotonic() - started, 1), **_progress)
        print(f"[reflect] timed out after {CLAUDE_TIMEOUT_SECONDS}s", file=sys.stderr)
        if attempt == MAX_ATTEMPTS:
            _warn_gave_up(yesterday_str)
        return 1
    except Exception as exc:  # noqa: BLE001
        _log("failed", seconds=round(time.monotonic() - started, 1), **{**_progress, **_error_fields(exc)})
        print(f"[reflect] failed:\n{traceback.format_exc()}", file=sys.stderr)
        if attempt == MAX_ATTEMPTS:
            _warn_gave_up(yesterday_str)
        return 1

    # Running out of turns, or an API error, ends the stream without raising.
    # The day is finished only once its review is really in the daily log.
    reviewed = has_review(yesterday_str)
    confirmed = "REFLECT_OK" in response and not _progress.get("is_error") and reviewed
    _log("finished", seconds=round(time.monotonic() - started, 1), confirmed=confirmed, reviewed=reviewed,
         **_progress)
    if confirmed:
        state["done"].append(yesterday_str)
        try:
            _save_state(state)
        except OSError as exc:
            _log("state_failed", **_error_fields(exc))
    elif attempt == MAX_ATTEMPTS:
        _warn_gave_up(yesterday_str)

    print("\n===== claude response =====")
    print(response or "(empty)")
    return 0 if confirmed and habits_ok else 1


if __name__ == "__main__":
    sys.exit(main())
