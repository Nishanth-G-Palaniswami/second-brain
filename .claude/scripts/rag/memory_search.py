"""Hybrid retrieval CLI: vector KNN + FTS5 BM25, merged by Reciprocal Rank Fusion.

`--fusion weighted` restores the old 0.7 vector / 0.3 BM25 min-max blend. RRF
is the default because it beat weighted on a 30-question dev set and a separate
15-question holdout over a real vault (eval_retrieval.py; numbers in the README).

Usage:
  python memory_search.py "query text"
  python memory_search.py "query" --path-prefix drafts/sent
  python memory_search.py "query" --k 10 --json
  python memory_search.py "query" --fusion weighted

Exclusion: `drafts/expired/` is excluded from results by default. To include it,
pass `--path-prefix drafts/expired` (explicit opt-in).
"""
from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from dataclasses import dataclass, asdict
from pathlib import Path

from db import DB_PATH, EMBED_DIM, connect, init_schema
from embeddings import embed_query

DEFAULT_EXCLUDE_PREFIX = "drafts/expired/"
VEC_WEIGHT = 0.7
FTS_WEIGHT = 0.3
CANDIDATE_MULTIPLIER = 3
FUSIONS = ("weighted", "rrf")
RRF_K = 60  # standard constant from Cormack et al. 2009 — deliberately not tuned

# Generic English function words dropped from keyword queries (question words,
# articles, pronouns, auxiliaries, prepositions). General-purpose list — not
# tuned to any eval set.
STOPWORDS = frozenset(
    """
    a an the and or but if then so than that this these those there here
    what which who whom whose when where why how
    is am are was were be been being do does did done doing have has had having
    can could will would shall should may might must
    i me my mine we us our you your he him his she her it its they them their
    of in on at to for from by with about into onto over under as up out off
    not no any all some each every just only also very too
    """.split()
)
# Contraction suffixes folded back to their base word: 's (is/has/possessive),
# 're, 've, 'll, 'd, 'm. "n't" is handled separately; these bases differ from
# the word before "n't" ("can't" → "ca", "won't" → "wo").
_CONTRACTION_TAILS = frozenset({"s", "re", "ve", "ll", "d", "m"})
_NEGATION_BASES = {"ca": "can", "wo": "will", "sha": "shall", "ai": "is"}  # "ain't" ≠ AI


@dataclass
class Hit:
    score: float
    vec_score: float
    fts_score: float
    path: str
    chunk_idx: int
    heading: str
    snippet: str

    def to_json(self) -> dict:
        return asdict(self)


def encode_query(vec: list[float]) -> bytes:
    return struct.pack(f"{EMBED_DIM}f", *vec)


def _normalize(scores: dict[int, float]) -> dict[int, float]:
    if not scores:
        return {}
    vals = list(scores.values())
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        return {k: 1.0 for k in scores}
    return {k: (v - lo) / (hi - lo) for k, v in scores.items()}


def _path_filter(path_prefix: str | None, column: str = "path") -> tuple[str, tuple[int, str]]:
    """SQL condition on `chunks.path` (+ params) applied *inside* each retriever.

    Filtering after the top-N candidate pool was taken meant a prefix covering
    a small slice of the vault (drafts/sent is ~7 of 6k chunks) almost never
    returned anything. None = default exclusion of drafts/expired/.
    """
    if path_prefix is None:
        return f"substr({column}, 1, ?) != ?", (len(DEFAULT_EXCLUDE_PREFIX), DEFAULT_EXCLUDE_PREFIX)
    return f"substr({column}, 1, ?) = ?", (len(path_prefix), path_prefix)


def vector_search(conn, qvec: list[float], k: int, path_prefix: str | None = None) -> dict[int, float]:
    cond, params = _path_filter(path_prefix)
    rows = conn.execute(
        f"""
        SELECT rowid, distance
        FROM vec_chunks
        WHERE embedding MATCH ?
          AND k = ?
          AND rowid IN (SELECT id FROM chunks WHERE {cond})
        ORDER BY distance
        """,
        (encode_query(qvec), k, *params),
    ).fetchall()
    # smaller distance = better → convert to similarity so higher = better
    return {rid: -dist for rid, dist in rows}


def _fold_contraction(token: str) -> str:
    """"isn't" → "is", "what's"/"alice's" → "what"/"alice", "we've" → "we".

    Splitting on the apostrophe instead leaves fragments ("isn" + "t") that
    match junk. Folded bases go through the stopword filter like any word.
    Other inner apostrophes ("o'brien") are left whole — quoted, FTS5 matches
    them as the phrase "o brien", which is how unicode61 indexed the text.
    """
    if token.endswith("n't"):
        base = token[:-3]
        return _NEGATION_BASES.get(base, base)
    head, sep, tail = token.rpartition("'")
    if sep and tail in _CONTRACTION_TAILS:
        return head
    return token


