#!/usr/bin/env python3
"""refresh_repos: a pull that fails or hangs costs a stale tree, never the cycle.

    python3 services/loop/tests/test_refresh.py

On 2026-12-13 a `git pull` hung in the first repo; subprocess.run(timeout=) RAISES, nothing caught
it, and the 20:30 burndown wake died before any cycle began (i-20261213-204552).
"""
import os, sys, tempfile, subprocess
from pathlib import Path
os.environ["LOOP_ADVERSARIAL"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import loop

tmp = Path(tempfile.mkdtemp(prefix="refresh-"))
loop.HOME = tmp
loop.REPOS = ("projects/a", "projects/b", "projects/c", "projects/absent")
for name in "abc":
    (tmp / "projects" / name / ".git").mkdir(parents=True)

tried, said = [], []
def fake_run(cmd, cwd=None, timeout=None, **kw):
    tried.append(Path(cwd).name)
    if tried[-1] == "a":
        raise subprocess.TimeoutExpired(cmd, timeout)
    return subprocess.CompletedProcess(cmd, 1 if tried[-1] == "b" else 0, "", "fatal: no route")
loop.subprocess.run = fake_run
loop.err = lambda text, exc=None, *a, **kw: said.append((text, exc))

loop.refresh_repos()                                           # must not raise
ok = [
    ("a hung pull does not stop the later repos", tried == ["a", "b", "c"]),
    ("one report per bad repo, none for the good one", len(said) == 2),
    ("the timeout names its repo", "timed out" in said[0][0] and "projects/a" in said[0][0]),
    ("the timeout carries the exception", isinstance(said[0][1], subprocess.TimeoutExpired)),
    ("a non-zero pull still reports as before", "failed in projects/b" in said[1][0]),
]
for name, good in ok:
    print(("ok   " if good else "FAIL ") + name)
sys.exit(0 if all(g for _, g in ok) else 1)
