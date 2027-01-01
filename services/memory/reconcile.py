#!/usr/bin/env python3
"""Deterministic memory reconciler for the shared moprox-dev agent memory.

The three moprox-dev sessions share ONE memory dir. Each writes fact files normally and appends a
one-line journal entry per change. This pass (run by a timer, no LLM, no tokens) rebuilds the index
AUTHORITATIVELY from the fact files — which also recovers from any concurrent-write race on the index
itself — and does the housekeeping the agents shouldn't fight over:

  * provenance-preserving merge  — `agents:` lists only ever GROW (never lose who learned a fact)
  * supersession + TTL           — superseded / expired facts move to archive/ (kept, not deleted)
  * stable, budgeted hot index   — MEMORY.md indexes the `high` tier and nothing else, ordered
                                   stably (alpha within scope), its fact rows capped in size
                                   (headings and footers are not charged). The tier is
                                   indexed WHOLE, cheapest row first; if it does not fit the
                                   budget, the facts left out are named at err. normal/low facts
                                   are never indexed (one footer line counts them), so membership
                                   depends on the curated `salience:` field alone — this protects
                                   prompt-caching + attention (the "keep the hot set small AND
                                   stable" lesson)
  * conflict detection           — same slug touched by >=2 agents within a window, divergently,
                                   gets flagged to CONFLICTS.md for the steward (never auto-deleted)
  * CHANGES.md                   — a compact recent-activity feed the agents read at task start
                                   (the "active" cross-pollination pattern)

Scope (`global` vs `project:<name>`) drives SECTIONING + priority in the single shared index — every
agent sees the same curated headlines (that's the point: don't re-explain), details stay cold.

Usage: reconcile.py [--dry-run]   (env MEMORY_DIR overrides the default path)
"""
import json, os, re, sys, datetime, shutil
import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402  — no silent swallows; see services/lib/errlog.py

MEMORY_DIR = os.environ.get("MEMORY_DIR", os.path.expanduser("~/projects/moprox-memory"))
BUDGET_BYTES = int(os.environ.get("MEMORY_BUDGET", "16000"))  # ceiling on the index's fact rows (structure is not charged); the high tier must fit under it
CONFLICT_DAYS = 2
DRY = "--dry-run" in sys.argv
TODAY = datetime.date.fromisoformat(os.environ["TODAY"]) if os.environ.get("TODAY") else None
# one|two|three were the three dev sessions until 2026-12-10, when they were consolidated into `dev`.
# Their glyphs stay: hundreds of facts and journal rows carry those ids as provenance.
GLYPH = {"one": "①", "two": "②", "three": "③", "dev": "ⓓ"}
TIER = {"high": 3, "normal": 2, "low": 1}

def today():
    return TODAY or datetime.date.today()

# ---------- tolerant frontmatter parse (no YAML dep) ----------
def parse(path):
    txt = open(path, encoding="utf-8", errors="ignore").read()
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", txt, re.S)
    if not m: return None
    fm, body = m.group(1), m.group(2)
    d, cur = {}, d if False else {}
    meta = {}
    in_meta = False
    for ln in fm.splitlines():
        if re.match(r"^metadata:\s*$", ln): in_meta = True; continue
        m2 = re.match(r"^(\s*)([\w-]+):\s*(.*)$", ln)
        if not m2: continue
        indent, k, v = m2.group(1), m2.group(2), m2.group(3).strip().strip('"')
        (meta if (in_meta and indent) else d)[k] = v
        if not indent: in_meta = False
    def lst(v): return [x.strip() for x in re.sub(r"[\[\]]", "", v).split(",") if x.strip()] if v else []
    mt = os.path.getmtime(path)
    mtd = datetime.date.fromtimestamp(mt)
    return {
        "file": os.path.basename(path),
        "name": d.get("name") or os.path.splitext(os.path.basename(path))[0],
        "desc": d.get("description", "").strip().strip('"'),
        "type": meta.get("type", "reference"),
        "scope": meta.get("scope") or ("global" if meta.get("type") in ("user", "feedback", "reference") else "global"),
        "agents": lst(meta.get("agents", "")),
        "salience": meta.get("salience", "normal"),
        "supersedes": meta.get("supersedes", "").strip() or None,
        "expires": meta.get("expires", "").strip() or None,
        "last_used": meta.get("last_used", "").strip() or mtd.isoformat(),
        "ts": meta.get("ts", "").strip() or mtd.isoformat(),
        "_raw": txt,
        # Where the frontmatter ends in _raw. Every field above was read from `fm` alone, and the
        # provenance write-back below is the one thing that edits the file, so it needs the same
        # span: see the comment at step 5.
        "_fm_end": m.end(1),
    }

