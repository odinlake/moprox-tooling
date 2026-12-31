#!/usr/bin/env python3
"""Durably archive Claude Code conversation transcripts so they survive the 30-day local cleanup and
are searchable later (see search.py). Claude Code keeps transcripts as JSONL under
~/.claude/projects/<proj>/<session>.jsonl but prunes them after `cleanupPeriodDays` (default 30); this
flattens each session to a readable .md (user/assistant turns + a one-line trace of tool actions, no
thinking/tool-output noise) and writes it to a durable dir OUTSIDE ~/.claude.

These contain everything discussed (incl. secrets) — the archive is LOCAL ONLY, never committed.

Incremental: re-flattens only sessions whose source grew/changed (manifest.json). stdlib only.
Env: CLAUDE_PROJECTS (default ~/.claude/projects), THREADS_DIR (default ~/.local/share/moprox/threads).
"""
import json, os, sys, glob, datetime
import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402  — no silent swallows; see services/lib/errlog.py

PROJECTS = os.environ.get("CLAUDE_PROJECTS", os.path.expanduser("~/.claude/projects"))
OUT = os.environ.get("THREADS_DIR", os.path.expanduser("~/.local/share/moprox/threads"))
MANIFEST = os.path.join(OUT, "manifest.json")

def text_of(content):
    if isinstance(content, str): return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""

def flatten(path):
    """Return (meta, lines[]) for one transcript, or None if it has no real turns."""
    title = None; cwd = ""; branch = ""; tss = []; nu = na = 0; out = []
    # Per FILE, with the file's own line count as the denominator: a run-wide skip() bucket with no
    # total can never reach the err branch, so a transcript whose EVERY line is unparseable reported
    # at warning, in text a stray line anywhere in the run produces too — and flatten() then returns
    # None, so no .md is written and the thread is absent from the durable archive for good once
    # Claude Code prunes the source. Same shape as topics.py days_of(), on the same input.
    skips = errlog.Skips("archive.py: json lines of %s" % os.path.basename(path)); n = 0
    for ln in open(path, errors="ignore"):
        n += 1
        try: d = json.loads(ln)
        except Exception as _e:
            skips.add(_e)
            continue
        t = d.get("type")
        if t == "ai-title" and not title:
            title = (d.get("title") or d.get("content") or "").strip() or None
        if t not in ("user", "assistant"): continue
        m = d.get("message")
        if not isinstance(m, dict): continue
        cwd = d.get("cwd", cwd); branch = d.get("gitBranch", branch)
        ts = (d.get("timestamp") or "")[:19]
        if ts: tss.append(ts)
        clock = ts[11:16] if len(ts) >= 16 else ""
        if t == "user":
            txt = text_of(m.get("content")).strip()
            # skip tool_result-only user turns (the harness feeding tool output back)
            if not txt or txt.startswith("<") and txt.endswith(">"): continue
            nu += 1; title = title or txt[:90]
            out.append(f"[USER {clock}] {txt}")
        else:
            na += 1
            for b in (m.get("content") if isinstance(m.get("content"), list) else []):
                if not isinstance(b, dict): continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    out.append(f"[ASSISTANT {clock}] {b['text'].strip()}")
                elif b.get("type") == "tool_use":
                    name = b.get("name", "?"); inp = b.get("input", {})
                    hint = inp.get("command") or inp.get("file_path") or inp.get("query") or inp.get("prompt") or inp.get("path") or ""
                    hint = str(hint).replace("\n", " ")[:140]
                    out.append(f"    · {name}: {hint}")
    skips.report(total=n)            # before the early return: an all-unusable file must still speak
    if nu == 0 and na == 0: return None
    meta = {"title": (title or "untitled").strip()[:120], "cwd": cwd, "branch": branch,
            "start": min(tss)[:10] if tss else "", "end": max(tss)[:10] if tss else "",
            "n_user": nu, "n_assistant": na}
    return meta, out

ABSENT = "absent"      # sentinel: manifest.json was not there at all, as opposed to not parsing

