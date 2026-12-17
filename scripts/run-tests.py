#!/usr/bin/env python3
"""Run every tracked test file in this repo and say, per file, what happened. No LLM, no network.

    python3 scripts/run-tests.py                       # the whole repo
    python3 scripts/run-tests.py services/loop/tests   # only files under these path prefixes
    python3 scripts/run-tests.py --fresh-worktree ~/projects/moprox-tooling   # what the timer runs

WHY THIS EXISTS: the repo had 39 test files and nothing that ran them, while five agents and three
sessions push straight to main. services/loop/tests/test_audit.py was red on claude-loop from
2026-10-15 and nobody was told for two months (i-20261213-002419).

One line per file:
    PASS    exit 0
    SKIP n  exit 0, but n of its sections said "SKIP ..." (or unittest skipped n). Not a silent
            pass: a host where a section cannot run is not a host where it was checked.
    FAIL    non-zero exit, timeout, or a file this script cannot even parse; the last lines of
            its output follow
    EMPTY   exit 0 without running a single test, which is a red result, not a green one
    EXCL    on the EXCLUDE list below, not run; the reason is printed
Exit 1 if anything is FAIL or EMPTY, or if the arguments matched no test file at all.

Files are found with `git ls-files` (test_*.py anywhere, *.sh directly under a tests/ directory)
and each runs from the repo root in its own process. A file that only defines `def test_*()`
functions and has no `__main__` block would do nothing as a script, so its functions are called
here one by one; pytest is not installed on the estate and is not to be added for this. A test
function that takes arguments (a pytest fixture) is a FAIL that says so: give that file a
`__main__` block instead.

The timers that run this daily are tooling-tests.timer (claude-dev, a fresh worktree of
origin/main) and tooling-tests-loop.timer (claude-loop, services/loop/tests in the loop's own
checkout). Both are in services/deploy/. A red run is a failed unit and reaches the incident
queue that way; this script messages nobody.
"""
import ast
import inspect
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "lib"))
import errlog

TIMEOUT_S = 120
TAIL_LINES = 12

# Tests that are NOT run, each with the reason beside it. A test belongs here when it is not
# hermetic (it reaches the network, messages someone, or writes outside a temp dir) or when it is
# known red and an issue is open for it. Keep the issue id in the reason so the entry can be
# removed when the issue closes.
EXCLUDE = {
}


def tracked_tests(root, prefixes):
    out = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True).stdout
    files = [f for f in out.splitlines()
             if re.search(r"(^|/)test_[^/]*\.py$", f) or re.search(r"(^|/)tests/[^/]*\.sh$", f)]
    if prefixes:
        files = [f for f in files if any(f == p or f.startswith(p.rstrip("/") + "/") for p in prefixes)]
    return sorted(files)


def shape(path):
    """How a .py test file must be run -> 'script' | 'functions' | 'empty'."""
    body = ast.parse(path.read_text()).body
    if any(isinstance(n, ast.If) and "__main__" in ast.unparse(n.test) for n in body):
        return "script"
    if any(isinstance(n, ast.FunctionDef) and n.name.startswith("test_") for n in body):
        return "functions"
    inert = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
             ast.Assign, ast.AnnAssign)
    live = [n for n in body if not isinstance(n, inert)
            and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]   # a docstring
    return "script" if live else "empty"


def call_functions(file):
    """Child mode: run the file's top level, then every test_* function it defines."""
    ns = runpy.run_path(file, run_name="__run_tests__")
    tests = [(k, v) for k, v in ns.items() if k.startswith("test_") and inspect.isfunction(v)]
    for name, fn in tests:
        needs = [p.name for p in inspect.signature(fn).parameters.values() if p.default is p.empty]
        if needs:
            errlog.die(f"{file}: {name}({', '.join(needs)}) wants a pytest fixture and there is no "
                       "pytest here: give the file a __main__ block that supplies it")
        fn()
        print(f"ok {name}")
    print(f"called {len(tests)} test function(s)")


