#!/usr/bin/env python3
"""ingest.link_state(): the four Syncthing fields, and that no failure of Syncthing reaches the ingest.

    python3 components/notifications/test_link_state.py

Hermetic: the config path points into a temp dir and urllib's opener is replaced, so nothing here
talks to 127.0.0.1:8384. It has to pass on a box with no Syncthing at all.
"""
import contextlib
import io
import json
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ingest

KEY = "SECRETKEY0123456789"
ME, HA = "ME-AAAAAAA", "HA-BBBBBBB"
results = []
seen = []          # (url, X-API-Key header, proxies handed to build_opener, timeout)


def case(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + f"{name}: got {got!r} want {want!r}")


def good(connected=True, need=0, glob=1782774, state="idle"):
    """`state` is db/status's own `state`, which Syncthing always sends. It is "" for a folder this
    box is not RUNNING -- paused, or stopped by the folder's own error -- and then every count in
    the summary is the struct's zero value, because it never opens the database (v1.29.5
    lib/model/folder_summary.go: "an empty folder summary is returned for not running folders").
    So not_running() below is the shape of a real 200, not of a failure."""
    return {
        "/rest/system/status": {"myID": ME},
        "/rest/config/folders/ha-notif": {"devices": [{"deviceID": HA}, {"deviceID": ME}]},
        "/rest/system/connections": {"connections": {HA: {"connected": connected}}},
        "/rest/db/status?folder=ha-notif": {"needBytes": need, "globalBytes": glob,
                                            "state": state},
    }


def not_running():
    return good(need=0, glob=0, state="")


def install(answers):
    """answers: path -> JSON-able value, raw bytes, or an exception to raise."""
    class Opener:
        def __init__(self, proxies):
            self.proxies = proxies

        def open(self, req, timeout=None):
            path = req.full_url.split("127.0.0.1:1", 1)[1]
            seen.append((req.full_url, req.get_header("X-api-key"), self.proxies, timeout))
            a = answers[path]
            if isinstance(a, Exception):
                raise a
            return io.BytesIO(a if isinstance(a, bytes) else json.dumps(a).encode())

    def build_opener(*handlers):
        proxies = [h.proxies for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        return Opener(proxies[0] if proxies else None)

    urllib.request.build_opener = build_opener


def run():
    """link_state() with stderr captured -> (fields, stderr text)."""
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        out = ingest.link_state()
    return out, buf.getvalue()


DASH = "st_conn=- st_need=- st_global=- st_state=-"

with tempfile.TemporaryDirectory() as tmp:
    cfg = Path(tmp) / "config.xml"
    cfg.write_text(f"<configuration><gui enabled='true'><address>127.0.0.1:1</address>"
                   f"<apikey>{KEY}</apikey></gui></configuration>")
    ingest.ST_CONFIG = cfg

    install(good())
    out, err = run()
    case("healthy link", out, "st_conn=1 st_need=0 st_global=1782774 st_state=idle")
    case("healthy link warns nothing", err, "")
    case("four GETs", len(seen), 4)
    case("every GET carries the key in the header", {s[1] for s in seen}, {KEY})
    case("every GET bypasses the ambient proxy", [s[2] for s in seen], [{}] * 4)
    case("every GET has a timeout", {s[3] for s in seen}, {ingest.ST_TIMEOUT})
    case("key is in no URL", any(KEY in s[0] for s in seen), False)

    install(good(connected=False, need=4096, glob=1786870, state="syncing"))
    case("link down, bytes un-pulled", run()[0],
         "st_conn=0 st_need=4096 st_global=1786870 st_state=syncing")

    # A folder this box is not running answers 200 with every count zeroed, so st_need=0 there is a
    # struct default and not "nothing is missing". Without st_state the line is the one a running
    # and genuinely empty folder prints, and the docstring's rule sends a reader ABOVE Syncthing
    # for a fault below it.
    install(not_running())
    out, err = run()
    case("folder not running -> says so", out, "st_conn=1 st_need=0 st_global=0 st_state=not-running")
    case("folder not running is a clean 200, not a warn", err, "")
    install(good(need=0, glob=0))
    case("running and genuinely empty is a DIFFERENT line", run()[0],
         "st_conn=1 st_need=0 st_global=0 st_state=idle")

    a = good()
    a["/rest/db/status?folder=ha-notif"] = {"needBytes": 0, "globalBytes": 1782774}
    install(a)
    out, err = run()
    case("db/status without a state -> dashes, not a guess", out, DASH)
    case("db/status without a state -> one warn", err.count("\n"), 1)

    a = good()
    a["/rest/system/connections"] = ConnectionRefusedError(111, "Connection refused")
    install(a)
    out, err = run()
    case("refused -> dashes", out, DASH)
    case("refused -> one warn, at warning level", (err.count("\n"), err.startswith("<4>")), (1, True))
    case("refused -> the warn names the reason", "Connection refused" in err, True)
    case("the warn does not carry the key", KEY in err, False)

    a = good()
    a["/rest/db/status?folder=ha-notif"] = TimeoutError("timed out")
    install(a)
    case("timeout -> dashes", run()[0], DASH)

    a = good()
    a["/rest/system/status"] = b"<html>not json"
    install(a)
    out, err = run()
    case("bad JSON -> dashes", out, DASH)
    case("bad JSON -> one warn", err.count("\n"), 1)

    a = good()
    a["/rest/config/folders/ha-notif"] = {"devices": [{"deviceID": ME}]}
    install(a)
    case("folder shared with nobody -> dashes", run()[0], DASH)

    a = good()
    a["/rest/system/connections"] = {"connections": {}}
    install(a)
    case("HA device absent from connections -> dashes", run()[0], DASH)

    install(good())
    ingest.ST_CONFIG = Path(tmp) / "absent.xml"
    before = len(seen)
    out, err = run()
    case("config unreadable -> dashes", out, DASH)
    case("config unreadable -> one warn, no GET", (err.count("\n"), len(seen) - before), (1, 0))

    cfg.write_text("<configuration><gui><address>127.0.0.1:1</address></gui></configuration>")
    ingest.ST_CONFIG = cfg
    case("config without an apikey -> dashes", run()[0], DASH)

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
