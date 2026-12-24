#!/usr/bin/env python3
"""check_agent_dirs: keep every agent directory in the one shape the estate relies on.

THE RULE (operator, 2026-12-23): an agent IS its directory. Its CLAUDE.md, every file that
CLAUDE.md imports with `@name.md`, and its notebook.md are REAL files inside
~/projects/private-data/agents/<agent>/, and both launchers (services/agents/run.py for one-shot
`claude -p` runs, moprox-dev@ / moprox-axis for the app sessions) just start claude there. Claude
Code then loads them natively, fresh on every start and every resume. No symlinks, no pasting
imports in from the harness, no per-agent special cases.

WHY A CHECK
  Each way of breaking the rule fails silently:
  - an import that points outside the directory (a symlink, `../`, an absolute path) is not loaded,
    and since CLI 2.1.354 the app session wedges, invisibly, at an "Allow external CLAUDE.md
    imports?" dialog nobody can answer (coach, 2026-12-23);
  - a `.` or `,` straight after the path (`@training-context.md.`) was not loaded by CLIs before
    2.1.339, and nothing promises it will keep loading;
  - an import inside an imported file is loaded the same way and breaks the same way: Claude Code
    follows a chain five hops deep, so a dark import one file in is as invisible as one in
    CLAUDE.md (agents/dev/notebook.md carried `@dev-memory.md`, absent, reported by nothing);
  - a file that keeps growing is loaded whole into every run of that agent, uncapped;
  - a notebook written under an old name (coach-memory.md, cook-notebook.md) is never loaded.
Claude Code's own auto-memory is off for every agent (private-data/.claude/settings.local.json,
autoMemoryEnabled false): notebook.md is an agent's one memory.
  So run.py checks the agent's directory before every run, and the session units check theirs
  before every start. Problems are logged at err (search_logs priority=3) and never block a start:
  an agent with one dark import is still better than no agent.

USE
  check_agent_dirs.py            check every agent directory
  check_agent_dirs.py DIR...     check these (a DIR without a CLAUDE.md is skipped)
  Exit status 1 if anything is wrong.
"""
import re
import sys
from pathlib import Path

AGENTS_ROOT = Path.home() / "projects/private-data/agents"
# Where the notebooks lived until 2026-12-23. Old issue notes and transcripts still name it, so an
# agent following one could recreate a notebook there that nothing loads.
OLD_NOTEBOOKS = Path.home() / "projects/moprox-memory/agents"
MAX_CHARS = 40000   # per imported file: it is loaded whole into every run of the agent
MAX_HOPS = 5        # Claude Code follows an import chain five files deep; so does this check.
# Same shape Claude Code treats as an import: `@` not glued to a word (an email) or a backtick.
IMPORT = re.compile(r"(?<![\w`])@([A-Za-z0-9_\-/~.]+?\.md)([.,]?)(?![\w/])")


def check(agent_dir):
    agent_dir = Path(agent_dir).absolute()
    claude_md = agent_dir / "CLAUDE.md"
    if not claude_md.is_file():
        return []
    problems = []
    if claude_md.is_symlink():
        problems.append("CLAUDE.md is a symlink")
    for f in sorted(agent_dir.iterdir()):
        if f.is_symlink():
            problems.append("%s is a symlink; an agent's files are real files in its directory" % f.name)
        elif (f.name.endswith("-memory.md") or "notebook" in f.name) and \
                f.name not in ("notebook.md", "notebook-archive.md"):
            problems.append("%s looks like a stray notebook; the notebook is notebook.md" % f.name)
    # Breadth-first over the import graph, not just CLAUDE.md: an imported file's own imports are
    # loaded too. A file's imports resolve against ITS OWN directory, as Claude Code resolves them;
    # `seen` keeps a cycle finite and stops one file being reported twice.
    queue = [(claude_md, claude_md.read_text(errors="replace"), 0)]
    seen = {claude_md.resolve()}
    while queue:
        src, text, hop = queue.pop(0)
        via = "" if hop == 0 else " (in %s)" % src.name
        for name, punct in dict.fromkeys(IMPORT.findall(text)):
            if punct:
                problems.append("@%s is followed by %r, which older CLIs did not load; end an import "
                                "with a space or a line break%s" % (name, punct, via))
            target = (src.parent / name).expanduser()
            if target.is_symlink():
                problems.append("@%s is a symlink (to %s); imports must be real files in the agent "
                                "directory%s" % (name, target.resolve(), via))
                continue
            if not target.resolve().is_relative_to(agent_dir.resolve()):
                problems.append("@%s is outside the agent directory, so it is not loaded%s" % (name, via))
                continue
            if not target.is_file():
                problems.append("@%s does not exist%s" % (name, via))
                continue
            body = target.read_text(errors="replace")
            if len(body) > MAX_CHARS:
                problems.append("@%s is %d chars, over the %d loaded into every run; move settled "
                                "material to an archive file it does not import%s"
                                % (name, len(body), MAX_CHARS, via))
            if hop + 1 < MAX_HOPS and target.resolve() not in seen:
                seen.add(target.resolve())
                queue.append((target, body, hop + 1))
    return problems


def main(argv):
    dirs = argv or sorted(p.parent for p in AGENTS_ROOT.glob("*/CLAUDE.md"))
    bad = 0
    for d in dirs:
        for p in check(d):
            bad += 1
            print("<3>check_agent_dirs: %s: %s" % (Path(d).absolute().name, p), file=sys.stderr)
    if not argv and OLD_NOTEBOOKS.exists():
        bad += 1
        print("<3>check_agent_dirs: %s exists again; notebooks live in each agent's own directory "
              "as notebook.md" % OLD_NOTEBOOKS, file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
