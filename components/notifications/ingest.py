#!/usr/bin/env python3
"""Ingest HA-captured notifications into private-data (month-partitioned, redacted, deduped).

Source: ~/ha-notif/notif.jsonl (Syncthing receive-only mirror of HA /config/notif).
Dest:   private-data/notifications/notif-YYYY-MM.jsonl
Second-pass redaction mirrors the HA automation's deny-list (belt-and-braces).
Dedupe key: (app, post_time). Commits to private-data when new lines land.
"""
import fcntl, json, re, subprocess, sys, time
import urllib.request
from datetime import datetime
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services/lib"))
import errlog  # noqa: E402  — see git(): this program's death was filed at info, git's reason nowhere

SRC = Path.home() / "ha-notif/notif.jsonl"
DEST = Path.home() / "projects/private-data/notifications"
REPO = DEST.parent
# Same name private-data-sync.sh derives (`basename $REPO`-sync.lock), so the two actually pair.
LOCK = f"{REPO.name}-sync.lock"
# This box's own Syncthing: the REST address and API key live in its config (mode 600, mikael).
ST_CONFIG = Path.home() / ".local/state/syncthing/config.xml"
ST_FOLDER = "ha-notif"
ST_TIMEOUT = 3

DENY_PKGS = {
    "io.homeassistant.companion.android",
    "com.google.android.apps.authenticator2", "com.authy.authy",
    "com.beemdevelopment.aegis", "com.azure.authenticator",
    "com.x8bit.bitwarden", "com.bitwarden.authenticator",
    "com.google.android.apps.messaging", "com.android.messaging",
}
OTP = re.compile(
    r"(one[- ]?time|verification|security|login|access)\s*code|\botp\b"
    r"|(code|passcode)\D{0,15}\d{3,8}|\d{3,8}\D{0,15}(code|passcode)|password", re.I)


