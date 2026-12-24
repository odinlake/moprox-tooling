#!/usr/bin/env bash
# Keep the PRODUCTION checkout of moprox-tooling at origin/main.
#
# WHY THIS EXISTS: for months the 18 systemd units executed code straight out of
# ~/projects/moprox-tooling — the same working tree three interactive sessions and five agents
# develop in. Checking out a feature branch there silently changed what production ran, and a commit
# made while the tree sat on someone else's branch went nowhere useful. Deployment and development
# cannot share a working tree; webscout already solved this with /opt/webscout/repo + deploy.sh.
#
# This clone is NOT a workspace: it is reset --hard to origin/main every run. Never edit it, never
# commit in it — anything local is discarded without warning, which is the point.
#
# AND NEVER RUN git HERE AS ROOT. `sudo git pull` in this tree leaves the object fanout dirs it
# happens to create owned by root; this unit runs as mikael, so the NEXT fetch that needs one of
# those dirs — out of 256, so typically hours or DAYS later — dies with "insufficient permission for
# adding an object". Measured THREE times, every one of them by moprox-dev@one: 2026-08-08T19:32 ->
# 13 failures from 19:55; 2026-08-11T10:33 -> 57 failures from 08-14T05:15, i.e. 66.7 h after the
# cause; 2026-08-17T12:34 -> 32 failures from 15:25 and still failing when counted, 2.8 h after the
# cause. The lag is not a constant — 2.8 h vs 66.7 h — because the fetch only dies once a NEW object
# hashes into one of the (up to 256) fanout dirs the root pull happened to create. That variability
# is what makes it recur: whoever types it gets no feedback, and the rule below was already in this
# file, deployed and live for 2.7 days, when it was broken the third time. Prose did not work; the
# check below is the same knowledge in a form that runs.
#
# To deploy right now, do not reach for git at all:  sudo systemctl start tooling-pull.service
# (the unit runs as mikael and is the only supported writer of this tree).
set -Eeuo pipefail
PROD="${PROD:-/opt/moprox-tooling}"
BRANCH="${BRANCH:-main}"
LOG="${LOG:-/home/mikael/.local/state/tooling-pull.log}"
mkdir -p "$(dirname "$LOG")"
# Tee rather than redirect. `exec >>"$LOG" 2>&1` sent EVERYTHING to a file, so a failing unit showed
# up in journald and the incident queue with no reason at all — 13 consecutive failures whose cause
# ("insufficient permission for adding an object", from a root-owned .git) was only in a file nobody
# was watching. Repo rule: an unexpected error reaches the journal.
#
# ...but WAIT for the tees. bash does not wait for a process substitution, so the script could
# reach `exit` with a line still unread in a tee's pipe — and this is a Type=oneshot unit, where
# the main process exiting makes systemd (default KillMode=control-group) SIGKILL whatever is left
# in the cgroup. The tee dies mid-copy and the line reaches NEITHER sink: not the journal, not
# $LOG. It is a race, so it takes the LAST line most often and it takes it nondeterministically —
# which is why `rebase-selfheal-half-resolved-goes-silent` could not explain a firing that failed
# with no script line at all in the journal. The two sinks share the fault: both are downstream of
# the same tee, so "it is at least in the log file" is not a fallback.
# $! is the process substitution's pid (bash 4.4+) and such a pid is waitable. Closing the fds
# first is what gives each tee its EOF; without that, wait blocks forever. `|| true` keeps the
# drain cosmetic — a tee that was already reaped must not turn a successful deploy into a failure —
# and the trap leaves $? alone, so die's exit 1 is still exit 1.
exec > >(tee -a "$LOG"); tee_out=$!
exec 2> >(tee -a "$LOG" >&2); tee_err=$!
drain() { exec 1>&- 2>&-; wait "$tee_out" "$tee_err" 2>/dev/null || true; }
trap drain EXIT
say() { echo "$(date -Is) $*"; }
# <3> is the syslog level prefix journald turns into PRIORITY=3, so failures are findable with
# search_logs(priority=3) across the fleet.
die() { echo "<3>$(date -Is) $*" >&2; exit 1; }

cd "$PROD" || die "FATAL: $PROD missing"