def report_record_loss(why, manifest, held_md):
    """Say what losing manifest.json cost, MEASURED once the pass is over, never predicted from the
    sources.

    Which .md a lost record de-indexes is not a property of PROJECTS. Every key missing from the
    manifest is `fresh`, so one whose source is live and flattens is re-entered in the same pass and
    loses nothing at all. But main()'s flatten loop has exits that do NOT re-enter such a key:
    flatten() returning None (a transcript left with no real turns) and the read guard's OSError
    (measured: a source at mode 000 stats fine and will not open). Deciding from the sources alone
    called those recoverable and said so — at warning, in a sentence that was false for exactly the
    threads that were lost. So ask the finished manifest instead: an .md on disk with no entry in it
    is what this pass actually de-indexed, whatever the reason.

    Such an .md keeps its CONTENT — search.py runs rg over THREADS_DIR and consults neither
    manifest.json nor index.json, so thread-search still finds it — but the entry is the only thing
    that makes the prune loop below look at that .md at all, so without it the .md going is silent
    (measured: deleting a de-indexed .md leaves an empty journal).

    `held_md` is what the archive held ON ENTRY, for the same reason the prune loop's denominator is:
    globbed after the pass it also counts the .md this pass wrote, and then a genuine cold start —
    no manifest, no .md, N sessions archived — reports N re-indexed instead of staying silent.

    NOT covered, and it cannot be from here: a wipe or a misdirected THREADS_DIR takes the .md files
    AND the manifest, leaving a state indistinguishable from a cold start (measured: 7 held sessions
    gone, `archived 0 sessions`, journal silent). Only the shrinking count carries it, and it also
    moves when sessions are added, so no reader can separate the two."""
    gone = [p for p in held_md if os.path.relpath(p, OUT)[:-len(".md")] not in manifest]
    if gone:
        cost = ("%d of %d archived .md file(s) came out of this pass with no index entry, so nothing"
                " re-reads them and nothing will report them going (e.g. %s)"
                % (len(gone), len(held_md), os.path.relpath(gone[0], OUT)))
    elif held_md:
        cost = "all %d archived .md file(s) were re-indexed in this pass" % len(held_md)
    else:
        cost = ""
    if why is ABSENT:
        # An absent manifest is also what a cold start looks like, so it speaks only when there are
        # .md files to lose, and at the level the measurement earns.
        if gone:
            errlog.err("archive.py: manifest %s is gone — %s" % (MANIFEST, cost))
        elif held_md:
            errlog.warn("archive.py: manifest %s is gone, rebuilt from the live sources — %s"
                        % (MANIFEST, cost))
    else:
        # A manifest that exists and will not parse is corruption of a file nothing else writes, and
        # this pass has just overwritten it: unexpected whatever it cost, so err either way.
        errlog.err("archive.py: manifest %s was unreadable and has been rebuilt from the live"
                   " sources%s" % (MANIFEST, " — " + cost if cost else ""), why)

