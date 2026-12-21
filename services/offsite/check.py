#!/usr/bin/env python3
"""offsite-check -- daily proof that the off-site backup bucket is still write-only and fresh.

The bucket (moprox-backups, eu-west-2) holds the Proxmox host's monthly last-resort copy of every
guest (moprox-homelab host/offsite.md). Nobody may read it until the operator's admin account lifts
the read lock. This runs on claude-dev as MX DEV's read-only AWS role and checks:

  1. the lock: the bucket policy still holds an unconditional Deny of s3:GetObject* for everyone,
     and the admin-only guard on policy/versioning/lock/delete; versioning, Object Lock (GOVERNANCE,
     >= 180 days), ACLs off and the public-access block are all still on. Any change to the policy
     since the last run is reported too.
  2. a real read: HEAD on the tiny probe object and on the newest backup object must be refused
     (403). S3 checks permission before storage class, so this is a true test even on Deep Archive.
  3. a second opinion: IAM's policy simulator, for every user and role it may simulate, with the
     live bucket policy; nobody may be allowed to read. A principal list that cannot be read, or
     that leaves nobody to simulate, is itself a problem: this check did not run.
  4. changes: CloudTrail management events on the bucket in the last 26 hours (who changed what),
     minus those before a --accept-changes baseline (taken once at install).
  5. freshness: the newest monthly set (first Sunday) is under 38 days old, has its manifest, and
     is not much smaller than the one before.

Every problem goes to the journal at priority err (errlog), which logscan turns into an incident;
a clean run logs one info line. `--dry-run` does not save the policy fingerprint.
"""
import json, subprocess, sys, hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402

BUCKET = "moprox-backups"
REGION = "eu-west-2"
MIN_LOCK_DAYS = 180
MAX_AGE_DAYS = 38   # monthly, first Sunday: gaps are 28 or 35 days, plus a few days' grace
STATE = Path.home() / ".local/state/offsite-check.json"
DRY = "--dry-run" in sys.argv
# --accept-changes: record "now" as reviewed, so CloudTrail changes up to now are not reported again
# (used once after the operator's own setup run).
ACCEPT = "--accept-changes" in sys.argv
problems: list[str] = []
notes: list[str] = []


def aws(*args, ok_codes=(0,)):
    """Run the AWS CLI; return (rc, parsed JSON or text, stderr)."""
    p = subprocess.run(["aws", "--region", REGION, "--output", "json", *args],
                       capture_output=True, text=True, timeout=120)
    out = p.stdout.strip()
    try:
        out = json.loads(out) if out else None
    except json.JSONDecodeError:
        pass
    return p.returncode, out, p.stderr.strip()


def s3api(*args):
    return aws("s3api", *args)


def as_list(x):
    return x if isinstance(x, list) else [x]


# ---------------------------------------------------------------- 1. the lock
def check_lock():
    rc, out, err = s3api("get-bucket-policy", "--bucket", BUCKET)
    policy = None
    if rc != 0:
        problems.append(f"bucket policy unreadable or MISSING ({err[-200:]}): the read lock may be gone")
    else:
        policy = json.loads(out["Policy"])
    stmts = (policy or {}).get("Statement", [])
    reads_locked = policy is not None and any(
        s.get("Effect") == "Deny" and s.get("Principal") in ("*", {"AWS": "*"})
        and "s3:GetObject*" in as_list(s.get("Action", []))
        and f"arn:aws:s3:::{BUCKET}/*" in as_list(s.get("Resource", []))
        and not s.get("Condition")
        for s in stmts)
    if not reads_locked:
        problems.append("the unconditional Deny of s3:GetObject* for everyone is GONE from the bucket policy")
    guard = next((s for s in stmts if s.get("Sid") == "OnlyAdminChangesOrDeletes"), None)
    needed = {"s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteObjectVersion",
              "s3:BypassGovernanceRetention", "s3:PutBucketVersioning", "s3:PutBucketObjectLockConfiguration"}
    guard_ok = bool(guard) and guard.get("Effect") == "Deny" and needed <= set(as_list(guard.get("Action", [])))
    if policy is not None and not guard_ok:
        problems.append("the admin-only guard (policy/versioning/lock/delete) is missing or weakened")

    rc, v, _ = s3api("get-bucket-versioning", "--bucket", BUCKET)
    if not v or v.get("Status") != "Enabled":
        problems.append(f"versioning is not Enabled ({v})")
    rc, lock, err = s3api("get-object-lock-configuration", "--bucket", BUCKET)
    rule = ((lock or {}).get("ObjectLockConfiguration", {}).get("Rule", {}) or {}).get("DefaultRetention", {})
    days = rule.get("Days") or (rule.get("Years", 0) * 365)
    if rule.get("Mode") not in ("GOVERNANCE", "COMPLIANCE") or days < MIN_LOCK_DAYS:
        problems.append(f"Object Lock default retention is not >= {MIN_LOCK_DAYS} days ({rule or err[-120:]})")
    rc, pab, _ = s3api("get-public-access-block", "--bucket", BUCKET)
    cfg = (pab or {}).get("PublicAccessBlockConfiguration", {})
    if not cfg or not all(cfg.values()):
        problems.append(f"public-access block not fully on ({cfg})")
    rc, own, _ = s3api("get-bucket-ownership-controls", "--bucket", BUCKET)
    rules = (own or {}).get("OwnershipControls", {}).get("Rules", [])
    if not any(r.get("ObjectOwnership") == "BucketOwnerEnforced" for r in rules):
        problems.append("ACLs are not disabled (ObjectOwnership is not BucketOwnerEnforced)")
    return policy


