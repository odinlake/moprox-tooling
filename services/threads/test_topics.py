import datetime, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import topics as t


def turn(kind, text, ts, human=True, **extra):
    d = {"type": kind, "timestamp": ts, "message": {"content": text}, **extra}
    if kind == "user" and human:
        d["origin"] = {"kind": "human"}
    return json.dumps(d)


def test_days_of_keeps_only_human_turns(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join([
        turn("user", "This session just reconnected after a restart. Recap.", "2026-12-01T03:00:00Z"),
        turn("assistant", [{"type": "text", "text": "recap"}], "2026-12-01T03:00:05Z"),
        turn("user", "Find my start date", "2026-12-01T11:50:00Z"),
        turn("assistant", [{"type": "text", "text": "8 Sep 2025"}], "2026-12-01T11:51:00Z"),
        turn("user", "a summary the harness wrote", "2026-12-01T12:00:00Z", human=False),
        turn("assistant", [{"type": "text", "text": "not a reply to the operator"}], "2026-12-01T12:00:05Z"),
        turn("user", "sidechain prompt", "2026-12-01T12:10:00Z", isSidechain=True),
    ]) + "\n")
    days = t.days_of(p)
    assert list(days) == ["2026-12-01"]
    assert days["2026-12-01"] == ("2026-12-01T11:50:00Z", "OPERATOR: Find my start date\nAGENT: 8 Sep 2025")


def test_parse_takes_the_array_and_refuses_prose():
    got = t.parse('```json\n[{"topic": "Dentist  policy — kept it", "kw": "Dentist Wimbledon"}]\n```')
    assert got == [("Dentist policy, kept it", "dentist wimbledon")]
    assert t.parse("[]") == []
    try:
        t.parse("I could not find any topics.")
    except ValueError:
        pass
    else:
        raise AssertionError("prose must not parse as an empty day")


def test_caller_scopes():
    assert t.caller_scopes("") is None                      # the operator's own shell
    assert t.caller_scopes("moprox-dev@dev") is None
    assert t.caller_scopes("moprox-dev@cook") == {"cook"}
    assert t.caller_scopes("moprox-dev@secretary") == {"secretary"}
    assert t.caller_scopes("moprox-axis") is None
    assert t.caller_scopes("moprox-dev@coach") == {"coach"}
    assert t.caller_scopes("moprox-dev@bard") == {"bard"}
    assert t.caller_scopes("valet-review") == set()


def store(tmp_path, monkeypatch):
    rows = [
        {"date": "2026-12-01", "scope": "dev", "session": "aaaaaaaa1", "topic": "Sewer indemnity reply", "kw": "ellie croft"},
        {"date": "2026-12-01", "scope": "dev", "session": "aaaaaaaa1", "done": True},
        {"date": "2026-12-05", "scope": "coach", "session": "bbbbbbbb1", "topic": "Knee pain after run", "kw": "knee"},
        {"date": "2026-09-01", "scope": "dev", "session": "cccccccc1", "topic": "Old sewer survey", "kw": "cctv"},
    ]
    monkeypatch.setattr(t, "STORE", tmp_path / "topics.jsonl")
    t.STORE.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_query_scope_window_and_terms(tmp_path, monkeypatch, capsys):
    store(tmp_path, monkeypatch)
    today = datetime.date(2026, 12, 8)
    assert t.query([], 14, None, "moprox-dev@dev", today) == 0
    out = capsys.readouterr().out
    assert "2 topic(s) in the last 14 days" in out and "Knee pain" in out and "Old sewer" not in out

    t.query([], 14, None, "moprox-dev@coach", today)
    out = capsys.readouterr().out
    assert "1 topic(s)" in out and "Knee pain" in out and "Sewer" not in out

    t.query(["sewer"], 14, None, "moprox-dev@dev", today)          # terms search any age, kw included
    out = capsys.readouterr().out
    assert "2 topic(s) matching: sewer" in out and "Old sewer survey" in out
    t.query(["ELLIE", "sewer"], 14, None, "", today)
    assert "1 topic(s)" in capsys.readouterr().out

    assert t.query([], 14, "dev", "moprox-dev@bard", today) == 2   # bard may not ask for dev's
    assert "Sewer" not in capsys.readouterr().out
    t.query([], 14, None, "valet-review", today)
    assert "none for valet-review" in capsys.readouterr().out


