"""axis-title must title a chat once, never again after a resume."""
import importlib.util, io, json, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("axis_title", HERE / "axis-title.py")
at = importlib.util.module_from_spec(spec)
spec.loader.exec_module(at)


def run(ev):
    out = io.StringIO()
    with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(ev))), \
         mock.patch.object(sys, "stdout", out), \
         mock.patch.object(at, "topic", lambda p: "Topic"):
        at.main()
    return out.getvalue()


class T(unittest.TestCase):
    def transcript(self, *lines):
        f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        f.write("\n".join(lines) + "\n")
        f.close()
        return f.name

    def test_new_chat_is_titled(self):
        p = self.transcript('{"type":"user","message":{}}')
        self.assertIn("MX Topic", run({"prompt": "hi", "transcript_path": p}))

    def test_missing_transcript_is_titled(self):
        self.assertIn("MX Topic", run({"prompt": "hi", "transcript_path": "/nonexistent"}))

    def test_resumed_titled_chat_is_left_alone(self):
        p = self.transcript('{"type":"custom-title","customTitle":"MX Old","sessionId":"x"}')
        self.assertEqual("", run({"prompt": "reminder", "transcript_path": p}))

    def test_untitled_chat_with_reply_is_left_alone(self):
        p = self.transcript('{"type":"user"}', '{"parentUuid":null,"type":"assistant","message":{}}')
        self.assertEqual("", run({"prompt": "later", "transcript_path": p}))

    def test_session_title_skips(self):
        self.assertEqual("", run({"prompt": "x", "session_title": "MX A"}))


if __name__ == "__main__":
    unittest.main()
