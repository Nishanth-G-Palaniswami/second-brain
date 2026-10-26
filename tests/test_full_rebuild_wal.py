"""Regression: `memory_index.py --full` must be atomic and WAL-safe.

`--full` used to `unlink()` memory.db and start over. Replayed against that
pre-fix indexer (one that unlinked the DB file) via RAG_INDEXER:
  A fails — unlink raises WinError 32 while any reader has the DB open, so an
    unattended rebuild dies whenever search/chat/heartbeat holds a connection.
  B fails — the old index was deleted up front; a killed rebuild (the
    heartbeat's 600 s timeout) left 0 chunks.
  C passes on both — SQLite discards a leftover WAL when the DB file is
    empty, so the stranded -wal was not a corruption path. Kept as a guard.
Now --full drops and recreates the index tables inside the indexer's BEGIN
IMMEDIATE transaction; the file is never deleted.

Scenarios (real indexer subprocess, throwaway vault + DB):
  A  --full while a reader holds an open snapshot
  B  --full hard-killed with ≥64 KB of uncommitted frames in the WAL →
     previous index intact, rerun recovers
  C  --full over a hot WAL (committed, un-checkpointed) left by a crashed writer
  D  --full while another writer holds the lock → fails loudly, index intact
  E  --full picks up a schema change (old vec dimension)
  F  reset_index refuses to run outside a transaction

Run:
    .venv\\Scripts\\python.exe tests\\test_full_rebuild_wal.py
Replay against another indexer (e.g. a pre-fix copy):
    set RAG_INDEXER=<path>\\memory_index.py
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_RAG = _REPO / ".claude" / "scripts" / "rag"
sys.path.insert(0, str(_RAG))

from db import check_index, connect, index_is_healthy, reset_index  # noqa: E402
from memory_search import fts_search  # noqa: E402

INDEXER = Path(os.environ.get("RAG_INDEXER", _RAG / "memory_index.py"))
KILL_VAULT_NOTES = 150
KILL_NOTE_FILLER = 8  # sections of padding per note: makes the rebuild txn outgrow the page cache
KILL_MIN_WAL_BYTES = 64 * 1024  # ~15 frames: only a spilling uncommitted txn writes this much


def _write_vault(vault: Path, term: str, n: int = 3, filler: int = 0) -> None:
    pad = "".join(f"\n\n## Part {j}\n\n" + f"Padding sentence {j} for {term}. " * 40 for j in range(filler))
    for i in range(n):
        p = vault / f"n{i:03}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# Note {i}\n\nThis note mentions {term} and item {i}.{pad}\n", encoding="utf-8")


def _index(vault: Path, db: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(INDEXER), "--vault", str(vault), "--db", str(db), *extra],
        capture_output=True, text=True, timeout=600,
    )


def _state(db: Path, *terms: str) -> dict[str, object]:
    """Fresh-connection view: integrity, consistency, chunk count, term hits."""
    conn = connect(db)
    try:
        out: dict[str, object] = {
            "integrity": conn.execute("PRAGMA integrity_check").fetchone()[0],
            "healthy": index_is_healthy(check_index(conn)),
            "chunks": conn.execute("SELECT count(*) FROM chunks").fetchone()[0],
        }
        for t in terms:
            out[t] = len(fts_search(conn, t, 1000))
        return out
    finally:
        conn.close()


def _check(label: str, ok: bool, detail: object = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label:<60} {detail}")
    return ok


def scenario_open_reader(root: Path) -> list[bool]:
    vault, db = root / "vault", root / "a.db"
    _write_vault(vault, "zebracorn")
    r = _index(vault, db)
    assert r.returncode == 0, r.stderr
    ino_before = db.stat().st_ino

    reader = connect(db)
    reader.isolation_level = None  # manual transaction control
    reader.execute("BEGIN")
    before = len(fts_search(reader, "zebracorn", 100))  # snapshot starts here

    _write_vault(vault, "wombatize")
    r = _index(vault, db, "--full")
    res = [_check("A --full succeeds while a reader holds a snapshot", r.returncode == 0, r.stderr.strip()[-160:])]
    res.append(_check("A reader still sees its pre-rebuild snapshot",
                      len(fts_search(reader, "zebracorn", 100)) == before > 0 and not fts_search(reader, "wombatize", 100)))
    reader.execute("COMMIT")
    res.append(_check("A same reader sees the new index after its txn ends",
                      fts_search(reader, "wombatize", 100) and not fts_search(reader, "zebracorn", 100)))
    reader.close()
    res.append(_check("A DB file was never replaced", db.exists() and db.stat().st_ino == ino_before))
    s = _state(db)
    res.append(_check("A integrity ok + index healthy", s["integrity"] == "ok" and s["healthy"], s))
    return res


def scenario_killed_rebuild(root: Path) -> list[bool]:
    vault, db = root / "vault", root / "b.db"
    _write_vault(vault, "oldterm", KILL_VAULT_NOTES, filler=KILL_NOTE_FILLER)
    r = _index(vault, db)
    assert r.returncode == 0, r.stderr
    before = _state(db, "oldterm")

    _write_vault(vault, "newterm", KILL_VAULT_NOTES, filler=KILL_NOTE_FILLER)
    wal = db.with_name(db.name + "-wal")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(INDEXER), "--vault", str(vault), "--db", str(db), "--full"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    seen: list[str] = []
    spilled = 0
    for line in proc.stdout:
        seen.append(line)
        # Kill only once the open transaction has spilled pages into the WAL, so
        # recovery has to discard real uncommitted frames, not just cache.
        spilled = wal.stat().st_size if wal.exists() else 0
        if spilled >= KILL_MIN_WAL_BYTES and line.startswith("[index]"):
            break
    proc.kill()  # TerminateProcess on Windows: no cleanup, no rollback code runs
    proc.wait()
    rest = proc.stdout.read()
    proc.stdout.close()
    proc.stderr.close()
    mid_run = spilled >= KILL_MIN_WAL_BYTES and "done:" not in "".join(seen) + rest
    res = [_check("B killed mid-rebuild with uncommitted frames in the WAL", mid_run,
                  f"{len(seen)} lines before kill, wal={spilled}B")]

    after = _state(db, "oldterm", "newterm")
    res.append(_check("B after crash: integrity ok + index healthy", after["integrity"] == "ok" and after["healthy"], after))
    res.append(_check("B after crash: previous index fully intact",
                      after["chunks"] == before["chunks"] and after["oldterm"] == before["oldterm"] and after["newterm"] == 0,
                      f"chunks {before['chunks']}->{after['chunks']}"))
    r = _index(vault, db, "--full")
    final = _state(db, "oldterm", "newterm")
    res.append(_check("B rerun after crash completes cleanly",
                      r.returncode == 0 and final["integrity"] == "ok" and final["healthy"]
                      and final["newterm"] > 0 and final["oldterm"] == 0, final))
    return res


HOT_WAL_WRITER = textwrap.dedent("""
    import os, sys
    sys.path.insert(0, sys.argv[2])
    from db import connect
    conn = connect(sys.argv[1])
    conn.execute("PRAGMA wal_autocheckpoint=0")  # keep committed pages in the WAL
    conn.execute("UPDATE chunks SET tokens = tokens + 0")
    conn.execute("UPDATE files SET indexed_at = indexed_at + 1")
    conn.commit()
    os._exit(0)  # crash: no close(), no checkpoint, WAL stays hot
