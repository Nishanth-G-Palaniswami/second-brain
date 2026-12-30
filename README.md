# second-brain

[![tests](https://github.com/Nishanth-G-Palaniswami/second-brain/actions/workflows/test.yml/badge.svg)](https://github.com/Nishanth-G-Palaniswami/second-brain/actions/workflows/test.yml)

My personal AI second brain. I run this daily over my own Gmail, Slack, Calendar, and GitHub: drafting replies, surfacing meeting context, and maintaining a living knowledge vault on top of [Claude Code](https://docs.anthropic.com/en/docs/claude-code). Open-sourced as a starter kit so you can fork and run your own.

> Inspired by [coleam00/second-brain-starter](https://github.com/coleam00/second-brain-starter); rewritten and extended with sanitized versions of skills, integrations, hooks, and a heartbeat that I built and use myself.

## What's included

- **Skills** for Claude Code:
  - `create-second-brain-prd`: generates a personalized phased build plan from a requirements template (the canonical entry point: fill out the template, then run `/create-second-brain-prd`)
  - `morning-plan`: writes today's daily-log header from heartbeat snapshot, calendar, GitHub, and open drafts
  - `triage-inbox`: produces a Gmail + Slack triage list and writes draft replies to `drafts/active/` (advisor mode; never sends)
  - `slack-dm-digest`: analyzes a one-on-one DM history and updates `people/<slug>/`
  - `slack-channel-digest`: analyzes a channel and updates `channels/<slug>/` with an append-only decisions log
  - `vault-navigator`: folder-layout reference plus slug and wikilink conventions
  - `the-humanizer`: content reviewer that scores and rewrites drafts in your voice
  - `project-status`: cold-resume briefing for a tracked repo
- **Integrations** (Python CLI wrappers; the LLM never sees credentials):
  - Gmail (read + draft, never send)
  - Slack (read; channel, DM, attention)
  - Google Calendar (read)
  - GitHub (read; PRs, issues, repos requiring attention)
- **Heartbeat** that runs on a schedule, reasons over fresh signals, and writes drafts and notifications. It warns you when a source stops answering, and logs to `.claude/data/state/heartbeat.log`.
- **Daily reflection** that reviews yesterday's log, promotes decisions to memory and rolls the habit checklist over. Start it every 30 minutes: each run finishes the oldest unfinished day of the last three, and exits at once when there is none, so a sleeping laptop doesn't lose a day. It logs to `.claude/data/state/reflect.log`, without note text.
- **Memory search**: hybrid retrieval over the vault. SQLite FTS5 keyword search plus sqlite-vec embeddings (fastembed, ONNX, all-MiniLM-L6-v2), merged with Reciprocal Rank Fusion, with incremental mtime+sha reindexing and atomic full rebuilds. Measured with a repeatable eval (see [Retrieval evaluation](#retrieval-evaluation)).
- **Security layer**: deterministic guardrails plus output sanitization for adversarial vault content.

## Architecture

```mermaid
flowchart TB
    Hooks["Hooks (Claude Code lifecycle)<br/>SessionStart · PreCompact · SessionEnd"]
    Memory["Memory Layer: vault, source of truth<br/>SOUL.md · USER.md · MEMORY.md · daily/"]
    Integrations["Integrations (Python CLI; LLM never holds creds)<br/>Gmail · Slack · GitHub · Calendar"]
    Skills["Skills (.claude/skills/*)<br/>create-second-brain-prd · morning-plan · triage-inbox<br/>slack-dm-digest · slack-channel-digest · vault-navigator<br/>the-humanizer · project-status"]
    Heartbeat["Heartbeat (scheduled, every 30 min)<br/>gather signals, Claude reasons, drafts + notifications"]
    Search["Memory Search<br/>FTS5 + sqlite-vec + fastembed (local ONNX)<br/>incremental mtime+sha diff reindex"]

    Hooks <-->|loads / saves context| Memory
    Integrations -->|signals| Heartbeat
    Heartbeat -->|writes drafts + logs| Memory
    Memory -->|indexes| Search
    Search -.->|powers retrieval for| Skills
    Skills -->|reads + writes| Memory
```

The vault (the markdown files at `${SECOND_BRAIN_VAULT}`) is the source of truth. Everything else reads from or writes to it. Skills and the heartbeat are the active components; hooks and memory search are the substrate.

## Quick start

### 1. Clone

```bash
git clone https://github.com/Nishanth-G-Palaniswami/second-brain.git
cd second-brain
```

### 2. Set up your vault

Pick (or create) the directory that will hold your second-brain markdown files. The default fallback in the code is `~/second-brain-vault`. Set it explicitly via env var:

```bash
export SECOND_BRAIN_VAULT="$HOME/second-brain-vault"
export USER_TIMEZONE="America/New_York"   # or your zone
mkdir -p "$SECOND_BRAIN_VAULT"
```

Inside that vault, create starter scaffolds: `SOUL.md`, `USER.md`, `MEMORY.md`, `daily/`, `drafts/active/`, `drafts/sent/`. The PRD-generator skill helps you decide what goes in them.

### 3. Fill in `.env`

Copy `.env.example` to `.env` and add the API tokens you want enabled:

- Gmail: drop a Google OAuth desktop-app `gmail-credentials.json` into `.claude/data/creds/`
- GitHub: a personal access token with `repo` + `read:user`
- Slack: a user-level token (xoxp-...) with the scopes the integrations need
- Google Calendar: same OAuth flow as Gmail (separate credentials)

Each integration's enabled flag lives in `.claude/scripts/integrations/registry.py`.

### 4. Generate your PRD

Copy the blank template to your project root and fill it out:

```bash
cp .claude/skills/create-second-brain-prd/my-second-brain-requirements.md \
   ./my-second-brain-requirements.md
```

Then in Claude Code, run:

```
/create-second-brain-prd ./my-second-brain-requirements.md
```

Claude will read your requirements, load the architecture reference, research every tool and API in your stack via web search, and write a personalized 9-phase build plan to `.agent/plans/second-brain-prd.md`.

### 5. Build it

Follow the phases in your PRD. Each phase has dependencies, complexity estimate, and personalization notes based on your answers.

| Phase | What | Complexity |
|-------|------|------------|
| 1 | Memory Layer (SOUL.md, USER.md, MEMORY.md, daily logs) | Low |
| 2 | Hooks (SessionStart, PreCompact, SessionEnd) | Medium |
| 3 | Memory Search (hybrid keyword + semantic) | Medium |
| 4 | Integrations (your top 3 platforms) | Medium each |
| 5 | Skills (vault structure + custom skills) | Low-Medium |
| 6 | Proactive Systems (heartbeat + daily reflection) | High |
| 7 | Chat Interface (Slack/Discord bot) | High |
| 8 | Security Hardening (sanitization, guardrails) | Medium |
| 9 | Deployment (local scheduler or VPS) | Medium |

## Proactivity levels

Pick one in the requirements template; the choice shapes every skill:

| Level | What it does |
|-------|--------------|
| **Observer** | Notifications only. Never takes action. |
| **Advisor** | Drafts emails/messages for your review. Tracks habits with suggestions. |
| **Assistant** | Auto-organizes files, auto-logs decisions. Asks for anything external. |
| **Partner** | Sends low-risk messages, completes routine tasks. Asks only for irreversible actions. |

The skills in this repo default to **Advisor** mode: they read, draft, and file, but never send or post.

## Retrieval evaluation

`.claude/scripts/rag/eval_retrieval.py` scores keyword-only, vector-only, weighted hybrid and RRF hybrid against a question set whose answer keys were checked against the notes. It reports hit@1, hit@5, MRR@5, results from notes outside the answer key, and per-query latency. Try it on the bundled synthetic vault:

```
python .claude/scripts/rag/memory_index.py --vault samples/eval-vault --db sample.db
python .claude/scripts/rag/eval_retrieval.py --questions samples/eval-vault/questions.json --db sample.db
```

The sample is 11 notes, so every method scores near the top. It shows the harness, not retrieval quality.

On my own vault (about 760 notes, 6.2k chunks), with 30 dev questions plus a 15-question holdout written separately and never used for tuning:

| Method | Dev hit@5 | Dev MRR@5 | Holdout hit@5 | Holdout MRR@5 |
|---|---|---|---|---|
| Keyword only | 80.0% | 0.753 | 86.7% | 0.789 |
| Vector only | 66.7% | 0.567 | 86.7% | 0.633 |
| Weighted hybrid (0.7 / 0.3) | 73.3% | 0.624 | 86.7% | 0.694 |
| **RRF hybrid (default)** | **83.3%** | **0.671** | **93.3%** | **0.699** |

Before the comparison meant anything, the eval caught three bugs: keyword search ANDed every word of the question (it returned nothing for 28 of 30 questions, so "hybrid" was really vector-only), concurrent re-indexes could leave orphaned rows searchable, and `--path-prefix` filtered after the top-k cut. Each fix has a regression test in `tests/`. The RRF gain is real but modest (5 answers gained, 1 lost across 45 questions), so `--fusion weighted` is kept as an option.

## Why build your own

A general-purpose personal AI agent that has read-access to your private data, can take outbound actions, and ingests untrusted content (emails, web pages, scraped docs) is one prompt-injection away from real exfiltration. Building your own doesn't make the threat go away, but it shifts the trade-offs in your favor:

- **You wrote every line.** No marketplace, no third-party skill registry, no plugin you didn't review. Skills live in this repo.
- **Credentials stay in Python wrappers, not in the LLM context.** The agent runs `query.py gmail triage`; it never holds the OAuth token.
- **Read-only by default.** Sending is never a side effect of the agent's normal operation: outbound calls are blocked by deterministic guardrails (`.claude/scripts/security/guardrails.py`), which reject any Gmail-send call, SDK dot-form or REST slash-form, including URL-encoded variants, before it runs. Drafting a reply and actually sending it are two separate, manual steps.
- **Drafts before sends.** Anything outbound lands in `drafts/active/` for your review.
- **The scheduled agents run on an allowlist.** The heartbeat and daily reflection can read this project and the vault, write notes and drafts in the vault, and run memory search. Every other tool call is refused, and so is any call the guard fails on (see `.claude/scripts/security/scheduled.py`).
- **Interactive sessions use a blocklist.** `.claude/scripts/security/guardrails.py` refuses known ways to send, post, pay, delete, deploy or read secrets, in Bash and PowerShell. It can't recognize every possible command, so keep Claude Code's permission prompts on. You need to call it from your own `PreToolUse` hook, because the hooks template isn't in this repo yet.
- **Local memory.** Vault, search index, and embeddings all live on your disk. No vendor sees your second brain.

This is the security posture you'd want from any agent that touches your real data. The benefit of building it yourself is that those properties stay in your repo, not in someone else's release notes.

## Roadmap

Things in my personal copy that haven't shipped here yet, coming in v2:

- A pluggable hooks template (the live one loads my real vault, hence excluded from v1)
- Slack/Discord chat adapter for two-way conversation
- Windows scheduler / cron / launchd installer scripts for the heartbeat
- Voice-matched humanizer utilities (`batch_humanize.py`, `merge_humanized.py`, etc.)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Short version: PRs welcome, but no real names, paths, or vault content in the diff.

## License

MIT, see [LICENSE](LICENSE).
