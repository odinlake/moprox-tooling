#!/usr/bin/env python3
"""axis-reopen.py: bring MX Axis Mundi's chats back after an outage the server cannot bridge itself.

A restarted `claude remote-control` server brings back every chat it was serving, but only within
about four hours of the stop (docs: remote-control, "Resume sessions after stopping the server").
After a longer outage it registers a NEW environment, and every chat that was open shows in the app
as "Couldn't start session. The environment for this session was deleted, so it can't be restored".
That is what the box being off from 2026-12-22 05:19 to 2026-12-23 18:54 did (env_01RRHB... became
env_016u7v...); the 15-minute restart of 2026-12-15 kept its environment and its chats.

The transcripts are on disk, so a dead chat can be reopened as its own Remote Control session:
`claude --resume <id> --fork-session --remote-control <title>`, run by moprox-axis-chat@<id>.service.
It appears in the app as "<title> (reopened)" with the whole history. This script decides when.

    axis-reopen.py snapshot   record which chats are open on Axis now (hourly, and at stop)
    axis-reopen.py check      at Axis start: if the environment changed, reopen the recorded chats
    axis-reopen.py reap       stop reopened chats that have been idle for IDLE_DAYS
    axis-reopen.py open X     reopen one chat by session id or by words from its title
    axis-reopen.py list       show the snapshot and the reopened chats
"""
import json, os, re, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog

HOME     = Path.home()
STATE    = Path(os.environ.get("AXIS_STATE", HOME / ".local/state/moprox-dev"))
SNAP     = STATE / "axis-open.json"
CHATS    = STATE / "axis-chat"                      # <id>.name, <id>.session (axis-chat-launch.sh)
LOG      = Path(os.environ.get("AXIS_LOG", STATE / "axis.log"))
PROJ     = Path(os.environ.get("AXIS_PROJ", HOME / ".claude/projects/-home-mikael-projects-private-data-agents-axis"))
SESSIONS = Path(os.environ.get("AXIS_SESSIONS", HOME / ".claude/sessions"))
CGROUP   = Path(os.environ.get("AXIS_CGROUP", "/sys/fs/cgroup/system.slice/moprox-axis.service/cgroup.procs"))
SVCCTL   = os.environ.get("AXIS_SVCCTL", "/usr/local/bin/svcctl")
MAX_OPEN    = 6       # each reopened chat is its own claude process; the box has 5.8 GB
RECENT_DAYS = 21      # a chat untouched for longer is not reopened automatically (`open` still can)
IDLE_DAYS   = 14      # a reopened chat untouched this long is stopped; its transcript stays
TAIL        = 400_000
UNIT        = "moprox-axis-chat@%s.service"


def say(msg):
    print("axis-reopen: " + msg, flush=True)


def environment():
    """The environment id the running server registered: the last one printed since the log's last
    'Script started' header (script -a appends one per start), so a line left by the previous run is
    never read as the current one. None while the new server has not printed it yet."""
    try:
        with LOG.open("rb") as f:
            f.seek(max(0, LOG.stat().st_size - TAIL))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    text = text[text.rfind("Script started on") + 1:] if "Script started on" in text else text
    hits = re.findall(r"environment=(env_[A-Za-z0-9]+)", text)
    return hits[-1] if hits else None


def open_chats():
    """Chats the server is serving: its child processes, named by Claude Code's own per-process
    record. The pre-created empty session has no transcript and is left out."""
    out = []
    for pid in CGROUP.read_text().split():
        try:
            rec = json.loads((SESSIONS / f"{pid}.json").read_text())
        except (OSError, ValueError):
            continue        # benign: not a chat process, or it exited between listing and reading
        sid = rec.get("sessionId")
        tx = PROJ / f"{sid}.jsonl"
        if sid and tx.exists():
            out.append({"sid": sid, "name": rec.get("name") or sid[:8], "last": int(tx.stat().st_mtime)})
    return out


def load():
    try:
        return json.loads(SNAP.read_text())
    except (OSError, ValueError):
        return {}


def save(env, chats):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = SNAP.with_suffix(".tmp")
    tmp.write_text(json.dumps({"ts": int(time.time()), "env": env, "chats": chats}, indent=1))
    tmp.replace(SNAP)


def snapshot():
    """Only `check` may move the snapshot to a new environment: a snapshot taken after a long
    outage but before `check` ran would replace the list of dead chats with the empty new server."""
    old = load()
    env = environment()
    try:
        chats = open_chats()
    except OSError:
        say("Axis is not running; snapshot left as it is")
        return 0
    if not env:
        # A server that has just started and not yet printed its environment: its (empty) chat list
        # must not be filed under the old environment, where it would erase the chats to reopen.
        say("the server's environment id is not in the log tail; snapshot left as it is")
        return 0
    if old.get("env") and env != old["env"]:
        say(f"environment changed ({old['env']} -> {env}) and check has not handled it; snapshot kept")
        return 0
    save(env, chats)
    say(f"{len(chats)} chat(s) open on {env}")
    return 0


def reopened():
    return {p.stem for p in CHATS.glob("*.name")} if CHATS.is_dir() else set()


def start(sid, name):
    CHATS.mkdir(parents=True, exist_ok=True)
    (CHATS / f"{sid}.name").write_text(name if name.endswith("(reopened)") else f"{name} (reopened)")
    subprocess.run([SVCCTL, "enable", "--now", UNIT % sid], check=True, capture_output=True, text=True)