# The root-pull fault above was, for three occurrences, detectable only by its consequence — and the
# consequence lags the cause by hours or days (67 h on 2026-08-11), which is precisely why the same
# session repeated it. It is detectable by its CAUSE in one cheap call that needs no privilege: this
# unit runs as mikael, so anything under .git it does not own was written by someone else, and the
# only writer that ever has been is `sudo git`. Report it before the fetch that will eventually trip
# over it, at err level, with the remedy — a latent fault nobody can see is worth less than a noisy
# one. Deliberately not fatal: most fetches still succeed while poisoned (10 deploys ran between the
# 2026-08-11 pull and the wave it caused, 66.7 h later), and refusing to deploy would turn a latent
# fault into an immediate outage.
# The `|| true` is load-bearing under `set -o pipefail`: find exits 1 on any unreadable directory,
# and an unreadable directory here IS the fault we are looking for (root-owned, mode 700), so the
# naive form would abort the deploy in exactly the case it exists to report.
alien=$( { find .git -not -user "$(id -un)" -printf . 2>/dev/null || true; } | wc -c )
if [ "$alien" -gt 0 ]; then
  echo "<3>$(date -Is) POISONED: $alien path(s) under $PROD/.git are not owned by $(id -un) — a" \
       "root git ran here. The next fetch needing one of them will die with 'insufficient permission" \
       "for adding an object'. Repairing now; the rule is: never run git as root in $PROD." >&2
  # ...and repair it, rather than printing the remedy for a human to run. Detection alone still
  # requires someone to be reading priority-3 logs between the poisoning and the wave, and the whole
  # reason this fault recurs is that nobody is: waves 1-3 each ran 23 min to 67 h before anyone
  # noticed. The chown is idempotent, needs no new sudoers entry (mikael has NOPASSWD:ALL today), and
  # is safe precisely because this unit is the only supported writer of the tree — nothing else here
  # is meant to be owned by anyone else. Report at err either way: a rule broken silently and fixed
  # silently is a rule nobody learns, and the point of the noise is to reach whoever broke it.
  if sudo -n chown -R "$(id -un):$(id -gn)" "$PROD" 2>/dev/null; then
    echo "<3>$(date -Is) repaired $alien path(s) — deploys unblocked, but fix the habit:" \
         "the timer pulls every 5 min, and 'sudo systemctl start tooling-pull.service' deploys NOW" >&2
  else
    echo "<3>$(date -Is) repair FAILED — deploys will freeze on the next fetch that needs one of" \
         "those objects. Run: sudo chown -R $(id -un):$(id -gn) $PROD" >&2
  fi
fi

before=$(git rev-parse --short HEAD)
# Retry, bounded, before calling it a failure. Once the self-repair above (b38287b) closed the
# root-pull class, the ENTIRE residual failure surface of this unit was transient network: measured
# 2026-08-18T14:00Z..2026-08-27T14:00Z on claude-dev's journal, 2596 clean runs and exactly 2
# failures, "Connection closed by 20.26.156.215 port 22" (08-21T14:05:52Z) and "Connection to
# github.com closed by remote host" (08-25T10:25:27Z), 0 poisonings. Both self-healed on the very
# next timer run 5 min later. Each nonetheless exited 1, which is a priority-3 line plus a
# `unit-failed` incident that heads the analyst's work queue for days — a queue with no recovery
# state, so the 2596 clean runs around them are invisible to it.
#
# Retry UNCONDITIONALLY rather than only on network-looking errors. This file already learned that
# lesson the expensive way (f01d015, and the comment below): matching the cause by string is
# confident and wrong the first time an unanticipated one appears. A blanket retry costs a poisoned
# tree ~20 s of extra stalling per run and still fails loudly with the real error; it costs a blip
# nothing at all. Report the attempt count so a retried success is not silently indistinguishable
# from a clean one, and keep the whole budget far inside the 5-minute timer period.
#
# Report what git ACTUALLY said, at err level. This line used to name one guessed cause on every
# failure ("a root-owned object blocks the mikael-run unit"). On 2026-08-13T14:35Z the real cause was
# `git@github.com: Permission denied (publickey)` — present in the journal, but only at priority 6,
# below the level the comment above sends triage to. The single priority-3 line said "check
# ownership". A hard-coded diagnosis on a generic failure is worse than no diagnosis: it is confident
# and wrong. Capture stderr so the cause and the alert are the same line.
fetch_ok=""
for attempt in 1 2 3; do
  # timeout: a hung TCP would otherwise let three attempts run unbounded into the next timer firing.
  # Fetches of this repo complete in ~1 s (08-21T14:10:58 -> :59), so 90 s is slack, not a limit.
  if fetch_err=$(timeout 90 git fetch -q origin "$BRANCH" 2>&1); then
    [ "$attempt" -gt 1 ] && say "fetch succeeded on attempt $attempt/3"
    fetch_ok=1
    break
  fi
  [ "$attempt" -lt 3 ] && sleep $(( attempt * 10 ))
