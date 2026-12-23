#!/usr/bin/env python3
# Ensure this session's working directory is marked trusted in ~/.claude.json BEFORE a headless
# remote-control session launches. Claude shows an interactive "do you trust this folder?" dialog for any untrusted dir; in a
# headless `script` PTY nobody can answer it, so the session wedges ALIVE before reaching the relay and
# never appears in the app. The trust flag lives only in ~/.claude.json (no env/managed-settings knob),
# and it gets re-armed to false on version bumps and can be clobbered by other live sessions — so we
# re-assert it on every launch (run under flock; see moprox-dev@.service). Best-effort: never block
# startup if the config is momentarily unreadable.
#
# Trusts $HOME **and the current working directory**. They were the same thing while every instance
# ran from /home/mikael; coach runs in its own agent dir so its persona auto-loads, and an untrusted
# dir there would wedge that session at the trust dialog with no one able to answer it. Both are
# asserted every launch rather than one being chosen, because the cost is a dict lookup and the
# failure mode is invisible.
import json, os, sys, tempfile, time

P = os.path.expanduser("~/.claude.json")
# Project keys must match exactly: absolute, no trailing slash, symlinks resolved the way Claude
# Code sees them (it uses the cwd it was launched in).
# Plus the cwd's git root: since CLI 2.1.354 the external-imports flags are read from the repo-root
# key (coach's agents/coach dir lives inside private-data), not from the cwd key.
import subprocess
try:
    _root = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           timeout=5).stdout.strip()
except (OSError, subprocess.SubprocessError):
    _root = ""
KEYS = list(dict.fromkeys([k for k in (os.path.expanduser("~"), os.getcwd(), _root) if k]))

d = None
for _ in range(5):
    try:
        with open(P) as f:
            d = json.load(f)
        break
    except (json.JSONDecodeError, FileNotFoundError, OSError):
        time.sleep(0.3)
if d is None:
    sys.exit(0)  # don't gate startup on a transient read; worst case claude prompts

# Second wedge of the same shape (2026-12-23, CLI 2.1.354+): a CLAUDE.md @import whose target lies
# outside the working dir (coach's coach-memory.md is a symlink into moprox-memory) now raises an
# "Allow external CLAUDE.md imports?" dialog. Answer it "No" in advance: WarningShown=true with
# Approved=false is what that choice stores, and "No" keeps behaviour unchanged, because those
# imports never loaded natively anyway (run.py expands them; see claude-p-ignores-claude-md-imports).
# Never set Approved=true here: that would silently start loading the imports a second time.
WANT = {"hasTrustDialogAccepted": True, "hasClaudeMdExternalIncludesWarningShown": True}

changed = []
for key in KEYS:
    proj = d.setdefault("projects", {}).setdefault(key, {})
    for flag, val in WANT.items():
        if proj.get(flag) is not val:
            proj[flag] = val
            changed.append("%s %s" % (key, flag))
    if proj.get("hasClaudeMdExternalIncludesApproved") is not True:
        proj["hasClaudeMdExternalIncludesApproved"] = False

if not changed:
    sys.exit(0)

fd, tmp = tempfile.mkstemp(dir=os.path.dirname(P), prefix=".claude.json.", suffix=".tmp")
with os.fdopen(fd, "w") as f:
    json.dump(d, f, indent=2)
os.replace(tmp, P)
print("ensure-folder-trust: set %s" % ", ".join(changed),
      file=sys.stderr)