def main():
    os.makedirs(OUT, exist_ok=True)
    # The archive's only record of WHAT IT HOLDS lives inside the thing it records, so from in here
    # losing the record and losing the content look alike, and `except Exception: manifest = {}`
    # read both as "the archive holds nothing" with nothing at all in the journal. What that
    # actually cost cannot be known yet — see report_record_loss(), called once the pass is done.
    record_lost, held_md = None, []
    try:
        manifest = json.load(open(MANIFEST))
    except FileNotFoundError:
        record_lost, manifest = ABSENT, {}
    except Exception as _e:
        record_lost, manifest = _e, {}
    if record_lost is not None:
        held_md = sorted(glob.glob(os.path.join(OUT, "*", "*.md")))   # on ENTRY; see the helper
    # The denominator for "how much of the archive went" is what the archive held ON ENTRY. Counted
    # after the flatten loop it also includes sessions ADDED this pass, which the prune loop can
    # never drop (their .md was just written), so one new session arriving in the same pass as a
    # total loss reported 7 of 8 at warning instead of 7 of 7 at err.
    held = len(manifest)
    changed = 0
    paths = sorted(glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")))
    for path in paths:
        proj = os.path.basename(os.path.dirname(path))
        sess = os.path.splitext(os.path.basename(path))[0]
        key = f"{proj}/{sess}"
        try: st = os.stat(path)
        except OSError as _e:
            errlog.skip("archive.py: stat", _e, total=len(paths))   # total=: losing EVERY path is err
            continue
        sig = [int(st.st_mtime), st.st_size]
        dst = os.path.join(OUT, proj, sess + ".md")
        fresh = manifest.get(key, {}).get("sig") != sig or not os.path.exists(dst)
        if fresh:
            # The stat above concedes this path can vanish under us, and flatten() then OPENS it:
            # a transcript Claude Code pruned in that window killed the whole pass at the open
            # instead of costing one session. Same race, same directory, same input as topics.py
            # days_of(), which it cost a run on 2026-12-23 (77ebfa3b, i-20261223-204550). Guarded
            # with the stat's denominator, so one lost transcript is a warning and losing every
            # one is still err.
            try: res = flatten(path)
            except OSError as _e:
                errlog.skip("archive.py: read", _e, total=len(paths))
                continue
            if res:
                meta, lines = res
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                header = (f"# {meta['title']}\n"
                          f"session: {sess} · project: {proj} · {meta['start']}–{meta['end']} · "
                          f"{meta['n_user']}u/{meta['n_assistant']}a · cwd: {meta['cwd']} {('· '+meta['branch']) if meta['branch'] else ''}\n\n")
                open(dst, "w", encoding="utf-8").write(header + "\n".join(lines) + "\n")
                manifest[key] = {"sig": sig, **meta}
                changed += 1
    # Count what the archive HOLDS, not which sources still exist: Claude Code prunes the source, and
    # the .md outliving it is the point. An entry whose .md is gone is dropped from the manifest too
    # (if its source still exists, the next pass rewrites it).
    #
    # And it SAYS so. Nothing in this program deletes an .md, and a key only reaches here with its
    # .md missing if this pass did not write one: its source is gone, or the stat/read of the source
    # failed, or it flattened to no real turns. All three are unexpected, and deleting the entry
    # silently leaves `archived N` as the only trace — a number that also moves when sessions are
    # added, so no reader can tell a loss from a quiet week.
    lost = errlog.Skips("archive.py: archived .md gone, session dropped from the archive")
    index = []
    for key in list(manifest):
        dst = os.path.join(OUT, key + ".md")
        if not os.path.exists(dst):
            lost.add(FileNotFoundError(dst))
            del manifest[key]
            continue
        index.append({"key": key, "path": dst, **{k: manifest[key].get(k) for k in ("title","start","end","n_user","n_assistant","cwd")}})
    lost.report(total=held)
    if record_lost is not None:
        report_record_loss(record_lost, manifest, held_md)  # after the loop: manifest IS the index
    json.dump(manifest, open(MANIFEST, "w"), indent=0)
    json.dump(sorted(index, key=lambda x: x.get("end") or "", reverse=True), open(os.path.join(OUT, "index.json"), "w"), indent=0)
    print(f"archived {len(index)} sessions ({changed} (re)written) -> {OUT}")
    canary()

def canary():
    """Prove search still works over what was just written, at err level if not.

    thread-search is on-demand: when it breaks, the traceback lands in one agent's tool output and
    nowhere else, and this timer stays green. It was dead from 2026-07-06 to 2026-11-02 that way;
    the one session that hit it (2026-08-18) grepped around it. Every header carries "session:",
    so a search for it must find at least one thread."""
    import subprocess
    r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.realpath(__file__)), "search.py"),
                        "-n", "1", "session:"], capture_output=True, text=True, timeout=300,
                       env={**os.environ, "THREADS_DIR": OUT})
    if r.returncode != 0 or "thread(s) matching" not in r.stdout:
        errlog.err("archive.py: thread-search canary failed (exit %d): %s"
                   % (r.returncode, (r.stderr or r.stdout).strip()[-300:]))
        sys.exit(1)

if __name__ == "__main__":
    main()