done
if [ -z "$fetch_ok" ]; then
  die "fetch failed after 3 attempts: $(printf '%s' "$fetch_err" | tr '\n' ' ' | cut -c1-300)"
fi
after=$(git rev-parse --short "origin/$BRANCH")
[ "$before" = "$after" ] && exit 0

# Local state in a deployment tree is always a mistake; report it, then discard.
if [ -n "$(git status --porcelain)" ]; then
  say "WARN: local changes in the PRODUCTION tree — discarding: $(git status --porcelain | head -3 | tr '\n' ' ')"
fi
git reset -q --hard "origin/$BRANCH"
git clean -qfd
say "deployed $before -> $after ($(git log -1 --format=%s | cut -c1-70))"

# A deployed unit FILE is not a deployed unit. The restarts below make a CODE change reach
# production, but nothing here ever copied a changed .service/.timer into /etc/systemd/system or
# reloaded systemd -- this file contained neither that path nor `daemon-reload` -- so a unit-file
# change landed in the repo and stopped there. Measured in
# moprox-memory/c897-dst-fix-has-no-deployment-path: of the 15 .timer files 95928c8a touched (it
# put ` UTC` on every OnCalendar, the fix for the fall-back hour that cost 92 invocations across 12
# claude-dev units), 12 are named in the whole tree ONLY by a comment telling a human to copy them;
# 3 have an install.sh line that executes. A loop agent landing from claude-loop has no hand on
# claude-dev, so "copy it yourself" is not a deployment path, it is a deployment stop.
#
# ONLY FILES THAT ARE ALREADY INSTALLED, and only when the bytes differ. That is what makes this
# host-correct with no host list: the repo's unit files serve several boxes, and which of them
# belong here is already recorded by which of them the operator installed. Never create, never
# delete -- a unit absent from $UNIT_DIR is absent on purpose, and a unit deleted from the repo is
# a decision a five-minute timer must not act on. Drop-ins (<unit>.d/*.conf), where host-specific
# tuning lives, are untouched because nothing here writes a directory.
#
# SKIP TEMPLATES. services/audit/git-trace-ship.service carries an @AUDIT@ placeholder that
# install-agent-box.sh renders with sed; copying the raw file over the rendered unit would break
# it. A unit file with an @PLACEHOLDER@ belongs to its own installer, not to this one.
#
# REFUSE ON A BASENAME COLLISION rather than guess. systemd's namespace is flat, so two repo files
# with one basename have one destination and the loop below would install both, last writer
# winning. There are none today; if one appears, which file belongs in $UNIT_DIR is not a question
# this script may answer by file order.
#
# AND A REFUSED sudo IS REPORTED BUT NOT FATAL -- deliberately, the same argument the POISONED
# branch above makes. Drift does not clear by itself, so `exit 1` here would make the unit that
# deploys ALL code fail on every subsequent deploy forever, converting a quiet schedule drift into
# a permanent hard failure of the deployer. Say it at err with the exact command instead.
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
unit_files=$(git ls-files -- '*.service' '*.timer' '*.path' '*.socket' '*.target')
dups=$(printf '%s\n' "$unit_files" | sed 's#.*/##' | sort | uniq -d | tr '\n' ' ')
if [ -n "${dups// /}" ]; then
  echo "<3>$(date -Is) unit sync SKIPPED after deploying $after: repo unit files share a basename" \
       "($dups) and /etc/systemd/system has one slot per name, so which one belongs in $UNIT_DIR" \
       "is not a question this script may guess. Rename one, or install it by hand." >&2
