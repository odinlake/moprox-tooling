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

def main():
    os.makedirs(OUT, exist_ok=True)
    try: manifest = json.load(open(MANIFEST))
    except Exception: manifest = {}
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
    index = []
    for key in list(manifest):
        dst = os.path.join(OUT, key + ".md")
        if not os.path.exists(dst):
            del manifest[key]
            continue
        index.append({"key": key, "path": dst, **{k: manifest[key].get(k) for k in ("title","start","end","n_user","n_assistant","cwd")}})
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
