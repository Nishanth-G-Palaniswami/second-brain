"""The heartbeat reports failed connections, and keeps its state between runs.

Nothing here calls a real service, shows a notification or touches real state.

Run:
    python tests/test_heartbeat_state.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / ".claude" / "scripts"))

import heartbeat as hb  # noqa: E402

DOWN = {"_error": "RuntimeError: refused"}
MAIL = [{"thread_id": "t1", "sender": "a", "subject": "s"}]


def snap(**up: list) -> dict:
    return {**{k: up.get(k, DOWN) for k in ("gmail", "slack", "github", "calendar")}, "_built_at": "now"}


def main() -> int:
    failures = 0

    def check(label: str, ok: bool) -> None:
        nonlocal failures
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}")

    with tempfile.TemporaryDirectory() as tmp:
        hb.STATE_FILE = Path(tmp) / "state.json"
        hb.LOG_FILE = Path(tmp) / "heartbeat.log"
        hb.DAILY_DIR = Path(tmp)
        toasts: list[str] = []
        hb.notify = lambda title, body="", **_: toasts.append(body) or True
        hb.gmail.promote_drafts = lambda *a, **k: []
        hb.gmail.expire_drafts = lambda *a, **k: []
        hb.refresh_memory_index = lambda: None
        hb.refresh_job_listings = lambda state: None
        hb.late_day_nudge_due = lambda: False
        day = ["2026-01-01"]
        hb._today_local_date = lambda: day[0]

        async def answers(_: str) -> str:
            return "DRAFTS_WRITTEN: none"

        async def breaks(_: str) -> str:
            raise ValueError("no")

        def run(snapshot: dict, *args: str, claude=answers) -> tuple[int, list[str], dict]:
            toasts.clear()
            hb.build_snapshot = lambda: snapshot
            hb.invoke_claude = claude
            argv, stdout, stderr = sys.argv, sys.stdout, sys.stderr
            sys.argv = ["heartbeat.py", *args]
            sys.stdout = sys.stderr = None  # as under pythonw.exe
            try:
                code = hb.main()
            finally:
                if sys.stderr is not None:
                    sys.stderr.close()
                sys.argv, sys.stdout, sys.stderr = argv, stdout, stderr
            return code, list(toasts), json.loads(hb.STATE_FILE.read_text(encoding="utf-8"))

        hb.save_state({"last_jobs_refresh_at": "keep me", "last_diff_at": "july"})
        code, shown, state = run(snap())
        check("all sources down: the run fails and warns", code == 1 and len(shown) == 1)
        check("state is still saved, and unknown keys survive",
              "snapshot" in state and state["last_jobs_refresh_at"] == "keep me" and state["last_diff_at"] == "july")
        check("the errors are logged without a console",
              "slack: RuntimeError: refused" in hb.LOG_FILE.read_text(encoding="utf-8"))
        check("no second warning the same day", run(snap())[:2] == (1, []))
        day[0] = "2026-01-02"
        check("one warning the next day", len(run(snap())[1]) == 1 and run(snap())[1] == [])

        quiet = snap(gmail=[], calendar=[], github=[])
        check("one source down: the run doesn't fail", run(quiet)[:2] == (0, []))
        check("another source failing warns at once", len(run(snap(gmail=[], calendar=[]))[1]) == 1)
        code, shown, state = run(snap(gmail=[], calendar=[], github=[], slack=[]))
        check("recovery is quiet", code == 0 and shown == [] and state["failure_alert_date"] is None)
        code, shown, state = run(snap(), "--no-toast")
        check("a silenced run doesn't use up the day's warning", shown == [] and state["failure_alert_date"] is None)

        run(snap(gmail=[], calendar=[], github=[], slack=[]))
        new = snap(gmail=MAIL, calendar=[], github=[], slack=[])
        code, _, state = run(new, claude=breaks)
        check("if Claude fails, the run fails and the mail stays new", code == 1 and state["snapshot"]["gmail"] == [])
        code, _, state = run(new)
        check("the next run handles it", code == 0 and state["snapshot"]["gmail"] == MAIL
              and state["last_jobs_refresh_at"] == "keep me")

    # An integration must report total failure, not an empty list.
    from integrations import github as gh, slack

    class Refuses:
        def __getattr__(self, _):
            def call(*a, **k):
                raise self.error
            return call

    def raises(fn) -> bool:
        try:
            fn()
        except RuntimeError:
            return True
        return False

    from slack_sdk.errors import SlackApiError
    client = Refuses()
    client.error = SlackApiError("no", {"ok": False, "error": "invalid_auth"})
    slack._get_client = lambda: client
    slack._self_id = lambda: "U1"
    slack._load_user_cache = dict
    slack._save_user_cache = lambda cache: None
    check("Slack: a refused channel list is an error", raises(lambda: slack.list_attention("0", update_state=False)))
    slack._iter_conversations = lambda *_: [{"id": "D1", "is_im": True}, {"id": "D2", "is_im": True}]
    stderr, sys.stderr = sys.stderr, open(hb.os.devnull, "w")
    try:
        check("Slack: refused by every conversation is an error",
              raises(lambda: slack.list_attention("0", update_state=False)))
        from github import GithubException
        client.error = GithubException(404, {"message": "Not Found"}, {})
        gh._get_client = lambda: client
        gh._login = lambda: "me"
        gh.active_repos = lambda: [gh.RepoRef("a", "o", "a"), gh.RepoRef("b", "o", "b")]
        check("GitHub: refused by every repo is an error", raises(gh.list_attention))
    finally:
        sys.stderr.close()
        sys.stderr = stderr

    print("\nall green" if not failures else f"\n{failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
