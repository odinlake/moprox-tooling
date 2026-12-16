"""_keys(): env wins, the key file next, and an HTML bundle answer says so. No network.

Also pull()'s reading of a refusal: a 401/403 on PINNED keys is the old Parse API closing, and the
same code on keys read live from the bundle is not.
"""
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wattbike as w

ENV = ("WATTBIKE_PARSE_APP", "WATTBIKE_PARSE_JSKEY", "WATTBIKE_API")
for k in ENV:
    os.environ.pop(k, None)
tmp = Path(tempfile.mkdtemp())
w.KEYFILE = tmp / "wattbike-parse.json"
calls = []
def fake_get(url, data=None, headers=None):
    calls.append(url)
    return 200, b"<!DOCTYPE html><html><head></head><body><div id=root></div></body></html>"
w._get = fake_get

# 1. no env, no file, bundle is the Hub's HTML shell: the new message, naming the key file
try:
    w._keys(); raise AssertionError("expected RuntimeError")
except RuntimeError as e:
    assert "HTML shell" in str(e) and "not a JS bundle" in str(e) and str(w.KEYFILE) in str(e), e
assert calls == [w.BUNDLE]

# 2. a bundle that still carries the keys is used
w._get = lambda url, data=None, headers=None: (
    200, b'x={parse:{appId:"A1",jsKey:"J1",apiUrl:"https://b.example/v2"}}')
assert w._keys() == ("A1", "J1", "https://b.example/v2", "bundle")

# 3. the key file wins over the bundle, without touching the network
w._get = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network used"))
w.KEYFILE.write_text(json.dumps({"appId": "A2", "jsKey": "J2", "apiUrl": "https://f.example/v2"}))
assert w._keys() == ("A2", "J2", "https://f.example/v2", str(w.KEYFILE))

# 4. env (all three set) wins over the file; a partial env does not
os.environ["WATTBIKE_PARSE_APP"] = "A3"; os.environ["WATTBIKE_PARSE_JSKEY"] = "J3"
assert w._keys()[3] == str(w.KEYFILE)
os.environ["WATTBIKE_API"] = "https://e.example/v2"
assert w._keys() == ("A3", "J3", "https://e.example/v2", "env")
for k in ENV:
    os.environ.pop(k)

# 5. a broken key file is an error, not a silent fall-through to the bundle
w.KEYFILE.write_text("{")
try:
    w._keys(); raise AssertionError("expected RuntimeError")
except RuntimeError as e:
    assert "unreadable" in str(e), e

# 6. pull(): a refusal of keys that were PINNED (env or key file) says the old API is closed and
#    names the next step. This is the branch the 2026-12-14 bundle loss makes likely; nothing
#    else in the repo enters pull(), so without this the diagnostic can be deleted silently.
w._user_id = lambda: "U1"
w._keys = lambda: ("A2", "J2", "https://f.example/v2", str(w.KEYFILE))
asked = []
def refuse(api, app, jsk, where, st=403):
    asked.append((api, app, jsk))
    return st, None
w._query = refuse
try:
    w.pull(tmp / "store"); raise AssertionError("expected RuntimeError")
except RuntimeError as e:
    assert "refused the pinned keys" in str(e), e
    assert str(w.KEYFILE) in str(e) and "403" in str(e), e
    assert "v2.api.wattbike.com" in str(e), e
assert asked == [("https://f.example/v2", "A2", "J2")], asked

# 7. the same refusal on keys read live from the bundle is NOT that diagnosis: the bundle answered,
#    so the claim "Wattbike closed the old API" is unearned and the generic query error stands.
w._keys = lambda: ("A1", "J1", "https://b.example/v2", "bundle")
w._query = lambda api, app, jsk, where: (401, None)
try:
    w.pull(tmp / "store"); raise AssertionError("expected RuntimeError")
except RuntimeError as e:
    assert "refused the pinned keys" not in str(e), e
    assert "RideSession query returned HTTP 401" in str(e), e
print("ok")
