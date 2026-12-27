"""Guard for the unattended agents (heartbeat, daily reflection).

They read untrusted mail and Slack text with nobody watching, so they get an allowlist
on top of the shared rules: a few file tools, and one command.

The guard is passed to the Agent SDK as a callback because `setting_sources=["project"]`
doesn't load hooks from the user's own `~/.claude/settings.json`. A guard wired up there
never runs for these agents.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

from security.guardrails import SHELL_TOOLS, check_tool_call

# The only command either agent needs. The query can't contain quotes, `$`, backticks or
# newlines, so it can't end the argument and start another command in Bash or PowerShell.
MEMORY_SEARCH = re.compile(
    r"\.venv/(?:Scripts/python\.exe|bin/python) \.claude/scripts/rag/memory_search\.py"
    r""" "[\w .,:@/'+&#?()-]*"(?: --path-prefix [\w/-]+)?(?: --k \d{1,2})?"""
)


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def check_scheduled_call(tool_name: str, tool_input: dict[str, Any], *,
                         project_root: Path, vault_root: Path) -> str | None:
    """Return a reason to deny the call, or None. Anything unrecognized is denied."""
    reason = check_tool_call(tool_name, tool_input)
    if reason:
        return reason

    if tool_name in SHELL_TOOLS:
        if MEMORY_SEARCH.fullmatch((tool_input.get("command") or "").strip()):
            return None
        return "Scheduled agents may only run memory_search.py, exactly as the prompt shows it."

    if tool_name in {"Read", "Write", "Edit"}:
        raw = tool_input.get("file_path") or ""
        if not raw:
            return "No file path given."
        # Resolving first defeats `..` and symlinks. Relative paths start at the agent's cwd.
        path = (project_root / raw).resolve()
        vault = vault_root.resolve()
        if check_tool_call(tool_name, {"file_path": str(path)}):
            return "That path holds secrets."
        if tool_name == "Read":
            if _inside(path, vault) or _inside(path, project_root.resolve()):
                return None
            return "Scheduled agents may only read the vault and this project."
        # Hidden folders hold hooks and settings that other programs execute.
        if _inside(path, vault) and not any(p.startswith(".") for p in path.relative_to(vault).parts):
            return None
        return "Scheduled agents may only write notes and drafts inside the vault."

    return f"`{tool_name}` is not available to scheduled agents."


def scheduled_guard(project_root: Path, vault_root: Path) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Build the PreToolUse callback. Register it without a matcher so it sees every tool."""

    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        tool_name = ""
        try:
            tool_name = input_data["tool_name"]
            reason = check_scheduled_call(tool_name, input_data.get("tool_input") or {},
                                          project_root=project_root, vault_root=vault_root)
        except Exception as exc:  # noqa: BLE001
            # The SDK lets a call through when a callback raises, so refuse it here.
            reason = f"The guard failed ({type(exc).__name__}), so the call was refused."
        if reason is None:
            return {}
        # Under pythonw.exe, which Task Scheduler uses, sys.stderr is None. A failed log
        # line must not raise here, because that would let the call through.
        try:
            sys.stderr.write(f"[scheduled_guard] denied {tool_name}: {reason}\n")
        except Exception:  # noqa: BLE001
            pass
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"[guardrail] {reason}",
            }
        }

    return guard
