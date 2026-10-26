"""Retrieval eval: keyword vs vector vs hybrid against a fixed question set.

Each question in eval_questions.json lists the vault notes that answer it
(ground truth, built by grepping the vault — not by running these retrievers).
Every method is scored on what memory_search.py would actually return at
--k 5: same candidate pool, same drafts/expired/ exclusion. A question is a
hit when any of the top-k chunks comes from a relevant note.

Usage:
  python eval_retrieval.py
  python eval_retrieval.py --questions other.json --k 5
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from db import DB_PATH, connect, init_schema
from embeddings import embed_query
from memory_search import (
    CANDIDATE_MULTIPLIER,
    DEFAULT_EXCLUDE_PREFIX,
    fts_search,
    search,
    vector_search,
)

QUESTIONS_PATH = Path(__file__).with_name("eval_questions.json")
METHODS = ("keyword", "vector", "weighted", "rrf")  # the two hybrid fusions, named explicitly


@dataclass
class Question:
    id: str
    style: str
    question: str
    relevant: set[str]


def load_questions(path: Path) -> list[Question]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [Question(q["id"], q["style"], q["question"], set(q["relevant"])) for q in raw]


def check_ground_truth(conn, questions: list[Question]) -> None:
    """Fail loudly if an answer-key note is not in the index (moved, renamed, or unindexed)."""
    indexed = {row[0] for row in conn.execute("SELECT DISTINCT path FROM chunks")}
    missing = [(q.id, p) for q in questions for p in sorted(q.relevant) if p not in indexed]
    if missing:
        lines = "\n".join(f"  {qid}: {p}" for qid, p in missing)
        raise SystemExit(f"answer-key notes not found in the index:\n{lines}")


def ranked_paths(conn, scores: dict[int, float], k: int) -> list[str]:
    """Order one retriever's raw scores into result paths, applying search()'s default exclusion."""
    paths: list[str] = []
    for cid in sorted(scores, key=scores.__getitem__, reverse=True):
        row = conn.execute("SELECT path FROM chunks WHERE id = ?", (cid,)).fetchone()
        if row is None:
            continue  # stale index rowid with no chunk — search() skips these too
        (path,) = row
        if path.startswith(DEFAULT_EXCLUDE_PREFIX):
            continue
        paths.append(path)
        if len(paths) == k:
            break
    return paths


def run_methods(conn, query: str, k: int) -> dict[str, tuple[list[str], float]]:
    """Each method's top-k paths plus its wall time in ms (query embedding included)."""
    candidate_k = max(k * CANDIDATE_MULTIPLIER, 20)  # same pool search() uses
    runners: dict[str, Callable[[], list[str]]] = {
        "keyword": lambda: ranked_paths(conn, fts_search(conn, query, candidate_k), k),
        "vector": lambda: ranked_paths(conn, vector_search(conn, embed_query(query), candidate_k), k),
        "weighted": lambda: [h.path for h in search(conn, query, k, None, fusion="weighted")],
        "rrf": lambda: [h.path for h in search(conn, query, k, None, fusion="rrf")],
    }
    out: dict[str, tuple[list[str], float]] = {}
    for m in METHODS:
        t0 = time.perf_counter()
        paths = runners[m]()
        out[m] = (paths, (time.perf_counter() - t0) * 1000)
    return out


def p95(values: list[float]) -> float:
    return statistics.quantiles(values, n=20)[-1] if len(values) > 1 else values[0]


def first_hit_rank(paths: list[str], relevant: set[str]) -> int | None:
    for i, p in enumerate(paths, 1):
        if p in relevant:
            return i
    return None


def main() -> int:
    # Windows default stdout is cp1252 — vault paths/questions may contain non-ASCII.
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", type=Path, default=QUESTIONS_PATH)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--db", type=Path, default=DB_PATH)
    args = ap.parse_args()

    if not args.db.exists():
        sys.stderr.write(f"index not found: {args.db}\nRun memory_index.py --full first.\n")
        return 2

    questions = load_questions(args.questions)
    conn = connect(args.db)
    init_schema(conn)
    check_ground_truth(conn, questions)

    embed_query("warm-up")  # first call loads the ONNX model; keep it out of latency

    # ranks[method][qid] = rank of first relevant result within top-k, or None
    ranks: dict[str, dict[str, int | None]] = {m: {} for m in METHODS}
    empty: dict[str, int] = {m: 0 for m in METHODS}
    returned: dict[str, int] = {m: 0 for m in METHODS}
    nonrel: dict[str, int] = {m: 0 for m in METHODS}
    latency: dict[str, list[float]] = {m: [] for m in METHODS}
    for q in questions:
        results = run_methods(conn, q.question, args.k)
        for m in METHODS:
            paths, ms = results[m]
            ranks[m][q.id] = first_hit_rank(paths, q.relevant)
            returned[m] += len(paths)
            nonrel[m] += sum(p not in q.relevant for p in paths)
            latency[m].append(ms)
            if not paths:
                empty[m] += 1
    conn.close()

    n = len(questions)
    styles = sorted({q.style for q in questions})
    by_style = {s: [q for q in questions if q.style == s] for s in styles}

    print(f"Retrieval eval — {n} questions, top-{args.k} chunks, index {args.db.name}\n")
    header = f"{'method':<8} {'hit@1':>7} {'hit@' + str(args.k):>7} {'MRR@' + str(args.k):>7}"
    header += "".join(f" {s + ' hit@' + str(args.k):>16}" for s in styles)
    header += f" {'non-rel/returned':>17} {'no results':>11} {'p50 ms':>7} {'p95 ms':>7}"
    print(header)
    for m in METHODS:
        r = ranks[m]
        hit1 = sum(1 for q in questions if r[q.id] == 1)
        hitk = sum(1 for q in questions if r[q.id] is not None)
        mrr = sum(1 / r[q.id] for q in questions if r[q.id] is not None) / n
        row = f"{m:<8} {hit1 / n:>7.1%} {hitk / n:>7.1%} {mrr:>7.3f}"
        for s in styles:
            group = by_style[s]
            sh = sum(1 for q in group if r[q.id] is not None)
            row += f" {f'{sh}/{len(group)}':>16}"
        row += f" {f'{nonrel[m]}/{returned[m]}':>17} {empty[m]:>11}"
        row += f" {statistics.median(latency[m]):>7.1f} {p95(latency[m]):>7.1f}"
        print(row)
    print(
        "\nnon-rel = top-k results from notes outside the answer key — an upper bound on"
        "\nirrelevant results (a key can miss a note that also answers)."
    )

    print("\nPer question (rank of first relevant result, '-' = miss):")
    print(f"{'id':<5} {'style':<11} " + " ".join(f"{m:>7}" for m in METHODS) + "  question")
    for q in questions:
        cells = " ".join(f"{(ranks[m][q.id] or '-')!s:>7}" for m in METHODS)
        print(f"{q.id:<5} {q.style:<11} {cells}  {q.question}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