else
  installed=0
  while IFS= read -r src; do
    dst="$UNIT_DIR/${src##*/}"
    if [ ! -f "$dst" ]; then continue; fi                 # not installed on this host: not ours
    if grep -qE '@[A-Z_]+@' "$src"; then continue; fi     # a template; its own installer renders it
    if cmp -s "$src" "$dst"; then continue; fi
    if out=$(sudo -n install -o root -g root -m0644 "$src" "$dst" 2>&1); then
      say "installed $dst from $src"
      installed=$(( installed + 1 ))
    else
      echo "<3>$(date -Is) could NOT install $src -> $dst after deploying $after -- systemd keeps" \
           "the pre-deploy unit file until someone runs: sudo install -o root -g root -m0644" \
           "$PROD/$src $dst && sudo systemctl daemon-reload --" \
           "$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)" >&2
    fi
  done <<< "$unit_files"
  if [ "$installed" -gt 0 ]; then
    if out=$(sudo -n systemctl daemon-reload 2>&1); then
      say "daemon-reload after installing $installed unit file(s)"
    else
      echo "<3>$(date -Is) installed $installed unit file(s) but daemon-reload FAILED -- systemd" \
           "still runs the definitions they replaced. Run: sudo systemctl daemon-reload --" \
           "$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)" >&2
    fi
  fi
fi

# THE OTHER HALF OF "never create, never delete" IS A REPORT, and it was missing. The block above
# argues, correctly, that a unit deleted from the repo is not a deletion a five-minute timer may
# act on -- and then says nothing at all, so the installed copy outlives its repo file with no
# record anywhere that it did. Three retirements have taken this path already (23ca4e77
# puddleducks-watch.{service,timer}, 60540c4c moprox-dev-cycle@{one,two,three}.timer, 72ab84f5
# yoto-hafeed.service), and nothing in any journal says whether the host copies went with them:
# burndown c359 spent a whole cycle trying to settle exactly that for puddleducks-watch from
# journal silence alone, which cannot distinguish "files removed" from "timer stopped, files
# intact". The evidence that would have settled it is this line.
#
# KEYED ON THE BASENAME, NOT ON THE DELETED PATH, because the basename is the whole of systemd's
# index and the only thing $UNIT_DIR has a slot for -- the same flat namespace the dups refusal
# above exists for. Diffing deleted PATHS is wrong in both rename directions and this is not
# hypothetical in this repo: e64fa0ce is an R089 puddleducks-courtesy.timer ->
# puddleducks-watch.timer, which git reports as neither a delete nor an add, so a path diff misses
# a real orphan entirely; and a unit MOVED between directories, or one of two files sharing a
# basename deleted, is a path delete whose name is still installed from a surviving repo file --
# so a path diff would print "removed ... sudo rm" over a unit the same run installs. Comparing
# the name sets answers both: a basename that left the repo's unit set is an orphan, a basename
# still in it is not, however the files underneath it moved. The after side is $unit_files, the
# very list the install loop iterates, so this report cannot contradict that loop by construction.
#
# AT err, LIKE THE OTHER DRIFT ABOVE. An orphan is this script's own definition of an unexpected
# condition: production carries a unit this tree no longer has, so the deployer cannot say what is
# running. This file already learned (the `git@github.com: Permission denied (publickey)` run of
# 2026-08-13) that a cause left at priority 6 is below the level triage reads. It alarms once per
# retirement, not per run: the next firing finds before == after and exits long before here.
#
# OUTSIDE the dups refusal, not inside it. That refusal is about which of two same-named files to
# INSTALL, a question this script may not guess; which installed names no longer have a repo file
# is not ambiguous, and a collision elsewhere in the tree must not swallow the report.
#
# Deliberately not fatal and deliberately not a deletion: the remedy needs the judgement the
# refusal above reserves for a human, so print the exact commands and leave the unit alone.
# Filtered by grep and NOT by the `-- '*.timer' ...` pathspec that `git ls-files` above takes:
# ls-tree matches a pathspec as a leading path, not as a wildcard, so the glob form returns NOTHING
# and exits 0 -- a silent empty set, which here reads as "no unit was ever retired". The `|| true`
# is for grep's exit 1 on a commit with no unit files at all, which is an empty set and not an
# error; the process substitution below would swallow that status anyway, so it guards the function
# rather than this one call site.
unit_names() {   # the basenames systemd would index, out of one commit's tree
  git ls-tree -r --name-only "$1" \
    | { grep -E '\.(service|timer|path|socket|target)$' || true; } | sed 's#.*/##' | sort -u
}
while IFS= read -r gone; do
  [ -n "$gone" ] || continue
  orph="$UNIT_DIR/$gone"
  [ -f "$orph" ] || continue                              # never installed here: absent on purpose
  echo "<3>$(date -Is) deploy $before -> $after removed $gone from the repo but orphan=$orph is" \
       "still installed on this host -- systemd keeps running a definition this tree no longer" \
       "carries, and nothing restarts, updates or removes it again. If the retirement was meant to" \
       "reach this box: sudo systemctl disable --now $gone && sudo rm $orph &&" \
       "sudo systemctl daemon-reload" >&2
