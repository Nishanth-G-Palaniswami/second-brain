"""Regression: --path-prefix (and the default drafts/expired/ exclusion) must
filter *before* the candidate pool is cut, not after.

search() used to take the global top-20 vector + FTS candidates and only then
drop chunks outside the prefix. A prefix covering a small slice of the vault
(drafts/sent is ~7 of 6k chunks — the heartbeat's voice-matching lookup) came
back empty even when matching chunks existed. Same bug shape for the default
exclusion: a pool full of expired drafts left fewer than k results.

Indexes a throwaway vault with the real indexer, where 30 distractor notes
outrank the few in-scope ones.

Run:
    .venv\\Scripts\\python.exe tests\\test_path_prefix.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_RAG = _REPO / ".claude" / "scripts" / "rag"
sys.path.insert(0, str(_RAG))

from db import connect  # noqa: E402
from memory_search import search  # noqa: E402

INDEXER = _RAG / "memory_index.py"
DISTRACTORS = 30


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _build_vault(vault: Path) -> None:
    for i in range(DISTRACTORS):
        # Strong matches for "heartbeat schedule" outside drafts/sent/.
        _write(vault / "projects" / f"n{i:02}.md", f"# Heartbeat {i}\n\nThe heartbeat schedule runs the heartbeat every 30 minutes. Note {i}.\n")
        # Strong matches for "lighthouse keeper" that only exist as expired drafts.
        _write(vault / "drafts" / "expired" / f"e{i:02}.md", f"# Lighthouse {i}\n\nLighthouse keeper lighthouse keeper draft {i}.\n")
    _write(vault / "drafts" / "sent" / "s1.md", "# Reply\n\nThanks — moving the heartbeat schedule to mornings works for me.\n")
    _write(vault / "drafts" / "sent" / "s2.md", "# Follow-up\n\nCircling back on the schedule for our sync.\n")
    _write(vault / "daily" / "d1.md", "# Day\n\nVisited the old lighthouse; the keeper was out.\n")
    _write(vault / "daily" / "d2.md", "# Day\n\nRead a novel about a lighthouse keeper.\n")


def _check(label: str, ok: bool, detail: object = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label:<58} {detail}")
    return ok


def main() -> int:
    results: list[bool] = []
    with tempfile.TemporaryDirectory() as td:
        vault, db = Path(td) / "vault", Path(td) / "t.db"
        _build_vault(vault)
        r = subprocess.run(
            [sys.executable, str(INDEXER), "--vault", str(vault), "--db", str(db)],
            capture_output=True, text=True, timeout=300,
        )
        if r.returncode != 0:
            print(r.stderr)
            return 1

        conn = connect(db)
        try:
            sent = [h.path for h in search(conn, "heartbeat schedule", 3, "drafts/sent/")]
            results.append(_check("prefix finds in-scope chunks outranked globally", set(sent) == {"drafts/sent/s1.md", "drafts/sent/s2.md"}, sent))
            results.append(_check("prefix result ranks the better match first", sent[:1] == ["drafts/sent/s1.md"], sent))

            default = [h.path for h in search(conn, "lighthouse keeper", 3, None)]
            results.append(_check("default search never returns drafts/expired/", not any(p.startswith("drafts/expired/") for p in default), default))
            results.append(_check("default search still fills from non-expired notes", {"daily/d1.md", "daily/d2.md"} <= set(default), default))

            expired = [h.path for h in search(conn, "lighthouse keeper", 3, "drafts/expired/")]
            results.append(_check("explicit drafts/expired/ prefix opts back in", len(expired) == 3 and all(p.startswith("drafts/expired/") for p in expired), expired))

            results.append(_check("prefix matching nothing returns nothing", search(conn, "heartbeat", 3, "nope/") == []))
            many = search(conn, "heartbeat schedule", 5, None)
            results.append(_check("k is respected", len(many) == 5, len(many)))
        finally:
            conn.close()

    failed = results.count(False)
    if failed:
        print(f"\n{failed} failed")
        return 1
    print("\nall green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