# ---------------------------------------------------------------- 2. a real read
def probe(key):
    rc, _, err = s3api("head-object", "--bucket", BUCKET, "--key", key)
    if rc == 0:
        problems.append(f"READ ALLOWED: MX DEV's role could read s3://{BUCKET}/{key}")
    elif "403" in err or "Forbidden" in err:
        return True
    else:
        problems.append(f"read probe on {key} gave an unexpected answer: {err[-200:]}")
    return False


# ---------------------------------------------------------------- 3. the simulator
def check_simulator(policy):
    rc, users, err = aws("iam", "list-users", "--query", "Users[].Arn")
    if rc != 0:
        problems.append(f"IAM list-users failed, so no user was simulated ({err[-160:]})")
    rc, roles, err = aws("iam", "list-roles", "--query",
                         "Roles[?!starts_with(Path,`/aws-service-role/`)].Arn")
    if rc != 0:
        problems.append(f"IAM list-roles failed, so no role was simulated ({err[-160:]})")
    acct = (users or roles or [""])[0].split(":")[4] if (users or roles) else ""
    pol = json.dumps(policy)
    denied = seen = guarded = 0
    skips: list[str] = []      # every refusal, for the nobody-got-a-decision line
    refusals: list[str] = []   # only the ones that are a problem, so the note quotes their reasons
    for arn in (users or []) + (roles or []):
        seen += 1
        rc, out, err = aws("iam", "simulate-principal-policy", "--policy-source-arn", arn,
                           "--action-names", "s3:GetObject", "s3:GetObjectVersion",
                           "--resource-arns", f"arn:aws:s3:::{BUCKET}/probe",
                           "--resource-policy", pol, "--resource-owner", f"arn:aws:iam::{acct}:root",
                           "--query", "EvaluationResults[].EvalDecision")
        if rc != 0:
            lines = [x for x in err.splitlines() if x.strip()]
            # Head, not tail: the CLI puts the error code and the operation first and the resource
            # ARN last, so `err[-160:]` on a long message keeps the least diagnostic end.
            reason = lines[-1].strip()[:160] if lines else "no stderr"
            skips.append(reason)
            # The ONE by-design skip: MX DEV's policy (NeverTouchGuardRoles in moprox-agent-dev-chores)
            # explicitly denies it every IAM action but six reads on roles under /moprox-guard/, including
            # iam:SimulatePrincipalPolicy. Keyed on the path and the explicit deny, never on names or
            # a count, so a new guard role stays quiet. Of those roles, moprox-agent-dev is covered
            # daily by check 2 (the live read probe runs as it); moprox-offsite-upload is simulated
            # by nothing daily and rests on check 1 (NobodyReads denies every principal) and on the
            # admin's simulator run in offsite-setup.sh. Any OTHER refusal (another principal, or a
            # guarded role refused by a throttle or an expired session) means check 3 did not cover
            # that principal, and that is a problem: the same rule offsite-setup.sh applies.
            if (":role/moprox-guard/" in arn and "AccessDenied" in err
                    and "explicit deny" in err):
                guarded += 1
            else:
                refusals.append(reason)
                problems.append(f"the simulator could not check {arn} ({reason}), "
                                "so check 3 did not cover it")
            continue
        if any(d == "allowed" for d in out or []):
            problems.append(f"SIMULATOR says {arn} can read the bucket")
        elif out:
            denied += 1
        else:
            problems.append(f"the simulator returned no decision for {arn}, so it was not checked")
    why = "; ".join(sorted(set(skips)))
    if seen and not denied:
        problems.append(f"check 3 evaluated NO principal of {seen}, so it did not run"
                        + (f" — the simulator refused: {why}" if skips else " (none got a decision)"))
    if not seen:
        problems.append("the simulator covered NO principal, so check 3 did not run at all")
    notes.append(f"simulator: {denied} principals denied, {guarded} guarded "
                 "(not simulable from MX DEV's role)"
                 + (f", {len(refusals)} refused ({'; '.join(sorted(set(refusals)))})" if refusals else ""))