done <<< "$(comm -23 <(unit_names "$before") \
                     <(printf '%s\n' "$unit_files" | sed 's#.*/##' | sort -u))"

# A unit whose code changed keeps running the old module until it restarts (the stale-daemon trap
# that once cost a false 'valet memory is blocked' report). Restart the long-lived importers only.
#
# yoto-web (it answers mo.lan/stats and /api/stats) and yoto-listen (it records the player's MQTT)
# import services/yoto/{playlog,yoto,myo,reader_cover}.py and were not here, so the only thing that
# had ever restarted them was services/yoto/web/install.sh, run by hand with sudo on this box. That
# works for a session sitting here and not at all for the loop agents, which land from claude-loop
# with no hand on claude-dev: 61764e28 "yoto: publish each heatmap row's real capacity per day" was
# committed 2026-11-04T08:49:12Z and in this tree minutes later, while the yoto-web answering
# /api/stats had been up since 2026-11-03T21:07:38Z -- so the field it added was deployed and not
# served, for hours, with nothing anywhere saying so. Each of the six yoto-web restarts in the 30
# days before it lands 4-5 s after a services/yoto commit: somebody running install.sh, every time.
#
# ONE SUDO CALL PER GROUP, not one call naming everything: /etc/sudoers.d/tooling-pull was written
# for the three-unit command below (moprox-memory/tooling-pull-gate-sudo-record), so if it does not
# cover the yoto units, that refusal must not take the agent daemons' restart down with it.
#
# AND A REFUSAL IS REPORTED, which it was not. `sudo -n ... 2>/dev/null && say ...` discarded the
# reason, and left the script exiting 1 only as a side effect of that list being its last command --
# so a denied restart appeared as a unit-failed incident with no cause in it, the exact complaint
# this file's own header makes about `exec >>"$LOG"`. The nonzero exit is kept deliberately: a deploy
# that left production running pre-deploy code did not finish. It alarms once, not every five
# minutes, because the next run finds before == after and exits before reaching here.
stale=0
restart_group() {   # restart_group <regex over the changed paths> <label> <unit>...
  local re="$1" label="$2"
  shift 2
  printf '%s\n' "$changed" | grep -qE "$re" || return 0
  # sudo -n: the unit runs as mikael; /etc/sudoers.d/tooling-pull grants the agent-daemon command.
  if out=$(sudo -n systemctl restart "$@" 2>&1); then
    say "restarted $label ($re changed)"
  else
    echo "<3>$(date -Is) could NOT restart $label ($*) after deploying $after -- they keep running" \
         "the pre-deploy code until someone does:" \
         "$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)" >&2
    stale=1
  fi
}
changed=$(git diff --name-only "$before" "$after")
# services/lib/ is in BOTH regexes rather than a group of its own. Every one of the five units named
# below reaches it: walking each ExecStart's import graph over this repo's own modules,
# yoto-web/yoto-listen reach errlog AND tokenlock (both via services/yoto/yoto.py); the other three
# reach errlog alone -- so a lib change is a code change for all five and the old comment here ("a
# services/lib change still restarts nothing at all") named a real deployment stop. One of the five
# services/lib commits in the 90 days to 2026-11-22 touched services/lib ALONE (131f7d32 "a skip
# report names every distinct reason"), so the trigger shape is not hypothetical; it predates this
# restart block, which is why nothing has been measurably lost yet. b6c61ddf "one refresher at a
# time for every rotating credential" is NOT a second witness, though an earlier version of this
# comment counted it as one: it touched services/yoto/yoto.py as well, so the shipped
# '^services/yoto/' already restarted the two units that reach tokenlock, which is every unit that
# change could have stranded. A third group would have been the obvious shape and is
# wrong: 895cb24a touched services/lib AND services/agents, and under a separate group that commit
# restarts dispatcher twice in the same run. Widening keeps one sudo call per group, which is what
# /etc/sudoers.d/tooling-pull was written for.
restart_group '^services/(agents|forward|lib)/' "agent daemons" \
  dispatcher.service telegram-poll.service discord-theming.service
