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
            buf, ebuf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(ebuf):
                a.main()
            return (buf.getvalue().split(" ->")[0],
                    [(e["key"], e["path"]) for e in json.load(open(os.path.join(out, "index.json")))],
                    list(json.load(open(a.MANIFEST))),
                    [lv for lv, _ in records(ebuf)])
        try:
            assert run() == ("archived 1 sessions (1 (re)written)", [("p/s1", md)], ["p/s1"], [])
            os.unlink(src)                                 # Claude Code's cleanup
            # A pruned source is routine and stays silent: the .md is still there.
            assert run() == ("archived 1 sessions (0 (re)written)", [("p/s1", md)], ["p/s1"], [])
            os.unlink(md)
            # The .md going is NOT routine, and here it is the whole archive: err, not warning.
            assert run() == ("archived 0 sessions (0 (re)written)", [], [], [3])
        finally:
            a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved


def _run():
    """Run main(), returning (stdout, [(level, text)])."""
    buf, ebuf = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(ebuf):
        a.main()
    return buf.getvalue().strip(), records(ebuf)


def _seed(d, sessions):
    """Build a projects/ + threads/ pair holding `sessions`, and return (projects, out)."""
    projects, out = os.path.join(d, "projects"), os.path.join(d, "threads")
    os.makedirs(os.path.join(projects, "p"), exist_ok=True)
    for sess in sessions:
        open(os.path.join(projects, "p", sess + ".jsonl"), "w").write(TURN + "\n")
    a.PROJECTS, a.OUT, a.MANIFEST, a.canary = projects, out, os.path.join(out, "manifest.json"), lambda: None
    _run()
    return projects, out


def test_a_total_loss_is_err_even_when_a_session_arrives_in_the_same_pass():
    """The denominator is what the archive held ON ENTRY, not that plus this pass's additions.

    Counted after the flatten loop, one new session turns "all 7 threads are gone" into 7 of 8 and
    pins the report at warning — the archive losing everything and the archive losing everything
    except the thread written seconds ago report at different levels for no reason a reader has."""
    saved = a.PROJECTS, a.OUT, a.MANIFEST, a.canary
    try:
        with tempfile.TemporaryDirectory() as d:
            projects, out = _seed(d, ["s%d" % i for i in range(7)])
            for i in range(7):                             # Claude Code's cleanup, then the loss
                os.unlink(os.path.join(projects, "p", "s%d.jsonl" % i))
                os.unlink(os.path.join(out, "p", "s%d.md" % i))
            open(os.path.join(projects, "p", "new.jsonl"), "w").write(TURN + "\n")
            stdout, recs = _run()
            assert [lv for lv, _ in recs] == [3], recs     # err: 7 of 7 held, not 7 of 8
            assert "ALL 7 of 7" in recs[0][1], recs
            assert stdout.startswith("archived 1 sessions"), stdout
    finally:
        a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved


def test_one_lost_md_of_two_names_itself_at_warning():
    """One thread lost is a warning that NAMES it; `archived N` alone cannot say one went."""
    saved = a.PROJECTS, a.OUT, a.MANIFEST, a.canary
    try:
        with tempfile.TemporaryDirectory() as d:
            projects, out = _seed(d, ["s1", "s2"])
            os.unlink(os.path.join(projects, "p", "s1.jsonl"))   # Claude Code's cleanup
            os.unlink(os.path.join(out, "p", "s1.md"))           # and then the archive loses it
            stdout, recs = _run()
            assert [lv for lv, _ in recs] == [4], recs           # warning, not err
            assert "skipped 1 of 2" in recs[0][1] and "p/s1.md" in recs[0][1], recs
            assert stdout.startswith("archived 1 sessions"), stdout
            assert list(json.load(open(a.MANIFEST))) == ["p/s2"]
    finally:
        a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved


def test_an_unreadable_manifest_is_err_not_an_empty_archive():
    """A manifest that exists and will not parse is corruption of a file nothing else writes, and
    this pass overwrites it. `except Exception: manifest = {}` read it as "the archive holds
    nothing", rebuilt from the live sources alone, and printed a smaller `archived N` in silence."""
    saved = a.PROJECTS, a.OUT, a.MANIFEST, a.canary
    try:
        with tempfile.TemporaryDirectory() as d:
            projects, out = _seed(d, ["s1", "s2"])
            os.unlink(os.path.join(projects, "p", "s1.jsonl"))   # s1 lives only in the archive now
            open(a.MANIFEST, "w").write('{"p/s1": {"sig"')       # a dump cut short mid-write
            stdout, recs = _run()
            assert [lv for lv, _ in recs] == [3], recs
            assert "unreadable" in recs[0][1] and "manifest.json" in recs[0][1], recs
            # The cost the line has to carry, and the count is the half the pass did NOT re-index:
            # s2's source is live and flattens, so its entry comes straight back; s1's does not.
            assert "1 of 2 archived .md file(s) came out of this pass with no index entry" in recs[0][1], recs
            assert os.path.exists(os.path.join(out, "p", "s1.md"))
            assert list(json.load(open(a.MANIFEST))) == ["p/s2"]
    finally:
        a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved


