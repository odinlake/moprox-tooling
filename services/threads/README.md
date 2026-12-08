# Conversation-thread archive + search

Every Claude Code session's transcript, kept durably and made searchable on demand — so when you
realise weeks later that you need something discussed in an old thread, an agent can find it. This is
**separate from the agent memory** ([`../memory/`](../memory/)): nothing here is ever loaded into a
session's startup context. It's a cold archive you query explicitly.

## Why it's needed
Claude Code stores transcripts as JSONL under `~/.claude/projects/<proj>/<session>.jsonl` but **prunes
them after `cleanupPeriodDays` (default 30)**. So "something I need later" is gone in a month unless we
copy it out. `archive.py` (hourly timer) flattens each session to a readable `.md` (user/assistant
turns + a one-line trace of tool actions — no thinking, no tool-output noise) in a durable dir.

## Privacy
Transcripts contain everything discussed, including secrets. The archive is **local only**
(`~/.local/share/moprox/threads/`, outside any git repo) — it is NEVER committed or pushed. Only the
code lives in this repo.

## Search
```bash
thread-search "halifax floor"             # AND of all terms, ranked by hits, with snippets + path
thread-search --since 2026-05-01 "totolo embeddings"
thread-search -n 5 "sudo ask rule"
```
Prints `title · date · project · #hits · path`; then `Read` the path for the full thread. Agents run
this via Bash when you ask "didn't we discuss X?". Keyword (ripgrep) for now — fast, no dependencies;
for semantic recall the `email-search` engine (Tantivy + MiniLM) can later index this same dir.

## Topics: "did we discuss this?" before you know the words
```bash
topics                      # the caller's topics from the last 14 days, one line each
topics sewer indemnity      # topics matching all the words, any age
topics --days 60            # a longer window
```
`topics.py --build` (nightly, `topics-build.timer`, 03:40) reads each finished day of the operator's
conversations with the interactive agents (dev trio, Axis, coach, bard; headless runs are skipped)
and has Haiku write one line per topic into `~/.local/share/moprox/threads/topics.jsonl`, local-only
like the archive. Rows carry a scope: coach and bard callers see their own, dev callers see all.

**Lookup, never preload.** The list is not loaded into any session's start context, on purpose:
always-injected chat history side-tracks an agent into raising old topics unprompted (the standing
complaint about ChatGPT's memory), and the operator wants agents on topic (decided 2026-12-08). An
agent runs `topics` when the operator refers to something from before, then `thread-search` or the
archived thread for the detail. The estate rule is in `~/.claude/CLAUDE.md`.

Install: `services/threads/install-topics.sh`. The build ends with a query canary, so a broken
`topics` command fails the unit at err level.

## Install (on claude-dev, as root)
```bash
cp services/threads/systemd/thread-archive.{service,timer} /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now thread-archive.timer
# agent/operator-callable search wrapper:
ln -sf /opt/moprox-tooling/services/threads/thread-search /home/mikael/.local/bin/thread-search
```
Optionally raise retention so the *source* sticks around longer too (defence in depth):
`~/.claude/settings.json` → `"cleanupPeriodDays": 90`.
claude-loop carries the same key (set 2026-11-23, i-20261123-090828) but deliberately not the
archiver: the loop's narration is already in the journal and logview, and ~41 headless sessions a
day would swamp thread-search.

Run the archiver once by hand any time: `python3 services/threads/archive.py`.
