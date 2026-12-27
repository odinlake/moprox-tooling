"""dev-handoff: the nightly (lean) note carries the session's own steps from the previous note on
purpose, whatever the timing; a full rollover handoff is built exactly as before. No claude call."""
import datetime, importlib.util, io, json, os, sys, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dev_handoff", HERE / "dev-handoff.py")
dh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dh)

LEAN_NOTE = "## Unfinished from the last day\n- check the crawl"
FULL_NOTE = "## What was being worked on\n- check the crawl\n## Open items\n- x"
START = dh.START_PROMPT + " (previous thread x).\n\n---- UNFINISHED FROM THE LAST DAY ----\n- check the crawl"


class T(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.src, self.dst = Path(d.name, "t.jsonl"), Path(d.name, "dev.handoff.md")
        self.given = []

    def rows(self, *texts):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.src.write_text("".join(json.dumps({"type": "user", "timestamp": now,
                                                "message": {"content": t}}) + "\n" for t in texts))

    def note(self, text, days=0):
        self.dst.write_text(text)
        t = (datetime.datetime.now() - datetime.timedelta(days=days)).timestamp()
        os.utime(self.dst, (t, t))

    def main(self, lean=True, fail=False):
        """Run main() with summarise() stubbed -> what the file holds afterwards."""
        def stub(text):
            self.given.append(text)
            if fail:
                raise RuntimeError("no model")
            return "SUMMARY"
        with mock.patch.object(dh, "LEAN", lean), mock.patch.object(dh, "summarise", stub), \
             mock.patch.object(sys, "argv", ["x", str(self.src), str(self.dst)]), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            dh.main()
        return self.dst.read_text()

    def test_start_prompt_left_out_in_lean_only(self):
        self.rows(START, "hello")
        with mock.patch.object(dh, "LEAN", True):
            self.assertEqual("USER: hello", dh.conversation(self.src))
        with mock.patch.object(dh, "LEAN", False):
            self.assertEqual(f"USER: {START}\n\nUSER: hello", dh.conversation(self.src))

    def test_previous_note_from_a_lean_file(self):
        self.note(LEAN_NOTE, days=5)
        day = datetime.date.today() - datetime.timedelta(days=5)
        self.assertEqual((LEAN_NOTE, day), dh.previous_note(self.dst))

    def test_previous_note_ignored(self):
        self.assertEqual(("", None), dh.previous_note(self.dst))              # missing
        for text, days in ((FULL_NOTE, 0), ("", 0), (LEAN_NOTE, 6),
                           ("## Unfinished from the last day\nNothing in progress.", 0)):
            self.note(text, days)
            self.assertEqual(("", None), dh.previous_note(self.dst), (text, days))

    def test_distiller_gets_note_and_date(self):
        self.rows(START, "hello")
        self.note(LEAN_NOTE, days=2)
        self.assertEqual("SUMMARY\n", self.main())
        today = datetime.date.today()
        self.assertIn(f"Today is {today}.", self.given[0])
        self.assertIn(f"---- PREVIOUS NOTE (written {today - datetime.timedelta(days=2)}) ----\n{LEAN_NOTE}",
                      self.given[0])
        self.assertEqual(1, self.given[0].count("check the crawl"))

    def test_empty_window_still_applies_the_rules_to_the_note(self):
        self.rows(START)
        self.note(LEAN_NOTE)
        self.assertEqual("SUMMARY\n", self.main())
        self.assertIn(LEAN_NOTE, self.given[0])

    def test_both_empty_calls_no_model(self):
        self.rows(START)
        self.assertTrue(self.main().startswith("Nothing in progress."))
        self.assertEqual([], self.given)

    def test_failed_summary_keeps_the_note_for_the_next_night(self):
        self.rows("hello")
        self.note(LEAN_NOTE)
        self.assertIn("USER: hello", self.main(fail=True))
        self.assertIn("check the crawl", dh.previous_note(self.dst)[0])

    def test_pull_request_rule_is_for_dev_only(self):
        for agent, there in ((None, True), ("dev", True), ("bard", False)):
            env = {"MOPROX_HANDOFF_AGENT": agent} if agent else {}
            with mock.patch.dict(os.environ, env):
                if not agent:
                    os.environ.pop("MOPROX_HANDOFF_AGENT", None)
                m = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(m)
            self.assertEqual(there, "open pull request" in m.ASK_LEAN, agent)
            self.assertIn("for this section.\n" + ("An open" if there else "## Carried over"), m.ASK_LEAN)
            self.assertIn(m.LEAN_HEADING, m.ASK_LEAN)

    def test_full_mode_ignores_the_file(self):
        self.rows(START, "hello")
        self.note(LEAN_NOTE)
        self.main(lean=False)
        self.assertEqual([f"USER: {START}\n\nUSER: hello"], self.given)


if __name__ == "__main__":
    unittest.main()