def run_one(root, rel, env):
    """-> (verdict, detail)."""
    path = root / rel
    if rel.endswith(".sh"):
        cmd = ["bash", rel]
    else:
        try:
            kind = shape(path)
        except Exception as exc:
            # A file this script cannot read is a red FILE, not a dead RUN. Letting the
            # SyntaxError/UnicodeDecodeError escape to run_all ends the sweep at the first such
            # file: every later file goes untested, the summary line never prints, nothing says
            # which files were skipped, and the traceback is un-prefixed stderr that journald
            # files at PRIORITY=6 (the trap errlog.die documents) -- so the only err record left
            # is systemd's generic "Failed to start". Reported here, it is one FAIL among many.
            return "FAIL", f"cannot be parsed: {type(exc).__name__}: {exc}"
        if kind == "empty":
            return "EMPTY", "no __main__ block, no test_* function and no top-level statement"
        cmd = [sys.executable, rel] if kind == "script" else [sys.executable, __file__, "--call", rel]
    try:
        p = subprocess.run(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, errors="replace", timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        out = out.decode(errors="replace") if isinstance(out, bytes) else out
        return "FAIL", f"timed out after {TIMEOUT_S} s\n" + tail(out)
    if p.returncode != 0:
        # run_all puts only the FIRST line of this detail on the err record and prints the rest at
        # info, so `exit 1` alone meant the one line that reaches `search_logs(priority=3)` and the
        # incident queue named no cause -- a file dying on an import was indistinguishable there
        # from a failed assertion. Measured on claude-loop, where services/forward/tests/
        # test_interval_gates.py and test_polar_stored_at.py both exit 1 on an absent
        # telegramify_markdown. The child's last non-empty line is where the default excepthook
        # leaves the exception, and the full tail below is unchanged.
        last = next((l.strip() for l in reversed(p.stdout.splitlines()) if l.strip()), "")
        return "FAIL", (f"exit {p.returncode}" + (f": {last[:200]}" if last else "")
                        + "\n" + tail(p.stdout))
    if re.search(r"^Ran 0 tests", p.stdout, re.M) or re.search(r"^called 0 test function", p.stdout, re.M):
        return "EMPTY", "exit 0, ran 0 tests"
    skips = len(re.findall(r"^SKIP\b", p.stdout, re.M))
    skips += sum(int(n) for n in re.findall(r"^OK \(.*?skipped=(\d+)", p.stdout, re.M))
    if skips:
        return f"SKIP {skips}", ""
    return "PASS", ""


def tail(text):
    return "\n".join("    " + l for l in text.rstrip().splitlines()[-TAIL_LINES:])


def run_all(root, prefixes):
    files = tracked_tests(root, prefixes)
    if not files:
        errlog.die(f"no tracked test file under {prefixes or 'the repo'} in {root}: nothing was tested")
    red, counts, t0 = [], {}, time.time()
    with tempfile.TemporaryDirectory(prefix="run-tests-") as scratch:
        # TMPDIR: several tests mkdtemp() and never clean up; this way their scratch dies with the
        # run. No bytecode: on claude-loop the tree under test is the checkout the loop runs from.
        env = dict(os.environ, TMPDIR=scratch, PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
        for rel in files:
            if rel in EXCLUDE:
                verdict, detail = "EXCL", EXCLUDE[rel]
            else:
                verdict, detail = run_one(root, rel, env)
            kind = verdict.split()[0]
            counts[kind] = counts.get(kind, 0) + 1
            if kind in ("FAIL", "EMPTY"):
                red.append(rel)
                errlog.err(f"{verdict:<7} {rel}  ({detail.splitlines()[0]})")
                if detail.splitlines()[1:]:
                    print("\n".join(detail.splitlines()[1:]), flush=True)
            else:
                print(f"{verdict:<7} {rel}" + (f"  ({detail})" if detail else ""), flush=True)
    for gone in sorted(set(EXCLUDE) - set(tracked_tests(root, []))):
        errlog.warn(f"EXCLUDE names {gone}, which is not a tracked test file: remove the entry")
    summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
    print(f"{len(files)} test file(s) in {time.time() - t0:.0f} s: {summary}", flush=True)
    if red:
        errlog.die(f"{len(red)} of {len(files)} test file(s) red: {' '.join(red)}")


def fresh_worktree(repo, ref, prefixes):
    """Test REF of REPO in a throwaway worktree, with the runner that REF itself carries."""
    repo = Path(repo).expanduser()
    git = ["git", "-C", str(repo)]
    f = subprocess.run(git + ["fetch", "-q", "origin"], capture_output=True, text=True)
    if f.returncode != 0:
        # Not fatal: a GitHub blip must not look like a red test. The ref is as old as the last
        # fetch anyone made in that repo, and the commit tested is printed below either way.
        errlog.warn(f"git fetch failed in {repo}, testing {ref} as last fetched: {f.stderr.strip()[-200:]}")
    wt = Path(tempfile.mkdtemp(prefix="tooling-tests-"))
    try:
        subprocess.run(git + ["worktree", "add", "-q", "--detach", str(wt), ref], check=True)
        head = subprocess.run(["git", "-C", str(wt), "log", "-1", "--format=%h %s"],
                              capture_output=True, text=True, check=True).stdout.strip()
        print(f"testing {ref} = {head}", flush=True)
        return subprocess.run([sys.executable, str(wt / "scripts" / "run-tests.py"), *prefixes]).returncode
    finally:
        r = subprocess.run(git + ["worktree", "remove", "--force", str(wt)], capture_output=True, text=True)
        if r.returncode != 0:
            errlog.err(f"could not remove worktree {wt} of {repo}: {r.stderr.strip()[-200:]}")
        shutil.rmtree(wt, ignore_errors=True)     # benign: the dir is already gone when remove worked


def main(argv):
    if argv[:1] == ["--call"]:
        return call_functions(argv[1])
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if argv[:1] == ["--fresh-worktree"]:
        if len(argv) < 2:
            errlog.die("--fresh-worktree needs the path of a clone")
        ref = os.environ.get("RUN_TESTS_REF", "origin/main")
        return fresh_worktree(argv[1], ref, argv[2:])
    return run_all(Path(__file__).resolve().parents[1], argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
