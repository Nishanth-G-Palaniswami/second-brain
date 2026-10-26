"""SQLite schema + connection helper for the hybrid RAG index.

One DB at `.claude/data/memory.db` with:
  - `files(path, mtime, sha, indexed_at)`           — source-file bookkeeping for incremental re-index
  - `chunks(id, path, chunk_idx, heading, text, tokens)` — chunk storage
  - `vec_chunks(rowid, embedding float[384])`       — sqlite-vec virtual table (vec0)
  - `chunks_fts(text, content='chunks', content_rowid='id')` — FTS5 external-content index

`vec_chunks.rowid` and `chunks_fts.rowid` are both aligned to `chunks.id` so we can JOIN.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlite_vec

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DB_PATH = PROJECT_ROOT / ".claude" / "data" / "memory.db"
EMBED_DIM = 384  # all-MiniLM-L6-v2


def connect(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


# One statement per entry: run via execute() so they can sit inside an open
# transaction. executescript() would COMMIT first, which breaks reset_index.
SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS files (
        path       TEXT PRIMARY KEY,
        mtime      REAL NOT NULL,
        sha        TEXT NOT NULL,
        indexed_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chunks (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        path       TEXT NOT NULL,
        chunk_idx  INTEGER NOT NULL,
        heading    TEXT,
        text       TEXT NOT NULL,
        tokens     INTEGER NOT NULL,
        UNIQUE(path, chunk_idx)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path)",
    f"""
    CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
        embedding float[{EMBED_DIM}]
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
        text,
        content='chunks',
        content_rowid='id',
        tokenize='porter unicode61'
    )
    """,
)
# Drop order: the external-content FTS table and vec table before `chunks`.
INDEX_TABLES = ("chunks_fts", "vec_chunks", "chunks", "files")


def _create_schema(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA:
        conn.execute(stmt)


def init_schema(conn: sqlite3.Connection) -> None:
    _create_schema(conn)
    conn.commit()


def reset_index(conn: sqlite3.Connection) -> None:
    """Empty the index for a full rebuild by dropping + recreating its tables.

    Must run inside the caller's open write transaction (memory_index.py holds
    BEGIN IMMEDIATE), so the reset and the rebuild commit together: an
    interrupted rebuild rolls back to the previous index, and open readers keep
    their snapshot until the commit. Replaces deleting the DB file, which
    (a) failed on Windows (WinError 32) whenever any reader had the file open,
    and (b) destroyed the old index before rebuilding, so a killed --full (the
    heartbeat's 600 s timeout) left an empty index. Leftover -wal/-shm files
    were not the corruption risk they look like: SQLite discards a WAL when the
    database file it pairs with is empty. Recreating (not just emptying) also
    picks up schema changes such as a new EMBED_DIM.
    """
    if not conn.in_transaction:
        raise RuntimeError("reset_index requires an open write transaction (BEGIN IMMEDIATE)")
    for table in INDEX_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    _create_schema(conn)


def delete_file_entries(conn: sqlite3.Connection, path: str) -> None:
    """Remove all chunks/embeddings/FTS rows for a file before re-indexing it.

    Chunks are deleted by the same id list as their vec/FTS rows, never by
    path: deleting by path with a stale id list (a concurrent indexer committed
    new chunks in between) removed the new chunks while their vec/FTS rows
    stayed searchable as orphans. Callers must hold the write lock
    (memory_index.py opens with BEGIN IMMEDIATE) so the id list can't go stale.
    """
    rows = conn.execute("SELECT id FROM chunks WHERE path = ?", (path,)).fetchall()
    if rows:
        ids = [r[0] for r in rows]
        placeholders = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM vec_chunks WHERE rowid IN ({placeholders})", ids)
        # External-content FTS5 reads the old text from `chunks` to un-index it,
        # so this must run before the chunk rows go.
        conn.execute(f"DELETE FROM chunks_fts WHERE rowid IN ({placeholders})", ids)
        conn.execute(f"DELETE FROM chunks WHERE id IN ({placeholders})", ids)
    conn.execute("DELETE FROM files WHERE path = ?", (path,))


def check_index(conn: sqlite3.Connection) -> dict[str, int | bool]:
    """Consistency of chunks vs the vec and FTS indexes. All-zero / True = healthy."""
    try:
        # rank=1: also compare the index against the external content table.
        conn.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES('integrity-check', 1)")
        fts_ok = True
    except sqlite3.DatabaseError:
        fts_ok = False
    return {
        "fts_integrity_ok": fts_ok,
        "vec_orphans": conn.execute(
            "SELECT count(*) FROM vec_chunks WHERE rowid NOT IN (SELECT id FROM chunks)"
        ).fetchone()[0],
        "chunks_missing_vec": conn.execute(
            "SELECT count(*) FROM chunks WHERE id NOT IN (SELECT rowid FROM vec_chunks)"
        ).fetchone()[0],
    }


def index_is_healthy(report: dict[str, int | bool]) -> bool:
    return bool(report["fts_integrity_ok"]) and not report["vec_orphans"] and not report["chunks_missing_vec"]


def delete_missing_files(conn: sqlite3.Connection, current_paths: set[str]) -> list[str]:
    """Drop index entries for files that no longer exist on disk. Returns removed paths."""
    tracked = {r[0] for r in conn.execute("SELECT path FROM files").fetchall()}
    gone = sorted(tracked - current_paths)
    for p in gone:
        delete_file_entries(conn, p)
    return gone
