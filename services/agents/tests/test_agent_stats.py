#!/usr/bin/env python3
"""agent_stats._icons(): which missing icons warn. Run: python3 services/agents/tests/test_agent_stats.py"""
import pathlib, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import agent_stats


class Icons(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name) / "agents"

    def agent(self, name, icon=True):
        d = self.home / name
        d.mkdir(parents=True)
        if icon:
            (d / "icon.svg").write_text("<svg/>\n")

    def icons(self, names):
        """-> (icons, [total= of each skip])"""
        with mock.patch.object(agent_stats, "LEDGER_AGENTS", self.home), \
             mock.patch.object(agent_stats, "AGENT_DIRS", {"coach": self.home / "coach"}), \
             mock.patch.object(agent_stats.errlog, "skip") as skip:
            out = agent_stats._icons(names)
        return out, [c.kwargs["total"] for c in skip.call_args_list]

    def test_ledger_name_without_directory_is_silent(self):
        self.agent("coach"); self.agent("burndown")
        self.assertEqual(self.icons(["burndown", "coach", "lessons"]),
                         ({"burndown": "<svg/>", "coach": "<svg/>"}, []))

    def test_directory_without_icon_warns(self):
        self.agent("coach"); self.agent("burndown", icon=False)
        self.assertEqual(self.icons(["burndown", "coach"]), ({"coach": "<svg/>"}, [2]))

    def test_missing_agents_home_reports_every_name(self):
        self.assertEqual(self.icons(["burndown", "coach", "lessons"]), ({}, [3, 3, 3]))

    def test_exempt_name_does_not_dilute_total_loss(self):
        self.agent("coach", icon=False)   # every icon expected is lost: n == total, so err level
        self.assertEqual(self.icons(["coach", "lessons"]), ({}, [1]))


if __name__ == "__main__":
    unittest.main()