def git(*args, check=True):
    """Run git in REPO. A checked failure says WHY at err level, then exits 1.

    `capture_output=True` puts git's own sentence in the exception and NOWHERE else:
    CalledProcessError.__str__ repeats only the argv and the exit status, and an uncaught exception
    reaches journald through Python's default excepthook, which writes to stderr with no `<N>`
    prefix — so journald files every line of it at PRIORITY=6.

    Measured on claude-dev 2026-10-05: twelve consecutive runs, 09:15:57..12:00:47Z, died here on
    `commit` exit 128 while the shared tree sat in a stale rebase. Each left 16 info lines and not
    one err record from this program, so `search_logs(priority=3)` showed only systemd's generic
    "Failed to start notif-ingest.service" — and git's fatal sentence, the one fact that identifies
    the rebase as the cause, was captured by this function and then discarded at every level.

    Still exit 1, so the unit-failed incident stays: the point is that the err record now names the
    cause instead of leaving it to be guessed from a neighbouring unit's journal."""
    try:
        return subprocess.run(["git", "-C", str(REPO), *args],
                              check=check, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        said = " ".join((exc.stderr or "").split()) or " ".join((exc.stdout or "").split())
        errlog.die(f"git {' '.join(args)} failed in {REPO} (exit {exc.returncode}): "
                   f"{said or 'git said nothing on either stream'}")


def acquire_sync_lock(timeout=300):
    """flock the lock private-data-sync.sh already takes, so its `git add -A; commit; pull --rebase`
    cannot interleave with ours. Returns the held handle, or None if the sweeper held it throughout.

    The path search mirrors the shell's exactly — /run/lock first, /tmp only if that cannot be opened
    for writing — because two parties that disagree about the path hold two different locks and are
    no more serialised than none at all."""
    fh = None
    for path in (Path("/run/lock") / LOCK, Path("/tmp") / LOCK):
        try:
            fh = open(path, "w")
            break
        except OSError:
            continue
    if fh is None:
        print(f"<3>cannot open {LOCK} in /run/lock or /tmp", file=sys.stderr)
        sys.exit(1)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            if time.monotonic() >= deadline:
                fh.close()
                return None
            time.sleep(0.5)


def pending():
    """True when notifications/ holds work git has not committed — whether this run appended it or an
    earlier run appended it and then died before committing. `--no-optional-locks` keeps this probe
    from taking index.lock itself, which is the very thing we are queueing to avoid touching."""
    r = git("--no-optional-locks", "status", "--porcelain", "--", "notifications", check=False)
    return bool(r.stdout.strip())


def seen_keys():
    keys = set()
    for f in DEST.glob("notif-*.jsonl"):
        for line in f.read_text().splitlines():
            if line.strip():
                e = json.loads(line)
                keys.add((e.get("app"), e.get("post_time")))
    return keys


def is_estate(e):
    """True for a "moprox.*" line: estate data riding the same HA -> Syncthing path (packages in
    private-config-ha: steps and blood-pressure samples, diagnostic probes), not a notification.
    Their own readers (services/health/steps.py, bp.py) take them from SRC."""
    return str(e.get("app") or "").startswith("moprox.")


def src_state():
    """What the mirror looked like to THIS run, as five fields: the whole file, then the
    notification slice of it.

        src_lines src_bytes src_age_s   every line, the file size, seconds since the file's mtime
        notif_lines                     lines that are notifications (not is_estate())
        notif_age_s                     seconds since the newest notification's own `ts`

    `added` counts (app, post_time) keys absent from DEST, so on its own it reads
    `added=0 dropped=0 committed=0` identically for an unchanged mirror, one truncated to zero
    lines and one duplicated-and-reordered: moprox-memory/notif-mirror-unobserved-added-zero.

    SRC is shared. services/health/steps.py and bp.py read it too, and steps-ingest.path and
    bp-ingest.path watch it. Since 2026-12-19 the phone's health samples keep its mtime fresh, so
    `src_age_s` says whether the MIRROR moves and only `notif_age_s` says whether notifications
    arrive: on 2026-12-24 they read 1.7 h and 37 days (i-20261224-071215). The src_ fields kept
    their names and meaning, so older journal lines still compare.

    Read BEFORE the ingest loop, so the fields describe what the program was handed. A large
    `notif_age_s` does not say which link broke; link_state() narrows that down.
    """
    try:
        st = SRC.stat()
    except OSError:
        return "src_lines=- src_bytes=- src_age_s=- notif_lines=- notif_age_s=-"
    now = time.time()
    n = notifs = 0
    newest = None
    for line in SRC.read_text().splitlines():
        if not line.strip():
            continue
        n += 1
        e = json.loads(line)    # a bad line raises here exactly as it would in main()'s loop
        if is_estate(e):
            continue
        notifs += 1
        try:
            t = datetime.fromisoformat(e["ts"]).timestamp()
        except (KeyError, TypeError, ValueError) as exc:
            errlog.skip("ingest.py: ts of a notification line, for notif_age_s", exc)
            continue
        newest = t if newest is None else max(newest, t)
    age = "-" if newest is None else int(now - newest)
    return (f"src_lines={n} src_bytes={st.st_size} src_age_s={int(now - st.st_mtime)} "
            f"notif_lines={notifs} notif_age_s={age}")


def _st_get(base, key, path):
    """One GET against the local Syncthing REST API. ProxyHandler({}) because the box has an ambient
    http_proxy, and 127.0.0.1 must not be sent through it."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(base + path, headers={"X-API-Key": key})
    with opener.open(req, timeout=ST_TIMEOUT) as r:
        return json.load(r)


def link_state():
    """What this box's Syncthing says about the HA link and the ha-notif folder, as four fields.

    Needs nothing from HA: the local Syncthing already knows what HA last announced it holds.

        st_conn    1|0  the HA device (the folder's device that is not this box) is connected
        st_need    needBytes: bytes HA has announced that this box has not pulled
        st_global  globalBytes: size of the newest announced version of the whole FOLDER
        st_state   the folder's state HERE: idle|scanning|syncing|cleaning|error|sync-waiting ...,
                   or `not-running` for Syncthing's empty state, which it reports for a folder it
                   is not running -- paused in the GUI, or stopped by the folder's own error.

    How to read them beside src_state()'s fields when `notif_age_s` is large:

    - st_state=not-running: this box's Syncthing is not running the folder at all, and st_need and
      st_global are then NOT measurements -- see below. The fault is HERE, on claude-dev, and the
      reason (paused, or the folder's error) is in Syncthing's own journal and GUI.
    - st_conn=1, st_need=0 and a running st_state: this box holds everything HA has announced, so
      the break is ABOVE Syncthing -- the tablet or the HA automation. Those two still cannot be
      told apart from here.
    - st_need>0: HA has bytes this box has not pulled. The fault is the pull on claude-dev.
    - st_conn=0: the link is down, and nothing can be said about what HA holds.

    Why st_state is read first. For a folder it is not running, Syncthing answers db/status with
    HTTP 200 and the ZERO VALUE of every count -- it never opens the database ("For API backwards
    compatibility (SyncTrayzor needs it) an empty folder summary is returned for not running
    folders", v1.29.5 lib/model/folder_summary.go, the version claude-dev runs). So the st_need=0
    of a paused folder is a struct default and not "nothing is missing", and its st_global=0 is not
    the folder's size. Without st_state a paused folder's line is `st_conn=1 st_need=0 st_global=0`
    -- byte-identical to a running and genuinely empty one -- and the rule above would send a
    reader ABOVE Syncthing for a fault below it.

    Do NOT compare st_global with src_bytes: the folder also holds the health backfill files, so
    the two differ on a healthy link. st_need=0 on a RUNNING folder is the "nothing missing" test.

    One caveat, and what lifts it. st_need and st_global rest on what HA's Syncthing last ANNOUNCED,
    so by themselves they show a stopped HA-side scanner exactly as they show a quiet tablet. But
    since 2026-12-19 SRC has a second writer: the is_estate() lines (phone step and blood-pressure
    samples), appended on HA to the same file in the same folder. So `src_age_s` is the age of the
    newest HA append that came all the way: HA append -> HA scan -> link -> local write.

    - `notif_age_s` far larger than `src_age_s`, and src_lines > notif_lines: scanner, link and
      local write all worked AFTER the last notification. What remains is the tablet, or an HA
      automation or sensor specific to notifications.
    - `src_age_s` as old as `notif_age_s`: nothing has come through since, and the caveat stands.

    Estate lines arrive a few times a day, with overnight gaps of hours: compare the two ages in
    hours and days, never minutes. Evidence: moprox-memory/notif-second-writer-kills-syncthing-leg.

    Never fails or holds up the ingest: any failure to read Syncthing (config unreadable, refused,
    timeout, bad JSON, no HA device on the folder) is one warn naming the reason and `-` in all
    four fields. The API key is sent in a header and is never part of a message: the exception
    text of a failed GET carries the reason and not the request headers."""
    try:
        gui = ET.parse(ST_CONFIG).getroot().find("gui")
        key, addr = gui.findtext("apikey"), gui.findtext("address")
        if not key or not addr:
            raise ValueError(f"no gui apikey/address in {ST_CONFIG}")
        base = f"http://{addr}"
        me = _st_get(base, key, "/rest/system/status")["myID"]
        folder = _st_get(base, key, f"/rest/config/folders/{ST_FOLDER}")
        peers = [d["deviceID"] for d in folder["devices"] if d["deviceID"] != me]
        if len(peers) != 1:
            raise ValueError(f"folder {ST_FOLDER} has {len(peers)} devices besides this box, want 1")
        conn = _st_get(base, key, "/rest/system/connections")["connections"][peers[0]]["connected"]
        status = _st_get(base, key, f"/rest/db/status?folder={ST_FOLDER}")
        return (f"st_conn={1 if conn else 0} st_need={int(status['needBytes'])} "
                f"st_global={int(status['globalBytes'])} "
                # "" is what v1.29.5 reports for a folder it is not running; printed bare it would
                # be a trailing `st_state=`, read as a missing value rather than as the news it is.
                f"st_state={status['state'] or 'not-running'}")
    except Exception as exc:
        errlog.warn(f"ingest.py: Syncthing link state unreadable ({ST_FOLDER})", exc)
        return "st_conn=- st_need=- st_global=- st_state=-"


def main():
    src = f"{src_state()} {link_state()}"
    if not SRC.exists():
        # Was a bare `sys.exit(0)`: the mirror vanishing was indistinguishable in the journal from
        # a run with nothing to do, because it did not even print an `added=` line. errlog exists
        # for exactly this shape. warn, not err: Syncthing has not created the file yet on a fresh
        # box either, and that is expected-but-notable rather than broken.
        errlog.warn(f"notification mirror absent: {SRC}")
        print(f"added=0 dropped=0 committed=0 {src}")
        sys.exit(0)
    seen = seen_keys()
    added, dropped = 0, 0
    for line in SRC.read_text().splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        key = (e.get("app"), e.get("post_time"))
        if key in seen:
            continue
        seen.add(key)
        if is_estate(e):    # never enters this archive
            continue
        body = f"{e.get('title') or ''} {e.get('text') or ''}"
        if e.get("app") in DENY_PKGS or OTP.search(body):
            dropped += 1
            continue
        month = (e.get("ts") or "")[:7] or "unknown"
        with open(DEST / f"notif-{month}.jsonl", "a") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
        added += 1
    # NOT `if added:` — the append above is durable before the commit, so a run that died in git left
    # its line on disk, and every later run then saw it via seen_keys() and computed added=0. Under
    # the old guard that orphan was never staged by this program again; it reached git only when some
    # unrelated later append made added>0 and the unconditional `git add` swept it up. Asking git what
    # is uncommitted instead of asking ourselves what we just wrote makes the next run the retry.
    committed = 0
    if pending():
        fh = acquire_sync_lock()
        if fh is None:
            # Contention is not a failure: the work is on disk and pending() will still be true in
            # 15 min. Exiting 1 here is what turned a lost sub-second race into a unit-failed incident.
            print(f"added={added} dropped={dropped} committed=0 busy=1 {src}")
            return
        try:
            git("add", "notifications")
            numstat = git("diff", "--cached", "--numstat", "--", "notifications").stdout
            committed = sum(int(c) for c, *_ in (l.split("\t") for l in numstat.splitlines())
                            if c.isdigit())
            if committed:
                git("commit", "-q", "-m", f"notifications: ingest {committed} new")
        finally:
            fh.close()
    # committed counts what git is actually recording, not what this run appended; the two differ
    # exactly when an earlier run's orphan is being swept up with it. Keeping the message equal to the
    # insertions preserves `git log --numstat` mismatch as a clean detector of an unhandled write.
    print(f"added={added} dropped={dropped} committed={committed} {src}")


if __name__ == "__main__":
    main()