def test_build_skips_done_days_and_today(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "projects" / "-home-mikael"; proj.mkdir(parents=True)
    (proj / "sess1.jsonl").write_text("\n".join([
        turn("user", "old question", "2026-12-06T10:00:00Z"),
        turn("user", "yesterday question", "2026-12-07T10:00:00Z"),
        turn("user", "today question", "2026-12-08T10:00:00Z"),
    ]) + "\n")
    monkeypatch.setattr(t, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(t, "STORE", tmp_path / "topics.jsonl")
    t.STORE.write_text(json.dumps({"date": "2026-12-06", "scope": "dev", "session": "sess1", "done": True,
                                   "key": "dev|2026-12-06|2026-12-06T10:00:00Z"}) + "\n")
    seen = []
    monkeypatch.setattr(t, "summarise", lambda text: seen.append(text) or [("A topic", "kw")])
    monkeypatch.setattr(t, "canary", lambda: None)
    assert t.build(today="2026-12-08") == 0
    assert seen == ["OPERATOR: yesterday question"]
    rows = [json.loads(l) for l in t.STORE.read_text().splitlines()]
    assert rows[1] == {"date": "2026-12-07", "scope": "dev", "session": "sess1", "topic": "A topic", "kw": "kw",
                       "key": "dev|2026-12-07|2026-12-07T10:00:00Z"}
    assert rows[2]["done"] is True
    seen.clear()
    assert t.build(today="2026-12-08") == 0 and seen == []        # idempotent


def test_build_failure_writes_no_done_row(tmp_path, monkeypatch):
    proj = tmp_path / "projects" / "-home-mikael"; proj.mkdir(parents=True)
    (proj / "sess1.jsonl").write_text(turn("user", "q", "2026-12-07T10:00:00Z") + "\n")
    monkeypatch.setattr(t, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(t, "STORE", tmp_path / "topics.jsonl")
    def boom(text): raise RuntimeError("model down")
    monkeypatch.setattr(t, "summarise", boom)
    monkeypatch.setattr(t, "canary", lambda: None)
    assert t.build(today="2026-12-08") == 1
    assert not t.STORE.exists()                                   # so tomorrow's run retries the day


def test_build_skips_a_transcript_that_vanished_after_the_glob(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "projects" / "-home-mikael"; proj.mkdir(parents=True)
    (proj / "a-gone.jsonl").symlink_to(tmp_path / "deleted")      # listed by glob, missing at open
    (proj / "sess1.jsonl").write_text(turn("user", "q", "2026-12-07T10:00:00Z") + "\n")
    monkeypatch.setattr(t, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(t, "STORE", tmp_path / "topics.jsonl")
    seen = []
    monkeypatch.setattr(t, "summarise", lambda text: seen.append(text) or [("A topic", "kw")])
    monkeypatch.setattr(t, "canary", lambda: None)
    assert t.build(today="2026-12-08") == 0
    assert seen == ["OPERATOR: q"]
    assert "a-gone.jsonl disappeared" in capsys.readouterr().out


def test_a_fork_is_not_summarised_again_and_the_fuller_copy_wins(tmp_path, monkeypatch):
    """The weekly recycle forks a thread into a new session id that repeats every earlier turn."""
    proj = tmp_path / "projects" / "-home-mikael"; proj.mkdir(parents=True)
    parent = [turn("user", "morning question", "2026-12-07T09:00:00Z")]
    (proj / "parent.jsonl").write_text("\n".join(parent) + "\n")
    (proj / "fork.jsonl").write_text("\n".join(parent + [turn("user", "evening question", "2026-12-07T19:00:00Z")]) + "\n")
    monkeypatch.setattr(t, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(t, "STORE", tmp_path / "topics.jsonl")
    seen = []
    monkeypatch.setattr(t, "summarise", lambda text: seen.append(text) or [("A topic", "kw")])
    monkeypatch.setattr(t, "canary", lambda: None)
    assert t.build(today="2026-12-08") == 0
    assert seen == ["OPERATOR: morning question\n\nOPERATOR: evening question"]
    assert json.loads(t.STORE.read_text().splitlines()[0])["session"] == "fork"
    (proj / "fork2.jsonl").write_text((proj / "fork.jsonl").read_text())      # next week's fork
    seen.clear()
    assert t.build(today="2026-12-09") == 0 and seen == []


if __name__ == "__main__":
    # No pytest on the estate (scripts/run-tests.py runs this file as a script), so the three
    # fixtures these tests ask for are supplied here: a fresh temp dir, setattr that is undone
    # after the test, and captured stdout.
    import contextlib, inspect, io, tempfile

    class Monkeypatch:
        def __init__(self): self.undo = []
        def setattr(self, obj, name, value):
            self.undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

    class Capsys:
        def __init__(self): self.buf = io.StringIO()
        def readouterr(self):
            out = self.buf.getvalue()
            self.buf.seek(0); self.buf.truncate()
            return type("Captured", (), {"out": out})()

    for name, fn in list(globals().items()):
        if not name.startswith("test_"):
            continue
        mp, cap = Monkeypatch(), Capsys()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(cap.buf):
            have = {"tmp_path": Path(d), "monkeypatch": mp, "capsys": cap}
            try:
                fn(**{p: have[p] for p in inspect.signature(fn).parameters})
            finally:
                for obj, attr, old in reversed(mp.undo):
                    setattr(obj, attr, old)
        print("PASS", name)
