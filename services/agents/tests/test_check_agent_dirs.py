#!/usr/bin/env python3
"""check_agent_dirs.check(): what breaks the agent-is-its-directory rule.
Run: python3 services/agents/tests/test_check_agent_dirs.py"""
import pathlib, sys, tempfile, unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import check_agent_dirs as c


class Check(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.agent = self.root / "coach"
        self.agent.mkdir()

    def write(self, claude_md, files=None):
        (self.agent / "CLAUDE.md").write_text(claude_md)
        for name, body in (files or {}).items():
            (self.agent / name).write_text(body)

    def test_clean_dir_passes(self):
        self.write("Persona.\n\n@notebook.md\n\nMail me at x@odinlake.net, see `@not-an-import.md`.\n",
                   {"notebook.md": "notes"})
        self.assertEqual(c.check(self.agent), [])

    def test_symlink_outside_is_flagged(self):
        outside = self.root / "elsewhere.md"
        outside.write_text("x")
        (self.agent / "notebook.md").symlink_to(outside)
        self.write("@notebook.md\n")
        self.assertIn("symlink", c.check(self.agent)[0])

    def test_trailing_dot_missing_and_oversize(self):
        (self.agent / "big.md").write_text("x" * (c.MAX_CHARS + 1))
        self.write("Read @training-context.md. Then @big.md and @gone.md\n")
        (self.agent / "training-context.md").write_text("x")
        got = " | ".join(c.check(self.agent))
        self.assertIn("training-context.md is followed by '.'", got)
        self.assertIn("big.md is %d chars" % (c.MAX_CHARS + 1), got)
        self.assertIn("gone.md does not exist", got)

    def test_stray_notebook_is_flagged(self):
        self.write("@notebook.md\n", {"notebook.md": "x", "cook-notebook.md": "old", "notebook-archive.md": "a"})
        self.assertEqual(c.check(self.agent),
                         ["cook-notebook.md looks like a stray notebook; the notebook is notebook.md"])

    def test_an_import_inside_an_imported_file_is_checked(self):
        """Claude Code loads an imported file's own imports; agents/dev/notebook.md carried an
        absent @dev-memory.md and this check said the directory was clean."""
        (self.root / "shared.md").write_text("x")
        self.write("@notebook.md\n", {"notebook.md": "See @gone.md and @../shared.md\n"})
        got = " | ".join(c.check(self.agent))
        self.assertIn("@gone.md does not exist (in notebook.md)", got)
        self.assertIn("@../shared.md is outside the agent directory", got)

    def test_an_import_cycle_terminates(self):
        self.write("@a.md\n", {"a.md": "Back to @CLAUDE.md and @a.md itself.\n"})
        self.assertEqual(c.check(self.agent), [])

    def test_dir_without_claude_md_is_skipped(self):
        self.assertEqual(c.check(self.root), [])


if __name__ == "__main__":
    unittest.main()
