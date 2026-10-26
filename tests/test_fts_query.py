"""Regression: keyword-query tokenizer (`memory_search.fts_query` / `fts_search`).

Two bugs this locks down:
- The raw question went straight to FTS5 MATCH, which ANDs every term, so
  natural-language questions matched nothing.
- Splitting on apostrophes turned contractions into junk one-letter tokens:
  "isn't" → "isn" + "t", "what's" → "what" + "s". Those OR-matched almost
  every chunk.
Also checks that real single-letter terms ("R", "C", "k") survive, and that
hostile punctuation can't raise an FTS5 syntax error — against a real FTS5
table with the same tokenizer as the index (`porter unicode61`).

Run:
    .venv\\Scripts\\python.exe tests\\test_fts_query.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / ".claude" / "scripts" / "rag"))

from memory_search import fts_query, fts_search  # noqa: E402

# query → exact expected FTS5 MATCH string
QUERY_CASES: list[tuple[str, str]] = [
    ("How should the assistant behave when it isn't sure?", '"assistant" OR "behave" OR "sure"'),
    ("What's the heartbeat refresh?", '"heartbeat" OR "refresh"'),
    ("Alice's resume", '"alice" OR "resume"'),
    ("Alice’s resume", '"alice" OR "resume"'),  # curly apostrophe
    ("I'm sure we've said you'd I'll they're", '"sure" OR "said"'),
    ("don't can't won't doesn't ain't", ""),
    ("needn't worry", '"need" OR "worry"'),
    ("Patrick O'Brien", '"patrick" OR "o\'brien"'),
    ("students' notes", '"students" OR "notes"'),
    ("R pipeline build", '"r" OR "pipeline" OR "build"'),
    ("C compiler", '"c" OR "compiler"'),
    ("top k results", '"top" OR "k" OR "results"'),
    ("a I", ""),
    ("heartbeat Heartbeat HEARTBEAT", '"heartbeat"'),
    ("what is the", ""),
]

CORPUS: dict[int, str] = {
    1: "The heartbeat runs every 30 minutes.",
    2: "Rscript builds the R pipeline for the survey panel.",
    3: "Patrick O'Brien reviewed the deck.",
    4: "It isn't what it's said to be; that's all.",
}

# query → rowids that must match / must not match
MATCH_CASES: list[tuple[str, set[int], set[int]]] = [
    ("isn't it what's said?", {4}, {1, 2, 3}),  # "said" only; no t/s fragments
    ("R pipeline", {2}, {1, 3, 4}),
    ("O'Brien", {3}, {1, 2, 4}),
    ("heartbeats", {1}, {2, 3, 4}),  # porter stemming still applies inside quotes
]

HOSTILE = [
    'what\'s "the" (heartbeat) AND OR NOT * -- refresh?',
    'NEAR(a b) ^col: x"y',
    "'''",
    "",
]


def _fts_db() -> sqlite3.Connection:
    # Same shape as db.py: fts_search filters through chunks.path (default
    # drafts/expired/ exclusion), so the chunks table must exist too.
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE chunks (id INTEGER PRIMARY KEY, path TEXT NOT NULL, text TEXT NOT NULL)")
    conn.executemany("INSERT INTO chunks(id, path, text) VALUES(?, ?, ?)", [(i, f"n{i}.md", t) for i, t in CORPUS.items()])
    conn.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(text, content='chunks', content_rowid='id', tokenize='porter unicode61')")
    conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    return conn


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # cp1252 console mangles the curly-apostrophe case
    failed = 0
    for query, expected in QUERY_CASES:
        got = fts_query(query)
        ok = got == expected
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  query  {query!r:58} -> {got!r}" + ("" if ok else f" (want {expected!r})"))

    conn = _fts_db()
    for query, must, must_not in MATCH_CASES:
        got = set(fts_search(conn, query, 10))
        ok = must <= got and not (must_not & got)
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  match  {query!r:58} -> rows {sorted(got)}")

    for query in HOSTILE:
        try:
            fts_search(conn, query, 10)
            ok, note = True, "no error"
        except sqlite3.OperationalError as exc:
            ok, note = False, str(exc)
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  safe   {query!r:58} -> {note}")

    if failed:
        print(f"\n{failed} failed")
        return 1
    print("\nall green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