def fts_query(query: str) -> str:
    """Natural-language query → FTS5 OR-query of quoted content words.

    A raw query ANDs every term, so whole questions matched nothing. OR lets
    bm25 rank by how many / how rare the matched terms are. Tokens are runs of
    \\w with optional inner apostrophes and contain no double quotes, so
    quoting each one means user punctuation can never produce an FTS syntax
    error. Single letters are kept unless they're stopwords: "R", "C", "k"
    are real technical terms in this vault.
    """
    raw = re.findall(r"\w+(?:'\w+)*", query.lower().replace("’", "'"))
    tokens = [t for t in map(_fold_contraction, raw) if t and t not in STOPWORDS]
    return " OR ".join(f'"{t}"' for t in dict.fromkeys(tokens))


def fts_search(conn, query: str, k: int, path_prefix: str | None = None) -> dict[int, float]:
    match = fts_query(query)
    if not match:
        return {}
    cond, params = _path_filter(path_prefix, column="c.path")
    # FTS5 `rank` is more-negative-is-better (bm25 convention); flip sign.
    # Filter via JOIN, not `rowid IN (subquery)`: same rows and ranks, but the
    # IN form pushed the planner into a temp-B-tree sort — ~1.8 s vs ~3 ms.
    rows = conn.execute(
        f"""
        SELECT f.rowid, f.rank
        FROM chunks_fts f
        JOIN chunks c ON c.id = f.rowid
        WHERE chunks_fts MATCH ?
          AND {cond}
        ORDER BY f.rank
        LIMIT ?
        """,
        (match, *params, k),
    ).fetchall()
    return {rid: -rank for rid, rank in rows}


def fetch_chunk(conn, chunk_id: int) -> tuple[str, int, str, str] | None:
    row = conn.execute(
        "SELECT path, chunk_idx, heading, text FROM chunks WHERE id = ?",
        (chunk_id,),
    ).fetchone()
    return row


def snippet(text: str, max_len: int = 240) -> str:
    text = " ".join(text.split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _rrf(*rankings: dict[int, float]) -> dict[int, float]:
    """Reciprocal Rank Fusion: sum of 1/(RRF_K + rank) over each retriever's list.

    Uses ranks only, so a keyword-only hit can outrank weak vector matches —
    under weighted min-max fusion it caps at FTS_WEIGHT.
    """
    fused: dict[int, float] = {}
    for scores in rankings:
        for rank, cid in enumerate(sorted(scores, key=scores.__getitem__, reverse=True), 1):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank)
    return fused


def search(
    conn,
    query: str,
    k: int,
    path_prefix: str | None,
    fusion: str = "rrf",
) -> list[Hit]:
    if fusion not in FUSIONS:
        raise ValueError(f"unknown fusion {fusion!r}; expected one of {FUSIONS}")
    candidate_k = max(k * CANDIDATE_MULTIPLIER, 20)
    qvec = embed_query(query)
    vec_raw = vector_search(conn, qvec, candidate_k, path_prefix)
    fts_raw = fts_search(conn, query, candidate_k, path_prefix)

    vec_norm = _normalize(vec_raw)
    fts_norm = _normalize(fts_raw)
    rrf = _rrf(vec_raw, fts_raw) if fusion == "rrf" else {}

    all_ids = set(vec_norm) | set(fts_norm)
    scored: list[Hit] = []
    for cid in all_ids:
        row = fetch_chunk(conn, cid)
        if row is None:
            continue
        path, chunk_idx, heading, text = row
        v = vec_norm.get(cid, 0.0)
        f = fts_norm.get(cid, 0.0)
        combined = rrf[cid] if fusion == "rrf" else VEC_WEIGHT * v + FTS_WEIGHT * f
        scored.append(
            Hit(
                score=combined,
                vec_score=v,
                fts_score=f,
                path=path,
                chunk_idx=chunk_idx,
                heading=heading or "",
                snippet=snippet(text),
            )
        )

    scored.sort(key=lambda h: h.score, reverse=True)
    return scored[:k]


def format_text(hits: list[Hit]) -> str:
    if not hits:
        return "(no matches)"
    lines: list[str] = []
    for i, h in enumerate(hits, 1):
        loc = f"{h.path}#{h.chunk_idx}"
        head = f" — {h.heading}" if h.heading else ""
        lines.append(
            f"{i:>2}. [{h.score:.3f} v={h.vec_score:.2f} f={h.fts_score:.2f}] {loc}{head}\n    {h.snippet}"
        )
    return "\n".join(lines)


def main() -> int:
    # Windows default stdout is cp1252 — vault content contains em-dashes/arrows.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("query", help="natural-language query")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--path-prefix", help="restrict to paths starting with this prefix (e.g. drafts/sent)")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--json", action="store_true", help="emit JSON instead of text")
    ap.add_argument("--fusion", choices=FUSIONS, default="rrf", help="how vector + keyword rankings combine")
    args = ap.parse_args()

    if not args.db.exists():
        sys.stderr.write(f"index not found: {args.db}\nRun memory_index.py --full first.\n")
        return 2

    conn = connect(args.db)
    init_schema(conn)

    hits = search(conn, args.query, args.k, args.path_prefix, args.fusion)
    conn.close()

    if args.json:
        print(json.dumps([h.to_json() for h in hits], indent=2))
    else:
        print(format_text(hits))
    return 0


if __name__ == "__main__":
    sys.exit(main())