def canon(e):
    """Tolerate hand-written journal-schema drift so no entry is silently dropped.
    Sessions have written `name` or `fact` for `slug`, `summary` for `note`, `op`
    for `action`, and `add-fact`/`update-fact` for `add`/`update`. Canonicalise on
    read so every downstream consumer (provenance fold, CHANGES.md, conflict scan)
    agrees. A spelling absorbed here reaches the verb's consumers too: the four
    `op`-keyed rows defaulted to `add` in all 45 CHANGES.md lines they ever
    rendered, across 26 published revisions, and could not be seen by the conflict
    scan at all, which tests `action == "update"`."""
    if not e.get("slug") and e.get("name"): e["slug"] = e["name"]
    if not e.get("slug") and isinstance(e.get("fact"), str) and e["fact"]: e["slug"] = e["fact"]
    if not e.get("note") and e.get("summary"): e["note"] = e["summary"]
    if not e.get("action") and e.get("op"): e["action"] = e["op"]
    a = e.get("action")
    if isinstance(a, str) and a.endswith("-fact"): e["action"] = a[:-len("-fact")]
    return e

def load_journals():
    jdir = os.path.join(MEMORY_DIR, "journals")
    entries = []
    if os.path.isdir(jdir):
        for f in sorted(os.listdir(jdir)):
            if not f.endswith(".jsonl"): continue
            for ln in open(os.path.join(jdir, f), errors="ignore"):
                ln = ln.strip()
                if not ln: continue
                try: entries.append(canon(json.loads(ln)))
                except Exception as _e:
                    errlog.skip("reconcile.py: journal line", _e)
                    pass
    return entries

def archive(file, reason):
    src = os.path.join(MEMORY_DIR, file)
    dst = os.path.join(MEMORY_DIR, "archive", file)
    print(f"  archive {file}  ({reason})")
    if DRY or not os.path.exists(src): return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)