def notify(text):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "forward"))
    import tg
    tg.send(text, agent="axis")


def check():
    env = None
    for _ in range(60):                             # the server prints its environment within seconds
        env = environment()
        if env:
            break
        time.sleep(2)
    if not env:
        errlog.die("axis-reopen: the Axis server printed no environment id within 120 s; nothing checked")
    old = load()
    if not old.get("env"):
        save(env, open_chats())
        say(f"first snapshot on {env}")
        return 0
    if old["env"] == env:
        say(f"same environment {env}: the server kept its chats")
        return 0
    cutoff = time.time() - RECENT_DAYS * 86400
    done = reopened()
    lost = sorted((c for c in old.get("chats", []) if c["sid"] not in done), key=lambda c: -c["last"])
    # MAX_OPEN bounds the claude processes alive at once, so the chats a previous environment change
    # reopened take their seats: they run until `reap` (IDLE_DAYS), outside the Axis server, and so
    # are not in the snapshot this event reads. Without this, a second change inside those days
    # starts MAX_OPEN more on top of them. What is left over is reported as before.
    todo = [c for c in lost if c["last"] >= cutoff][:max(0, MAX_OPEN - len(done))]
    opened, failed = [], []
    for c in todo:
        try:
            start(c["sid"], c["name"])
            opened.append(c)
        except (OSError, subprocess.CalledProcessError) as e:
            errlog.err(f"axis-reopen: could not reopen {c['sid']} ({c['name']})", e)
            failed.append(c)
    left = [c for c in lost if c not in opened]
    say(f"environment changed {old['env']} -> {env}: {len(lost)} chat(s) lost, {len(opened)} reopened")
    if lost:
        lines = [f"MX Axis Mundi was down too long to keep its chats ({len(lost)} were open)."]
        if opened:
            lines.append("Reopened with their history, as new entries in the app:")
            lines += [f"- {c['name']} (reopened)" for c in opened]
        if left:
            lines.append("Not reopened (older, over the limit, or failed). Ask any agent to reopen one:")
            lines += [f"- {c['name']}" for c in left]
        lines.append("The old entries will keep showing an error; archive them.")
        try:
            notify("\n".join(lines))
        except BaseException as e:                  # tg.creds() exits with its reason; report it
            errlog.err("axis-reopen: Telegram notice failed", e)
    if failed:
        return 1                                    # snapshot kept, so the next start tries again
    save(env, open_chats())
    return 0


def reap():
    cutoff = time.time() - IDLE_DAYS * 86400
    for sid in sorted(reopened()):
        try:
            new = (CHATS / f"{sid}.session").read_text().strip()
            last = (PROJ / f"{new}.jsonl").stat().st_mtime
        except OSError:
            continue                                # not started yet; the launcher writes both
        if last < cutoff:
            try:
                subprocess.run([SVCCTL, "disable", "--now", UNIT % sid], check=True, capture_output=True, text=True)
            except (OSError, subprocess.CalledProcessError) as e:
                errlog.err(f"axis-reopen: could not stop idle reopened chat {sid}", e)
                continue
            for suffix in (".name", ".session"):
                (CHATS / f"{sid}{suffix}").rename(CHATS / f"{sid}{suffix}.closed")
            say(f"stopped reopened chat {sid}: idle for {IDLE_DAYS} days")
    return 0


def title(tx):
    """A transcript's latest title: Claude Code appends a custom-title record on every change."""
    name = None
    with tx.open(errors="replace") as f:
        for line in f:
            if '"custom-title"' in line:
                try:
                    name = json.loads(line).get("customTitle") or name
                except ValueError:
                    pass                            # benign: a title record cut by a crash
    return name


def open_one(arg):
    tx = PROJ / f"{arg}.jsonl"
    if tx.exists():
        hits = [(arg, title(tx) or arg[:8])]
    else:
        words = arg.lower().split()
        hits = []
        for p in sorted(PROJ.glob("*.jsonl"), key=lambda p: -p.stat().st_mtime):
            t = title(p)
            if t and all(w in t.lower() for w in words):
                hits.append((p.stem, t))
    if len(hits) != 1:
        say(f"{len(hits)} chats match {arg!r}" + "".join(f"\n  {s}  {t}" for s, t in hits[:15]))
        return 1
    sid, name = hits[0]
    if sid in reopened():
        say(f"{name} is already reopened ({UNIT % sid})")
        return 0
    start(sid, name)
    say(f"reopened {name} as {UNIT % sid}")
    return 0


def listing():
    s = load()
    print(f"snapshot {time.strftime('%Y-%m-%d %H:%M', time.localtime(s.get('ts', 0)))} on {s.get('env')}")
    for c in s.get("chats", []):
        print(f"  open      {c['sid']}  {c['name']}")
    for sid in sorted(reopened()):
        print(f"  reopened  {sid}  {(CHATS / (sid + '.name')).read_text()}")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "open" and len(argv) > 2:
        return open_one(" ".join(argv[2:]))
    fn = {"snapshot": snapshot, "check": check, "reap": reap, "list": listing}.get(cmd)
    if not fn:
        print(__doc__)
        return 2
    return fn()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
