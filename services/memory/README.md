# Shared agent memory (MX DEV and the estate's other agents)

The [`moprox dev`](../sessions/) session and the estate's other agents share **one** memory dir
(`~/projects/moprox-memory/`), so one does not have to be told what another built. It was designed
for three parallel dev sessions (`one`/`two`/`three`), consolidated into the single `dev` on
2026-12-10; their ids remain as provenance on older facts. The design follows current
(2026) agent-memory practice — OS-style tiering, a scoped blackboard, background reconciliation, and
provenance — adapted to Claude Code's file memory and kept deliberately simple (no vector DB, no
external service, no per-write LLM pass).

## How it works
- **Agents write fact files normally + a journal line** (see [`PROTOCOL.md`](./PROTOCOL.md)). Fact
  files rarely collide (one slug each); the always-loaded `MEMORY.md` index is *not* hand-edited.
- **`reconcile.py`** (timer, every 10 min, deterministic, no tokens) rebuilds `MEMORY.md`
  authoritatively from the fact files — which also **recovers from any index write-race** — and does
  the housekeeping: provenance-preserving merge, supersession, TTL expiry → `archive/`, conflict
  detection → `CONFLICTS.md`, and a `CHANGES.md` activity feed.
- **`steward.sh`** (timer, daily, bounded `claude -p`, self-skips when idle) does the *semantic* work
  the script can't: merge flagged conflicts, roll up related facts, demote stale, write `DIGEST.md`.
  What needs someone else's action it files on the issue board, to the planner queue only
  (`by=steward`, at most two per pass, after checking open and recently closed issues; `mcp.json`).

## The four design choices worth knowing (from the 2026 best-practice review)
1. **Bound the HOT set, not total memory.** `MEMORY.md` is the index of the `high` tier and nothing
   else, its fact rows capped at `MEMORY_BUDGET` (16000 B). The budget counts the rows exactly as
   written (UTF-8 bytes, newline included). The index's own structure (heading, comment, scope
   headers, footers; 322 B on 2026-12-31) is outside it, so the file is a few hundred bytes larger
   than the figure in the summary line. `high` means "every agent sees this at session start",
   so the tier is indexed whole, cheapest row first (name as tie-break), with no incumbency and no
   recency. The budget is a ceiling above the tier, not a ranking among its facts. If the tier ever
   exceeds it, the most expensive rows are left out, the summary line names them
   (`N high dropped: a, b`) and every run logs one **err** naming them until someone curates:
   demote a fact out of `high` or shorten a description. Do not just raise `MEMORY_BUDGET`.
   `normal` and `low` facts are never indexed, whatever room is left: one footer line counts them,
   the files stay in the directory (grep by name or topic) and new ones reach agents through
   `CHANGES.md`. Total memory grows freely. To put a fact in front of every session, set it `high`.
2. **Stable hot set, not just small.** The index is ordered alpha within scope, and membership
   depends only on the facts' own `salience:` and description length, never on a previous run or a
   file's mtime, so it changes only when someone curates. That protects prompt-caching and
   attention. We optimise for *quiet diffs*, not just size.
3. **Provenance never collapses.** `agents:` lists only grow; merges keep every origin. The index
   shows who learned each fact (`①②③` for the former dev trio, `ⓓ` for dev).
4. **Reconcile in the background, never silently delete.** Conflicts are flagged for the steward, not
   auto-resolved; superseded/expired facts are *archived*, not deleted. (The field's trend — e.g.
   Mem0 v3 dropping its per-write LLM pass — is away from silent rewrites; this matches it.)

## Files (in the memory dir, not this repo)
`*.md` facts · `MEMORY.md` (built index) · `journals/<id>.jsonl` (append-only, per agent) ·
`CHANGES.md` (active-read feed) · `CONFLICTS.md` (steward queue) · `DIGEST.md` (periodic summary) ·
`archive/` (superseded/expired, kept).

## Scope & semantic recall
Facts are scoped `global` or `project:<name>`; the single shared index sections by scope so every
session sees the same headlines while details stay cold. For meaning-based recall of cold/archived
facts, point the `email-search` engine (Tantivy + MiniLM) at the memory dir — same infra, no new
dependency (future enhancement).

## Install (on claude-dev, as root)
```bash
cp services/memory/systemd/agent-memory-*.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now agent-memory-reconcile.timer agent-memory-steward.timer
```
Test deterministically without touching the live store: `MEMORY_DIR=/tmp/copy reconcile.py --dry-run`.