def main():
    facts = {}
    for f in sorted(os.listdir(MEMORY_DIR)):
        if not f.endswith(".md") or f in ("MEMORY.md", "CHANGES.md", "CONFLICTS.md"): continue
        p = parse(os.path.join(MEMORY_DIR, f))
        if p: facts[p["name"]] = p

    journ = load_journals()
    # 1) fold journal facts into metadata: provenance union, recency, scope/salience hints, supersedes
    touched = {}
    for e in journ:
        slug = e.get("slug");  ag = e.get("agent")
        if not slug:
            # Still no slug after canon(): the row cannot be folded into any fact's provenance.
            # Counted and reported once at exit, never dropped bare (i-20261206-081130).
            errlog.skip("journal row has no slug (provenance not folded)",
                        ValueError(f"ts {e.get('ts', '?')} agent {ag or '?'}"), total=len(journ))
            continue
        touched.setdefault(slug, []).append(e)
        fct = facts.get(slug)
        if fct:
            if ag and ag not in fct["agents"]: fct["agents"].append(ag)
            if e.get("ts"): fct["last_used"] = max(fct["last_used"], e["ts"])
            if e.get("scope"): fct["scope"] = e["scope"]
            # `salience` is deliberately NOT folded back from the journal. Hot membership is the
            # fact file's curated `salience:` alone -- this module's docstring, README.md's design
            # note 2 and the comment at the tier build all say so -- and until 2026-12-16 a journal
            # row silently overrode it. Which row won was `sorted(os.listdir(jdir))` FILENAME order,
            # not recency (moprox-memory/memory-fold-salience-last-wins), so an agent whose journal
            # sorts late reverted a later demotion by one that sorts early. Live cost:
            # august-agents-project reads `normal` in its file AND in its newest row
            # (steward.jsonl, 2026-08-25, "salience high -> normal") yet stayed in the tier, which
            # is the 481 B that put it 87 B over MEMORY_BUDGET and made claude-dev err every 10 min
            # from 2026-12-16T16:00:11Z asking someone to demote a fact already demoted -- an act
            # that could not take effect, because this line is what discarded it. Ordering the fold
            # by `ts` only moves the victim (i-20261216-161521). PROTOCOL.md still asks agents for
            # `salience` in the row: there it is audit trail and CHANGES.md, not a vote on the index.
            if e.get("supersedes"): fct["supersedes"] = e["supersedes"]

    # 2) supersession + 3) TTL expiry -> archive (kept, not deleted)
    for fct in list(facts.values()):
        if fct["supersedes"] and fct["supersedes"] in facts and fct["supersedes"] != fct["name"]:
            old = facts.pop(fct["supersedes"]); archive(old["file"], f"superseded by {fct['name']}")
        if fct["expires"]:
            try:
                if datetime.date.fromisoformat(fct["expires"]) < today():
                    facts.pop(fct["name"], None); archive(fct["file"], "expired " + fct["expires"])
            except ValueError as _e:
                errlog.skip("reconcile.py: expiry date", _e)
                pass
    # 4) conflict detection: a real conflict is >=2 agents UPDATING the same existing fact within the
    #    window (divergent edits) — not collaboration (one adds, another touches).
    conflicts = []
    cutoff = (today() - datetime.timedelta(days=CONFLICT_DAYS)).isoformat()
    for slug, es in touched.items():
        upd = {e.get("agent") for e in es if e.get("ts", "0") >= cutoff and e.get("action") == "update" and e.get("agent")}
        if len(upd) >= 2 and slug in facts and "resolved" not in facts[slug]["agents"]:
            conflicts.append((slug, sorted(upd)))

    # 5) write provenance back into fact files (only when agents list changed)
    for fct in facts.values():
        want = "agents: [%s]" % ", ".join(fct["agents"]) if fct["agents"] else None
        # The FRONTMATTER is the fact's metadata and is the only part of the file this pass may
        # touch; the body is the fact. Until 2027-01-01 both the test and the substitution ran over
        # the whole file, and the substitution had no `count`, so a fact whose BODY carried an
        # indented `agents:` line had that line rewritten as well. Five files in this store's
        # history have carried one, the shape being an agent writing a fresh frontmatter block
        # ABOVE the old one rather than replacing it, and it is not hypothetical: moprox-memory
        # fb2092e (2026-10-09) moved retire-answered-forward-only.md's body copy from [analyst] to
        # [analyst, steward] in lockstep with its frontmatter, and driving this file over that
        # file's 2026-10-07 revision reproduces exactly that diff.
        # The quiet arm is the worse one. When the body already reads what the frontmatter should,
        # `want not in _raw` is FALSE and nothing is written at all, so the frontmatter -- the only
        # copy parse() reads -- never gains the agent, against a docstring promising the list only
        # ever grows. sudo-record-settles-a-remote-unit-removal.md at b0553f9 sat at
        # `agents: [burndown]` with analyst and planner in the journal and this pass made no write
        # and said nothing; the provenance came back only when the duplicate block was removed by
        # hand the next day.
        fm, rest = fct["_raw"][:fct["_fm_end"]], fct["_raw"][fct["_fm_end"]:]
        if want and ("agents:" not in fm or sorted(fct["agents"]) and want not in fm):
            # consume the whole agents entry INCLUDING any block-style "- item" lines beneath it,
            # or replacing an inline list leaves orphaned "- one" lines behind (malformed YAML)
            new = (re.sub(r"(\n\s+)agents:[^\n]*(?:\n\s+-\s*[^\n]*)*", r"\g<1>" + want, fm) if "agents:" in fm
                   else re.sub(r"(\n\s+type:.*)", r"\1\n  " + want, fm, count=1)) + rest
            if new != fct["_raw"] and not DRY:
                open(os.path.join(MEMORY_DIR, fct["file"]), "w", encoding="utf-8").write(new)

    # 6) build the stable, budgeted, scoped index
    def glyphs(f): return "".join(GLYPH.get(a, "") for a in f["agents"]) or "·"
    def row(f): return f"- [{f['name']}]({f['file']}) — {f['desc']} {glyphs(f)}".rstrip()
    # Cost the row that is actually written, not a stand-in for it. Until 2026-12-31 this was
    # `80 + len(desc)`: a flat 80 for a per-row overhead that is really `18 + 2*len(name)` (the slug
    # is paid TWICE, in the link text and in the filename) plus the em-dash and glyphs, and a
    # CHARACTER count for a budget declared in bytes. On the live store both errors run one way, and
    # most slugs are shorter than the constant assumes: 53 high facts measured 16452 B by the proxy
    # against 15750 B as written, so the tier was declared 452 B over a 16000 B budget while fitting
    # it with 250 B to spare. The cost: `on-demand-tools-need-a-canary` -- a fact whose whole point
    # is that every session should see it -- was left out of MEMORY.md, and claude-dev erred every
    # 10 min from 2026-12-15T22:02:50Z (monitoring/logscan-claude-dev-agent-memory-reconcile, 6
    # lines/h) asking someone to demote a fact or shorten a description to recover bytes that were
    # never spent. The same skew ranked the tier, so "cheapest row first" could drop a row that was
    # not the most expensive one.
    # The budget is on the fact ROWS. The index's own structure (heading, do-not-hand-edit comment,
    # scope headers, footers; 322 B on 2026-12-31) is deliberately not charged: it is near-constant and
    # no curator can act on it, so the written file is that much larger than `used`. Decided in
    # i-20261231-173947.
    def line_cost(f): return len(row(f).encode("utf-8")) + 1   # as written, plus its newline
    def is_high(f): return TIER.get(f["salience"], 2) == TIER["high"]
    # `high` means "every agent sees this at session start", so the tier is admitted whole and
    # neither incumbency nor recency ranks inside it: "was here first" froze the index for 55 days
    # (2026-10-12 to 12-06, i-20261206-161252), and last_used is the file's mtime in this checkout,
    # not use. Cheapest row first, name as the tie-break: if the tier ever overflows the budget the
    # fewest facts are lost, they are the most expensive rows, and the outcome depends on neither
    # a state file nor mtimes.
    # normal/low are NOT indexed, not even into bytes an overflowing high tier leaves over. Until
    # 2026-12-07 they filled what was left, ranked (tier, was-indexed-last-run, last_used): 8 rows
    # for ~550 facts, held by whichever run first found room, and squeezed out without a word as
    # high grew (i-20261206-211411). They reach agents through CHANGES.md and grep; a fact every
    # session should see is set `salience: high`.
    high = sorted((f for f in facts.values() if is_high(f)), key=lambda f: (line_cost(f), f["name"]))
    hot, used = [], 0
    for f in high:
        if used + line_cost(f) <= BUDGET_BYTES:
            hot.append(f["name"]); used += line_cost(f)
    hotset = set(hot)
    cold = [f for f in facts.values() if f["name"] not in hotset]
    dropped_high = [f for f in high if f["name"] not in hotset]

    # group hot by scope, stable alpha order within a scope (quiet diffs -> prompt-cache friendly)
    scopes = {}
    for f in facts.values():
        if f["name"] in hotset: scopes.setdefault(f["scope"], []).append(f)
    out = ["# Memory index", "",
           "<!-- built by services/memory/reconcile.py — do not hand-edit; add facts as files + journal -->", ""]
    order = ["global"] + sorted(s for s in scopes if s != "global")
    for sc in order:
        if sc not in scopes: continue
        out.append(f"## {'Global' if sc=='global' else sc}")
        for f in sorted(scopes[sc], key=lambda x: x["name"]):
            out.append(row(f))
        out.append("")
    if dropped_high:
        # A high fact the budget refused is cold too, so the footer below would count it as one of
        # the facts "at normal/low salience" -- false of the one row a reader most needs to go and
        # read. Named here without its description, which is the byte cost that did not fit.
        out.append(f"## Over MEMORY_BUDGET ({len(dropped_high)} high fact(s) left out of the index above, "
                   "read them directly): "
                   + ", ".join(f"[{f['name']}]({f['file']})" for f in dropped_high))
        out.append("")
    if len(cold) - len(dropped_high):
        out.append(f"## Not indexed ({len(cold) - len(dropped_high)} more facts at normal/low salience: "
                   f"grep this directory by name or topic; CHANGES.md lists the newest)")
        out.append("")
    idx = "\n".join(out).rstrip() + "\n"

    print(f"reconcile: {len(facts)} facts, {len(hot)} hot ({used}/{BUDGET_BYTES} B), {len(cold)} cold, "
          f"{len(conflicts)} conflicts, {len(dropped_high)} high dropped"
          + (": " + ", ".join(f["name"] for f in dropped_high) if dropped_high else "")
          + (" [dry-run]" if DRY else ""))
    if dropped_high:
        # A standing condition someone must act on, so it repeats on every run while it lasts.
        # Exit status stays 0 and the index is still written.
        errlog.err(f"high tier does not fit the index: {len(high)} high facts need "
                   f"{sum(line_cost(f) for f in high)} B, MEMORY_BUDGET is {BUDGET_BYTES} B; "
                   f"{len(dropped_high)} left out of MEMORY.md: "
                   + ", ".join(f"{f['name']} ({line_cost(f)} B)" for f in dropped_high)
                   + ". Demote one out of high or shorten a description; do not just raise MEMORY_BUDGET")
    if not DRY:
        open(os.path.join(MEMORY_DIR, "MEMORY.md"), "w", encoding="utf-8").write(idx)
        # CHANGES.md — recent activity for the agents' task-start "active read"
        recent = sorted(journ, key=lambda e: e.get("ts", ""), reverse=True)[:30]
        ch = ["# Recent memory changes (newest first)", ""]
        for e in recent:
            ch.append(f"- {e.get('ts','?')} {GLYPH.get(e.get('agent'),'·')} **{e.get('action','add')}** "
                      f"`{e.get('slug','?')}` — {e.get('note','')}".rstrip())
        open(os.path.join(MEMORY_DIR, "CHANGES.md"), "w", encoding="utf-8").write("\n".join(ch) + "\n")
        if conflicts:
            cf = ["# Memory conflicts — for the steward to resolve", ""]
            for slug, ags in conflicts:
                cf.append(f"- `{slug}` — edited by {', '.join(ags)} within {CONFLICT_DAYS}d; "
                          f"reconcile kept last-write. Review & merge, then add `resolved` to its agents list.")
            open(os.path.join(MEMORY_DIR, "CONFLICTS.md"), "w", encoding="utf-8").write("\n".join(cf) + "\n")

if __name__ == "__main__":
    main()