""")


def scenario_hot_wal(root: Path) -> list[bool]:
    vault, db = root / "vault", root / "c.db"
    _write_vault(vault, "hotwalterm", 40)
    r = _index(vault, db)
    assert r.returncode == 0, r.stderr
    w = subprocess.run([sys.executable, "-c", HOT_WAL_WRITER, str(db), str(_RAG)], capture_output=True, text=True)
    wal = db.with_name(db.name + "-wal")
    hot = w.returncode == 0 and wal.exists() and wal.stat().st_size > 0
    res = [_check("C crashed writer left a hot WAL with committed frames", hot,
                  f"wal={wal.stat().st_size if wal.exists() else 0}B {w.stderr.strip()[-120:]}")]
    _write_vault(vault, "freshterm", 40)
    r = _index(vault, db, "--full")
    s = _state(db, "freshterm", "hotwalterm")
    res.append(_check("C --full over a hot WAL succeeds", r.returncode == 0, r.stderr.strip()[-160:]))
    res.append(_check("C result: integrity ok, healthy, only new content",
                      s["integrity"] == "ok" and s["healthy"] and s["freshterm"] > 0 and s["hotwalterm"] == 0, s))
    return res


def scenario_lock_held(root: Path) -> list[bool]:
    vault, db = root / "vault", root / "d.db"
    _write_vault(vault, "lockedterm")
    r = _index(vault, db)
    assert r.returncode == 0, r.stderr
    before = _state(db, "lockedterm")
    blocker = sqlite3.connect(db, timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        r = _index(vault, db, "--full")
    finally:
        blocker.rollback()
        blocker.close()
    after = _state(db, "lockedterm")
    return [
        _check("D --full fails loudly while another writer holds the lock", r.returncode != 0 and "locked" in r.stderr, r.returncode),
        _check("D index untouched", after == before, after),
    ]


def scenario_schema_change(root: Path) -> list[bool]:
    vault, db = root / "vault", root / "e.db"
    _write_vault(vault, "dimterm")
    conn = connect(db)  # an index built with an older 8-dim embedding model
    conn.execute("CREATE VIRTUAL TABLE vec_chunks USING vec0(embedding float[8])")
    conn.commit()
    conn.close()
    r = _index(vault, db, "--full")
    conn = connect(db)
    try:
        dims = {row[0] for row in conn.execute("SELECT vec_length(embedding) FROM vec_chunks")}
    finally:
        conn.close()
    s = _state(db, "dimterm")
    return [_check("E --full rebuilds vec table at the current EMBED_DIM",
                   r.returncode == 0 and dims == {384} and s["healthy"] and s["dimterm"] > 0, f"dims={dims} {r.stderr.strip()[-120:]}")]


def scenario_reset_guard(root: Path) -> list[bool]:
    conn = connect(root / "f.db")
    try:
        reset_index(conn)
        ok = False
    except RuntimeError:
        ok = True
    finally:
        conn.close()
    return [_check("F reset_index refuses to run outside a transaction", ok)]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"indexer: {INDEXER}\n")
    results: list[bool] = []
    for scenario in (scenario_open_reader, scenario_killed_rebuild, scenario_hot_wal,
                     scenario_lock_held, scenario_schema_change, scenario_reset_guard):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            try:
                results += scenario(Path(td))
            except Exception as exc:  # report and keep going so every scenario runs
                results.append(_check(f"{scenario.__name__} raised", False, repr(exc)[:200]))
    failed = results.count(False)
    if failed:
        print(f"\n{failed} failed")
        return 1
    print("\nall green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
