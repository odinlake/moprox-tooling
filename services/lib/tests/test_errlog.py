#!/usr/bin/env python3
"""errlog's excepthook: an uncaught exception reaches err ONLY when stderr is the journal.

    python3 services/lib/tests/test_errlog.py

Each case runs a child python with stderr redirected to a temp file, and JOURNAL_STREAM set to
that file's "<dev>:<ino>" (what systemd sets when stderr is the journal), to a wrong value, or
not at all.
"""
import os, subprocess, sys, tempfile
from pathlib import Path

LIB = str(Path(__file__).resolve().parents[1])
ok = []


def check(name, cond, detail=""):
    assert cond, f"{name}\n{detail}"
    ok.append(name)


def run(body, journal="match"):
    code = f"import sys; sys.path.insert(0, {LIB!r}); import errlog\n{body}\n"
    with tempfile.NamedTemporaryFile("w+", suffix=".err") as f:
        env = {k: v for k, v in os.environ.items() if k != "JOURNAL_STREAM"}
        st = os.fstat(f.fileno())
        if journal == "match":
            env["JOURNAL_STREAM"] = f"{st.st_dev}:{st.st_ino}"
        elif journal == "wrong":
            env["JOURNAL_STREAM"] = f"{st.st_dev}:{st.st_ino + 1}"
        p = subprocess.run([sys.executable, "-c", code], stderr=f, stdout=subprocess.DEVNULL, env=env)
        f.seek(0)
        out = f.read()
    return p.returncode, out, [l for l in out.splitlines() if l.startswith("<3>")]


rc, out, e3 = run("raise RuntimeError('probe one\\nsecond line')")
check("journal: uncaught gives exactly one <3> line", len(e3) == 1, out)
check("journal: line names type and message on one line",
      "died of an uncaught exception: RuntimeError: probe one second line" in e3[0], out)
check("journal: line names the innermost frame", "(<string>:2 in <module>)" in e3[0], out)
check("journal: traceback still printed", "Traceback (most recent call last)" in out, out)
check("journal: exit code 1", rc == 1, rc)

rc, out, e3 = run("raise RuntimeError('probe')", journal=None)
check("no JOURNAL_STREAM: no <3> line", not e3 and "Traceback" in out and rc == 1, out)
rc, out, e3 = run("raise RuntimeError('probe')", journal="wrong")
check("JOURNAL_STREAM of another stream: no <3> line", not e3 and "Traceback" in out and rc == 1, out)

rc, out, e3 = run("try:\n    raise ValueError('bad')\nexcept Exception as e:\n    errlog.err('doing x', e); raise")
check("err(); raise: exactly one <3> line", len(e3) == 1 and "doing x: ValueError: bad" in e3[0], out)
check("err(); raise: traceback and exit 1 kept", "Traceback" in out and rc == 1, out)

rc, out, e3 = run("errlog.die('fatal x')")
check("die(): only its own line", len(e3) == 1 and "fatal x" in e3[0] and rc == 1, out)
rc, out, e3 = run("raise KeyboardInterrupt")
check("KeyboardInterrupt: no hook line", not e3, out)

print(f"ok: {len(ok)} checks")
