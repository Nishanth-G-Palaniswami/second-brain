"""Regression: incremental indexing keeps chunks, vec and FTS consistent.

The live index had 34 orphaned FTS + vec rows (one note's full chunk set)
that stayed keyword-searchable after their chunks were gone. Cause: two
indexers interleaving — delete_file_entries read the note's chunk ids, then
deleted vec/FTS by that (stale) id list but chunks *by path*, removing the
other run's fresh chunks while their vec/FTS rows survived. Fixed by deleting
chunks by id and having memory_index.py take the write lock (BEGIN IMMEDIATE)
before reading any state.

Runs the real indexer (subprocess, real embeddings) on a throwaway vault + DB.
Note deletion is simulated by moving the note out of the vault folder.

Run:
    .venv\\Scripts\\python.exe tests\\test_memory_index.py
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_RAG = _REPO / ".claude" / "scripts" / "rag"
sys.path.insert(0, str(_RAG))

from db import check_index, connect, delete_file_entries, index_is_healthy  # noqa: E402
from memory_search import fts_search  # noqa: E402

INDEXER = _RAG / "memory_index.py"


def _index(vault: Path, db: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(INDEXER), "--vault", str(vault), "--db", str(db)],
        capture_output=True, text=True, timeout=300,
    )


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _matches(db: Path, word: str) -> set[int]:
    conn = connect(db)
    try:
        return set(fts_search(conn, word, 50))
    finally:
        conn.close()


def _report(db: Path) -> dict[str, int | bool]:
    conn = connect(db)
    try:
        return check_index(conn)
    finally:
        conn.close()


def _check(label: str, ok: bool, detail: object = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label:<52} {detail}")
    return ok


def main() -> int:
    results: list[bool] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        vault, outside, db = root / "vault", root / "outside", root / "t.db"
        outside.mkdir()
        _write(vault / "a.md", "# A\n\nalpha zebracorn original text\n")
        _write(vault / "b.md", "# B\n\nbravo quokkaword text\n")
        _write(vault / "sub" / "c.md", "# C\n\ncharlie narwhalism text\n")

        r = _index(vault, db)
        results.append(_check("initial index succeeds", r.returncode == 0, r.stderr[-200:]))
        results.append(_check("initial index healthy", index_is_healthy(_report(db)), _report(db)))
        results.append(_check("a.md term searchable", bool(_matches(db, "zebracorn"))))

        # --- modification: old text must vanish, new text must appear
        _write(vault / "a.md", "# A\n\nalpha rewritten wombatize text\n\n## More\n\nsecond section here\n")
        r = _index(vault, db)
        results.append(_check("reindex after edit succeeds", r.returncode == 0, r.stderr[-200:]))
        results.append(_check("edited-out term no longer searchable", not _matches(db, "zebracorn"), _matches(db, "zebracorn")))
        results.append(_check("new term searchable", bool(_matches(db, "wombatize"))))
        results.append(_check("healthy after edit", index_is_healthy(_report(db)), _report(db)))

        # --- deletion: note leaves the vault → every trace must go
        b_ids = _chunk_ids(db, "b.md")
        (vault / "b.md").rename(outside / "b.md")
        r = _index(vault, db)
        results.append(_check("reindex after delete succeeds", r.returncode == 0, r.stderr[-200:]))
        results.append(_check("deleted note's term not searchable", not _matches(db, "quokkaword"), _matches(db, "quokkaword")))
        results.append(_check("deleted note's chunks/vec rows gone", _rows_left(db, b_ids) == (0, 0), _rows_left(db, b_ids)))
        results.append(_check("healthy after delete", index_is_healthy(_report(db)), _report(db)))
        results.append(_check("untouched note still searchable", bool(_matches(db, "narwhalism"))))

        # --- concurrency: a second writer must not run on stale state
        _write(vault / "sub" / "c.md", "# C\n\ncharlie changed lemmingfold text\n")
        blocker = sqlite3.connect(db, timeout=0)
        blocker.execute("BEGIN IMMEDIATE")  # hold the write lock like a running indexer
        try:
            r = _index(vault, db)
        finally:
            blocker.rollback()
            blocker.close()
        results.append(_check("indexer fails loudly while lock held", r.returncode != 0 and "locked" in r.stderr, r.returncode))
        results.append(_check("index untouched + healthy after failed run", index_is_healthy(_report(db)) and not _matches(db, "lemmingfold"), _report(db)))
        r = _index(vault, db)
        results.append(_check("indexer succeeds once lock released", r.returncode == 0 and bool(_matches(db, "lemmingfold")), r.stderr[-200:]))

        # --- the original race, replayed deterministically: delete_file_entries
        # reads c.md's ids, then another indexer commits a re-index of c.md,
        # then the deletes run with the now-stale ids.
        _write(vault / "sub" / "c.md", "# C\n\ncharlie raced axolotlium text\n")
        racer = _PauseAfterIdRead(connect(db), on_pause=lambda: _index(vault, db))
        delete_file_entries(racer, "sub/c.md")
        racer.conn.commit()
        racer.conn.close()
        results.append(_check("stale-id delete leaves no orphans", index_is_healthy(_report(db)), _report(db)))
        # Check the chunks table, not FTS: orphaned FTS rows would still match.
        results.append(_check("other run's fresh chunks survive stale delete", bool(_chunk_ids(db, "sub/c.md")), _chunk_ids(db, "sub/c.md")))
        r = _index(vault, db)  # files row was dropped by the delete → re-index restores c.md
        results.append(_check("re-index after race restores a clean state", r.returncode == 0 and index_is_healthy(_report(db)), _report(db)))

        # --- the checker itself must catch the original corruption shape
        conn = connect(db)
        (cid,) = conn.execute("SELECT id FROM chunks WHERE path = 'a.md' LIMIT 1").fetchone()
        conn.execute("DELETE FROM chunks WHERE id = ?", (cid,))  # chunk gone, vec+FTS left behind
        conn.commit()
        report = check_index(conn)
        conn.close()
        results.append(_check("check_index flags orphaned vec + FTS rows", not report["fts_integrity_ok"] and report["vec_orphans"] == 1, report))
        r = subprocess.run([sys.executable, str(INDEXER), "--db", str(db), "--check"], capture_output=True, text=True)
        results.append(_check("--check exits 1 on a broken index", r.returncode == 1, r.stdout.strip()))

    failed = results.count(False)
    if failed:
        print(f"\n{failed} failed")
        return 1
    print("\nall green")
    return 0


class _PauseAfterIdRead:
    """Connection proxy: runs `on_pause` right after the first chunk-id SELECT,
    reproducing a concurrent indexer committing between read and delete."""

    def __init__(self, conn: sqlite3.Connection, on_pause) -> None:
        self.conn, self._on_pause, self._paused = conn, on_pause, False

    def execute(self, sql: str, params=()):
        cur = self.conn.execute(sql, params)
        if not self._paused and sql.startswith("SELECT id FROM chunks"):
            self._paused = True
            rows = cur.fetchall()  # materialize before the other writer commits
            self._on_pause()
            return _Rows(rows)
        return cur


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def fetchall(self) -> list:
        return self._rows


def _chunk_ids(db: Path, path: str) -> list[int]:
    conn = connect(db)
    try:
        return [r[0] for r in conn.execute("SELECT id FROM chunks WHERE path = ?", (path,))]
    finally:
        conn.close()


def _rows_left(db: Path, ids: list[int]) -> tuple[int, int]:
    conn = connect(db)
    try:
        marks = ",".join("?" * len(ids))
        chunks = conn.execute(f"SELECT count(*) FROM chunks WHERE id IN ({marks})", ids).fetchone()[0]
        vec = conn.execute(f"SELECT count(*) FROM vec_chunks WHERE rowid IN ({marks})", ids).fetchone()[0]
        return chunks, vec
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
