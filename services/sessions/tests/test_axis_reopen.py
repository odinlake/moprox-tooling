#!/usr/bin/env python3
"""axis-reopen.py and axis-chat-launch.sh against a fake Axis: temp state, a stub svcctl and claude."""
import importlib.util, json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]


class Case(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        for d in ("state", "proj", "sessions"):
            (self.t / d).mkdir()
        self.calls = self.t / "calls"
        stub = self.t / "stub"
        stub.write_text(f'#!/bin/sh\necho "$0 $@" >> {self.calls}\n')
        stub.chmod(0o755)
        os.environ.update(AXIS_STATE=str(self.t / "state"), AXIS_PROJ=str(self.t / "proj"),
                          AXIS_SESSIONS=str(self.t / "sessions"), AXIS_CGROUP=str(self.t / "procs"),
                          AXIS_LOG=str(self.t / "axis.log"), AXIS_SVCCTL=str(stub))
        spec = importlib.util.spec_from_file_location("axis_reopen", HERE / "axis-reopen.py")
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.sent = []
        self.m.notify = self.sent.append

    def server(self, env, chats):
        (self.t / "axis.log").write_text(f"old environment=env_STALE\nScript started on x\n"
                                         f"https://claude.ai/code?environment={env}\n" if env else
                                         "old environment=env_STALE\nScript started on x\n")
        (self.t / "procs").write_text("\n".join(str(i) for i in range(len(chats) + 1)))
        for i, (sid, name, age_days) in enumerate(chats):
            (self.t / "sessions" / f"{i}.json").write_text(json.dumps({"sessionId": sid, "name": name}))
            tx = self.t / "proj" / f"{sid}.jsonl"
            tx.write_text('{"type":"custom-title","customTitle":"%s"}\n' % name)
            os.utime(tx, (time.time() - age_days * 86400,) * 2)

    def test_same_environment_reopens_nothing(self):
        self.server("env_A", [("s1", "MX One", 0)])
        self.assertEqual(self.m.snapshot(), 0)
        self.assertEqual(self.m.check(), 0)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.sent, [])

    def test_new_environment_reopens_recent_chats_once(self):
        self.server("env_A", [("s1", "MX One", 1), ("s2", "MX Old", 40)])
        self.m.snapshot()
        self.server("env_B", [])
        self.assertEqual(self.m.check(), 0)
        calls = self.calls.read_text()
        self.assertIn("enable --now moprox-axis-chat@s1.service", calls)
        self.assertNotIn("@s2", calls)                       # older than RECENT_DAYS: listed, not reopened
        self.assertEqual((self.t / "state/axis-chat/s1.name").read_text(), "MX One (reopened)")
        self.assertIn("MX Old", self.sent[0])
        self.assertEqual(self.m.load()["env"], "env_B")
        self.calls.unlink()
        self.assertEqual(self.m.check(), 0)                  # a second start on env_B does nothing
        self.assertFalse(self.calls.exists())

    def test_snapshot_before_the_new_server_reports_keeps_the_lost_chats(self):
        self.server("env_A", [("s1", "MX One", 1)])
        self.m.snapshot()
        self.server(None, [])                                # restarted, environment not printed yet
        self.m.snapshot()
        self.server("env_B", [])
        self.m.snapshot()                                    # the hourly timer beats `check`
        self.assertEqual([c["sid"] for c in self.m.load()["chats"]], ["s1"])

    def test_launcher_forks_first_then_resumes_the_fork(self):
        self.server("env_A", [("s1", "MX One", 1)])
        d = self.t / "state/axis-chat"
        d.mkdir()
        (d / "s1.name").write_text("MX One (reopened)")
        env = {**os.environ, "CLAUDE": os.environ["AXIS_SVCCTL"], "AXIS_DIR": str(self.t)}
        run = lambda: subprocess.run([str(HERE / "axis-chat-launch.sh"), "s1"], env=env, check=True)
        run()
        new = (d / "s1.session").read_text().strip()
        self.assertIn(f"--resume s1 --fork-session --session-id {new}", self.calls.read_text())
        run()                                                # the fork wrote no transcript: fork again
        new2 = (d / "s1.session").read_text().strip()
        self.assertNotEqual(new, new2)
        (self.t / "proj" / f"{new2}.jsonl").write_text("x\n")
        run()
        self.assertTrue(self.calls.read_text().strip().endswith(f"--resume {new2}"))

    def test_reap_stops_an_idle_reopened_chat(self):
        d = self.t / "state/axis-chat"
        d.mkdir()
        (d / "s1.name").write_text("MX One (reopened)")
        (d / "s1.session").write_text("n1\n")
        tx = self.t / "proj/n1.jsonl"
        tx.write_text("x\n")
        self.m.reap()
        self.assertFalse(self.calls.exists())
        os.utime(tx, (time.time() - 15 * 86400,) * 2)
        self.m.reap()
        self.assertIn("disable --now moprox-axis-chat@s1.service", self.calls.read_text())
        self.assertEqual(self.m.reopened(), set())


if __name__ == "__main__":
    unittest.main()
