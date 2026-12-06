import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gdrive as g

assert g.parse_ref("https://drive.google.com/drive/folders/19tVRBUzOXCMdmHcurHYMCg2Ymd1KnJsZ?usp=x") == ("id", "19tVRBUzOXCMdmHcurHYMCg2Ymd1KnJsZ")
assert g.parse_ref("https://drive.google.com/file/d/1XeJDnfa0YxBw8rB4yAXvCoTcj-pZoApx/view") == ("id", "1XeJDnfa0YxBw8rB4yAXvCoTcj-pZoApx")
assert g.parse_ref("19tVRBUzOXCMdmHcurHYMCg2Ymd1KnJsZ") == ("id", "19tVRBUzOXCMdmHcurHYMCg2Ymd1KnJsZ")
assert g.parse_ref("/Properties/10 Croft Road") == ("path", "root", ["Properties", "10 Croft Road"])
assert g.parse_ref("/") == ("path", "root", [])
assert g.parse_ref("inbox") == ("path", g.AGENT_ROOT, ["inbox"])
assert g.parse_ref("articles/2026") == ("path", g.AGENT_ROOT, ["articles", "2026"])
# a long plain folder name is a path, not an id, when it has a dot or a slash; a short one always is
assert g.parse_ref("statements-and-letters.2026")[0] == "path"
assert g.CHUNK % (256 * 1024) == 0
print("ok")
