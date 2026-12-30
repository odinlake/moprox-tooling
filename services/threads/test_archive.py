"""archive.py: a wholly-unusable input must reach err, a partly-usable one must stay at warning.

errlog.Skips only reaches its err branch ("ALL n of n records unusable") when it is given a
denominator; without one a site is pinned at warning however much of its input failed. Both of
archive.py's skip sites were in that state, and for flatten() the all-unusable case is also the one
where no .md is written at all, so the thread leaves no trace in the durable archive.
"""
import contextlib, io, json, os, re, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import archive as a

TURN = json.dumps({"type": "user", "timestamp": "2026-12-20T10:00:00Z", "cwd": "/home/mikael",
                   "message": {"role": "user", "content": "hello there"}})


def records(buf):
    """[(level, text)] of the errlog lines errlog._emit wrote."""
    return [(int(m.group(1)), m.group(2)) for m in re.finditer(r"^<(\d)>(.*)$", buf.getvalue(), re.M)]


def test_flatten_errs_when_every_line_is_unusable():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "s1.jsonl")
        open(p, "w").write("{not json\n" * 3)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            assert a.flatten(p) is None                    # no .md is written for this transcript
        recs = records(buf)
        assert [lv for lv, _ in recs] == [3], recs         # err, not warning
        assert "ALL 3 of 3" in recs[0][1], recs


def test_flatten_warns_when_only_one_line_is_unusable():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "s1.jsonl")
        open(p, "w").write(TURN + "\n{not json\n" + TURN + "\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            assert a.flatten(p) is not None
        recs = records(buf)
        assert [lv for lv, _ in recs] == [4], recs         # warning, and it keeps the denominator
        assert "skipped 1 of 3" in recs[0][1], recs


def test_flatten_says_nothing_about_a_clean_transcript():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "s1.jsonl")
        open(p, "w").write(TURN + "\n" + TURN + "\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            assert a.flatten(p) is not None
        assert records(buf) == []


def test_a_pruned_source_still_counts_until_its_md_is_gone():
    with tempfile.TemporaryDirectory() as d:
        projects, out = os.path.join(d, "projects"), os.path.join(d, "threads")
        os.makedirs(os.path.join(projects, "p"))
        src, md = os.path.join(projects, "p", "s1.jsonl"), os.path.join(out, "p", "s1.md")
        open(src, "w").write(TURN + "\n")
        saved = a.PROJECTS, a.OUT, a.MANIFEST, a.canary
        a.PROJECTS, a.OUT, a.MANIFEST, a.canary = projects, out, os.path.join(out, "manifest.json"), lambda: None

        def run():
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                a.main()
            return (buf.getvalue().split(" ->")[0],
                    [(e["key"], e["path"]) for e in json.load(open(os.path.join(out, "index.json")))],
                    list(json.load(open(a.MANIFEST))))
        try:
            assert run() == ("archived 1 sessions (1 (re)written)", [("p/s1", md)], ["p/s1"])
            os.unlink(src)                                 # Claude Code's cleanup
            assert run() == ("archived 1 sessions (0 (re)written)", [("p/s1", md)], ["p/s1"])
            os.unlink(md)
            assert run() == ("archived 0 sessions (0 (re)written)", [], [])
        finally:
            a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved
