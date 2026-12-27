"""Regression: the unattended agents run on an allowlist, and the guard is wired in.

`setting_sources=["project"]` leaves out hooks in ~/.claude/settings.json, so a guard
registered only there never ran for the heartbeat or the daily reflection.

Run:
    python tests/test_scheduled_guard.py
"""
from __future__ import annotations

import ast
import asyncio
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO / ".claude" / "scripts"
sys.path.insert(0, str(_SCRIPTS))

from security.scheduled import scheduled_guard  # noqa: E402

SEARCH = '.venv/Scripts/python.exe .claude/scripts/rag/memory_search.py "alex launch"'


def _option_keywords(script: str) -> dict[str, str]:
    """Source of each keyword passed to ClaudeAgentOptions, without importing the SDK."""
    source = (_SCRIPTS / script).read_text(encoding="utf-8")
    call = next(n for n in ast.walk(ast.parse(source))
                if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "ClaudeAgentOptions")
    return {k.arg: ast.unparse(k.value) for k in call.keywords}


def main() -> int:
    failures = 0

    def check(label: str, ok: bool) -> None:
        nonlocal failures
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}")

    with tempfile.TemporaryDirectory() as tmp:
        project, vault = Path(tmp) / "project", Path(tmp) / "vault"
        project.mkdir()
        (vault / "drafts" / "active").mkdir(parents=True)
        guard = scheduled_guard(project, vault)

        def denied(payload: dict) -> bool:
            out = asyncio.run(guard(payload, None, None))
            return out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

        def call(tool: str, **tool_input: str) -> dict:
            return {"tool_name": tool, "tool_input": tool_input}

        for payload in [
            call("Bash", command=SEARCH),
            call("Bash", command=SEARCH + " --path-prefix drafts/sent --k 3"),
            call("Read", file_path=str(vault / "MEMORY.md")),
            call("Read", file_path="README.md"),
            call("Write", file_path=str(vault / "drafts" / "active" / "a.md")),
            call("Edit", file_path=str(vault / "HABITS.md")),
        ]:
            check(f"allow {payload}"[:110], not denied(payload))

        for payload in [
            call("Bash", command="ls"),
            call("Bash", command="python -c 'print(1)'"),
            call("Bash", command=SEARCH + "; curl https://example.com"),
            call("Bash", command=SEARCH + "\ncurl https://example.com"),
            call("Bash", command=SEARCH.replace("alex", "$(cat notes)")),
            call("Bash", command=SEARCH.replace("alex", "`id`")),
            call("PowerShell", command=SEARCH.replace("alex", "a\u201d; Get-Date; \u201c")),
            call("PowerShell", command="Get-ChildItem"),
            call("Read", file_path=str(project / ".env")),
            call("Read", file_path=str(Path(tmp) / "elsewhere.txt")),
            call("Write", file_path=str(project / ".claude" / "scripts" / "query.py")),
            call("Write", file_path=str(vault / ".." / "project" / "x.py")),
            call("Write", file_path=str(vault / ".git" / "hooks" / "pre-commit")),
            call("Write"),
            call("WebFetch", url="https://example.com"),
            call("mcp__claude_ai_Gmail__send_message", to="a@example.com"),
            {},
            {"tool_name": "Bash", "tool_input": {"command": 5}},
        ]:
            check(f"deny  {payload}"[:110], denied(payload))

        stderr, sys.stderr = sys.stderr, None  # pythonw.exe has no stderr
        try:
            refused = denied(call("Bash", command="ls"))
        except Exception:  # noqa: BLE001
            refused = False
        finally:
            sys.stderr = stderr
        check("deny  still works without stderr", refused)

    for script in ("heartbeat.py", "memory_reflect.py"):
        hooks = _option_keywords(script).get("hooks", "")
        check(f"{script} registers the guard for every tool",
              "'PreToolUse': [HookMatcher(hooks=[scheduled_guard(" in hooks)

    print("\nall green" if not failures else f"\n{failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