def test_a_missing_manifest_counts_only_the_md_the_pass_did_not_re_index():
    """Absent manifest: the loss is the .md this pass left out of the index, NOT every .md held.

    Every key missing from the manifest is `fresh`, so one whose source still exists is re-flattened
    and re-entered in the same pass and loses nothing at all — index.json and manifest.json come out
    byte-identical. Counting all of them reported 3 dropped where 0 were, and 3 where 1 was."""
    saved = a.PROJECTS, a.OUT, a.MANIFEST, a.canary
    try:
        with tempfile.TemporaryDirectory() as d:                 # all sources live: nothing is lost
            projects, out = _seed(d, ["s1", "s2", "s3"])
            was = open(a.MANIFEST).read(), open(os.path.join(out, "index.json")).read()
            os.unlink(a.MANIFEST)
            stdout, recs = _run()
            assert [lv for lv, _ in recs] == [4], recs           # warning: the record went, not the archive
            assert "all 3 archived .md file(s) were re-indexed in this pass" in recs[0][1], recs
            assert (open(a.MANIFEST).read(), open(os.path.join(out, "index.json")).read()) == was
        with tempfile.TemporaryDirectory() as d:                 # one source pruned: that one is lost
            projects, out = _seed(d, ["s1", "s2", "s3"])
            os.unlink(os.path.join(projects, "p", "s1.jsonl"))
            os.unlink(a.MANIFEST)
            stdout, recs = _run()
            assert [lv for lv, _ in recs] == [3], recs
            assert "1 of 3 archived .md file(s) came out of this pass with no index entry" in recs[0][1], recs
            assert "p/s1.md" in recs[0][1], recs                 # and it NAMES the one that went
            assert sorted(json.load(open(a.MANIFEST))) == ["p/s2", "p/s3"]
    finally:
        a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved


def test_a_live_source_that_does_not_flatten_is_still_a_lost_index_entry():
    """A live source does NOT mean the key comes back, and only the finished manifest knows.

    The flatten loop has exits that leave a `fresh` key un-entered with its source still in place:
    flatten() returning None (a transcript rewritten with no real user/assistant turns) and the read
    guard's OSError. Deciding from PROJECTS alone called both recoverable and reported, at WARNING,
    that every .md "still has a live source and is re-indexed in this pass" — while the .md it had
    just de-indexed sat on disk with no entry, so deleting it left an empty journal."""
    saved = a.PROJECTS, a.OUT, a.MANIFEST, a.canary
    try:
        with tempfile.TemporaryDirectory() as d:
            projects, out = _seed(d, ["s1", "s2", "s3"])
            # s1's source still EXISTS; it just no longer flattens to anything.
            open(os.path.join(projects, "p", "s1.jsonl"), "w").write(
                json.dumps({"type": "summary", "timestamp": "2026-12-20T10:00:00Z"}) + "\n")
            os.unlink(a.MANIFEST)
            stdout, recs = _run()
            assert os.path.exists(os.path.join(projects, "p", "s1.jsonl"))
            assert os.path.exists(os.path.join(out, "p", "s1.md"))     # held, and now un-indexed
            assert [lv for lv, _ in recs] == [3], recs                 # err, not warning
            assert "1 of 3 archived .md file(s) came out of this pass with no index entry" in recs[0][1], recs
            assert "p/s1.md" in recs[0][1], recs
            assert sorted(json.load(open(a.MANIFEST))) == ["p/s2", "p/s3"]
    finally:
        a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved


def test_a_cold_start_is_silent():
    """An absent manifest with no .md anywhere is a first run, and must say nothing.

    It is also what a wiped or misdirected THREADS_DIR leaves behind, which is exactly why this
    program cannot report one: the two states are identical from in here."""
    saved = a.PROJECTS, a.OUT, a.MANIFEST, a.canary
    try:
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "projects", "p"))
            open(os.path.join(d, "projects", "p", "s1.jsonl"), "w").write(TURN + "\n")
            a.PROJECTS, a.OUT, a.canary = os.path.join(d, "projects"), os.path.join(d, "threads"), lambda: None
            a.MANIFEST = os.path.join(a.OUT, "manifest.json")
            stdout, recs = _run()
            assert recs == [], recs
            assert stdout.startswith("archived 1 sessions"), stdout
    finally:
        a.PROJECTS, a.OUT, a.MANIFEST, a.canary = saved