# ---------------------------------------------------------------- 4. changes
def check_changes(accepted_until=None):
    start = datetime.now(timezone.utc) - timedelta(hours=26)
    if accepted_until:
        start = max(start, datetime.fromisoformat(accepted_until) + timedelta(seconds=1))
    since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    rc, out, err = aws("cloudtrail", "lookup-events", "--start-time", since, "--lookup-attributes",
                       f"AttributeKey=ResourceName,AttributeValue={BUCKET}", "--max-results", "50")
    if rc != 0:
        problems.append(f"CloudTrail lookup failed: {err[-160:]}")
        return
    for e in (out or {}).get("Events", []):
        name = e.get("EventName", "")
        if name.startswith(("Put", "Delete", "Create")) or "Restore" in name:
            problems.append(f"bucket configuration changed: {name} by {e.get('Username', '?')} "
                            f"at {e.get('EventTime')}")


# ---------------------------------------------------------------- 5. freshness
def check_fresh():
    rc, out, err = s3api("list-objects-v2", "--bucket", BUCKET,
                         "--query", "Contents[].{k:Key,s:Size}")
    if rc != 0:
        problems.append(f"cannot list the bucket: {err[-160:]}")
        return None
    weeks: dict[str, dict] = {}
    for o in out or []:
        week, _, name = o["k"].partition("/")
        if len(week) == 10 and week[4] == "-":
            w = weeks.setdefault(week, {"n": 0, "bytes": 0, "manifest": False, "newest": None})
            w["n"] += 1
            w["bytes"] += o["s"]
            w["manifest"] |= name == "MANIFEST.tsv"
            if name != "MANIFEST.tsv" and (w["newest"] is None or o["s"] > 0):
                w["newest"] = o["k"]
    if not weeks:
        problems.append("no monthly upload in the bucket yet")
        return None
    order = sorted(weeks)
    last = order[-1]
    age = (datetime.now(timezone.utc).date() - datetime.strptime(last, "%Y-%m-%d").date()).days
    if age > MAX_AGE_DAYS:
        problems.append(f"newest off-site upload is {age} days old ({last})")
    if not weeks[last]["manifest"]:
        problems.append(f"week {last} has no MANIFEST.tsv: the upload did not finish")
    if len(order) > 1:
        prev = weeks[order[-2]]
        if weeks[last]["bytes"] < 0.7 * prev["bytes"]:
            problems.append(f"week {last} is {weeks[last]['bytes'] / 1e9:.1f} GB, under 70% of "
                            f"{order[-2]} ({prev['bytes'] / 1e9:.1f} GB)")
    notes.append(f"newest set {last}: {weeks[last]['n']} objects, {weeks[last]['bytes'] / 1e9:.1f} GB, "
                 f"{len(order)} sets held")
    return weeks[last]["newest"]


def main():
    policy = check_lock()
    newest = check_fresh()
    probe("canary/probe.txt")
    if newest:
        probe(newest)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = datetime.now(timezone.utc).isoformat()
    if ACCEPT:
        state["changes_accepted_until"] = now
    if policy:
        check_simulator(policy)
        digest = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
        if state.get("policy_sha256") and state["policy_sha256"] != digest:
            problems.append("the bucket policy CHANGED since the last check (compare CloudTrail PutBucketPolicy)")
        state["policy_sha256"] = digest
    check_changes(state.get("changes_accepted_until"))
    if not DRY:
        state["checked"] = now
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state))
    for p in problems:
        errlog.err(f"off-site bucket {BUCKET}: {p}")
    if not problems:
        print(f"off-site bucket {BUCKET} OK: reads locked and refused; " + "; ".join(notes))
    else:
        print("; ".join(notes))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())   # an uncaught exception reaches the journal at err through errlog's hook