restart_group '^services/(yoto|lib)/' "yoto daemons" yoto-web.service yoto-listen.service
# shopping-web.service is restarted on its ExecStart and on nothing else: the interpreter pins
# services/shopping/shopping.py at exec and that file's module-scope imports are all stdlib, so its
# eager closure is that one file. Nothing of its is in memory (the list and the queue are files,
# shopping.json and shopping-pending.json), so a bounce costs at most an in-flight flush_pending,
# which the next HA push repeats because the queue file is only unlinked after the send succeeds.
# Its lazy route (`import tg` inside flush_pending) is deliberately no trigger: it is pinned to
# whatever it last flushed, so a services/forward or services/lib deploy has no one-line shape.
# THE SUDO QUESTION, READ ON claude-dev 2026-11-23 (issue i-20261123-174451): /etc/sudoers.d/
# tooling-pull still names ONLY the three agent daemons and was never widened. What permits this
# restart, and the yoto one above, is /etc/sudoers.d/90-cloud-init-users (mikael NOPASSWD:ALL);
# `sudo -n -l /usr/bin/systemctl restart shopping-web.service` answers yes. If that blanket rule is
# ever narrowed, this group and the yoto group are refused together and say so at err, exit 1.
restart_group '^services/shopping/shopping\.py$' "shopping web" shopping-web.service
# Not here, deliberately. claude-login-web.service holds a pending interactive login in server-side
# state (76be2349 exists so one survives a page reload), so a timer restarting it would discard a
# login somebody is sitting at a browser waiting for, and its unit file already says to restart it
# by hand.
#
# BUT A DEPLOY THAT REACHES AN OMITTED UNIT SAYS SO. claude-login-web is Restart=always and imports
# services/lib/errlog at module scope (server.py inserts ../lib and imports it), so it is the SIXTH
# eager lib importer among this repo's seven long-lived units -- and the widening above restarts
# five of the six, says "restarted agent daemons", and exits 0. That is a success report over a
# daemon left on the pre-deploy module, which is the complaint this file's own header makes about a
# failure reaching the journal with no reason in it. It is also the half of the record the widening
# deleted ("a services/lib change still restarts nothing at all, though every unit named here
# imports errlog"), a sentence that was about exactly the two units this comment excludes.
#
# THE TRIGGER IS THIS UNIT'S EAGER CLOSURE, FILE BY FILE, AND NOT A DIRECTORY -- unlike the groups
# above, and for a reason. claude-login-web import-pins exactly two files here: its ExecStart
# services/sessions/login-web/server.py and services/lib/errlog.py. A '^services/lib/' trigger is
# wrong on 2 of the 5 services/lib commits in the 90 days to 2026-11-22 -- b6c61ddf (tokenlock.py +
# lib/tests/) and ae459e85 (webscout.py), modules neither errlog.py nor server.py imports -- and
# wrong in the dangerous direction: an over-restart above costs a bounce, while this line asks for a
# restart that DISCARDS a pending login. login-web/index.html is deliberately not a trigger either:
# the handler re-reads it per request, so a deploy serves the new page without one.
# THE RESIDUAL, since the regex cannot notice it itself: if server.py ever gains a second module-
# scope services/lib import, add it below, or a commit touching that module alone leaves this daemon
# stale in silence. The commit adding such an import must touch server.py, so it fires this line
# once, and that is the whole warning.
#
# Deliberately `say` and not `<3>`: the exclusion is correct, so this is a record and not an alarm,
# and an err line on every lib deploy trains the operator to skip the one that matters.
#
# `left-stale=<unit>` IS A FIELD AND THAT IS THE POINT. The set of daemons a deploy left on the old
# module has to be recoverable from the deploy's own output by something other than a human reading
# the English around it -- the same reason `deployed $before -> $after` above puts the shas where
# `id=`/`scope=` put theirs. Prose cannot be checked against what the run actually did; a field can,
# because the units named here must be exactly the ones no `systemctl restart` above was given.
left_stale() {   # left_stale <regex over the changed paths> <unit> <why it is not restarted here>
  printf '%s\n' "$changed" | grep -qE "$1" || return 0
  say "deploy $before -> $after left-stale=$2 ($3);" \
      "it keeps serving the pre-deploy module until someone runs: sudo systemctl restart $2"
}
left_stale '^services/(sessions/login-web/server\.py|lib/errlog\.py)$' claude-login-web.service \
           "a restart discards a pending interactive login held in server-side state"
[ "$stale" = 0 ] || exit 1
