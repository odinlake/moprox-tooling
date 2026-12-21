#!/usr/bin/env python3
"""offsite-check: a healthy bucket passes, and each of the five checks can actually raise.

    python3 services/offsite/tests/test_check.py

check.py is fail-open by construction: every check appends to a module-level `problems` list and
silence is the pass. So the case that matters is not the green one but one doctored AWS answer per
check, each of which must make main() return 1 and put an err line naming that check. That is what
would have caught the cycle-354 hole (a refused `iam list-users` that simulated nobody, recorded
nothing and still printed OK); it has a case of its own below.

No network: check.py's only boundary is `aws()`, replaced here by a table-driven stub that fails
the test on any call it does not know. STATE goes to a temp dir; errlog.err is collected.

If you ever extend this to rewrite check.py in place for mutation runs, disable bytecode caching
(PYTHONDONTWRITEBYTECODE=1 or clear __pycache__): two same-size mutants written in the same mtime
second get the first one's cached bytecode (measured in burndown cycle 354).
"""
import contextlib, importlib.util, io, json, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "check.py"
BUCKET = "moprox-backups"
ok = []


def check(name, cond, detail=""):
    assert cond, f"{name}\n{detail}"
    ok.append(name)


def day(n):
    return (datetime.now(timezone.utc).date() - timedelta(days=n)).isoformat()


POLICY = {"Version": "2012-10-17", "Statement": [
    {"Sid": "NobodyReads", "Effect": "Deny", "Principal": "*", "Action": "s3:GetObject*",
     "Resource": f"arn:aws:s3:::{BUCKET}/*"},
    {"Sid": "OnlyAdminChangesOrDeletes", "Effect": "Deny", "Principal": "*",
     "Action": ["s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteObjectVersion",
                "s3:BypassGovernanceRetention", "s3:PutBucketVersioning",
                "s3:PutBucketObjectLockConfiguration"],
     "Resource": [f"arn:aws:s3:::{BUCKET}", f"arn:aws:s3:::{BUCKET}/*"],
     "Condition": {"ArnNotEquals": {"aws:PrincipalArn": "arn:aws:iam::123456789012:user/admin"}}},
]}
FORBIDDEN = (254, None, "An error occurred (403) when calling the HeadObject operation: Forbidden")


def objects(newest_age=5):
    new, old = day(newest_age), day(newest_age + 35)
    return [{"k": f"{old}/MANIFEST.tsv", "s": 100}, {"k": f"{old}/vm-100.vma.zst", "s": 10_000},
            {"k": f"{new}/MANIFEST.tsv", "s": 100}, {"k": f"{new}/vm-100.vma.zst", "s": 10_000},
            {"k": "canary/probe.txt", "s": 1}]


def healthy():
    """Answers for a bucket that is locked, fresh and unchanged, keyed by the call's first words."""
    return {
        "s3api get-bucket-policy": (0, {"Policy": json.dumps(POLICY)}, ""),
        "s3api get-bucket-versioning": (0, {"Status": "Enabled"}, ""),
        "s3api get-object-lock-configuration": (0, {"ObjectLockConfiguration": {
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 180}}}}, ""),
        "s3api get-public-access-block": (0, {"PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True, "IgnorePublicAcls": True,
            "BlockPublicPolicy": True, "RestrictPublicBuckets": True}}, ""),
        "s3api get-bucket-ownership-controls": (0, {"OwnershipControls": {
            "Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}}, ""),
        "s3api list-objects-v2": (0, objects(), ""),
        "s3api head-object": FORBIDDEN,
        "iam list-users": (0, ["arn:aws:iam::123456789012:user/admin"], ""),
        "iam list-roles": (0, ["arn:aws:iam::123456789012:role/mx-dev"], ""),
        "iam simulate-principal-policy": (0, ["explicitDeny", "explicitDeny"], ""),
        "cloudtrail lookup-events": (0, {"Events": [
            {"EventName": "GetBucketPolicy", "Username": "mx-dev", "EventTime": "x"}]}, ""),
    }


def run(**override):
    """Load a fresh check.py (fresh `problems`), stub aws(), run main(); return (rc, errs, stdout)."""
    table = healthy()
    table.update(override)
    spec = importlib.util.spec_from_file_location("offsite_check_under_test", CHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls = []

    def aws(*args, ok_codes=(0,)):
        key = " ".join(args[:2])
        calls.append(key)
        assert key in table, f"unstubbed AWS call: {args}"
        ans = table[key]
        return ans(args) if callable(ans) else ans

    errs = []
    mod.aws, mod.DRY, mod.ACCEPT = aws, False, False
    with tempfile.TemporaryDirectory() as tmp:
        mod.STATE = Path(tmp) / "offsite-check.json"
        real_err = mod.errlog.err
        mod.errlog.err = lambda msg, *a, **k: errs.append(msg)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = mod.main()
        finally:
            mod.errlog.err = real_err
        state = json.loads(mod.STATE.read_text()) if mod.STATE.exists() else None
    return rc, errs, out.getvalue(), calls, state


# ---- healthy: exit 0, no err, the OK line, and every check really ran
rc, errs, out, calls, state = run()
check("healthy: main() returns 0", rc == 0, (rc, errs))
check("healthy: errlog.err never called", errs == [], errs)
check("healthy: stdout starts with the OK line", out.startswith(f"off-site bucket {BUCKET} OK"), out)
check("healthy: simulator saw both principals", "2 principals denied, 0 guarded" in out, out)
check("healthy: two read probes (canary and newest)", calls.count("s3api head-object") == 2, calls)
check("healthy: every check called AWS",
      {"s3api get-bucket-policy", "s3api head-object", "iam simulate-principal-policy",
       "cloudtrail lookup-events", "s3api list-objects-v2"} <= set(calls), calls)
check("healthy: policy fingerprint saved", bool(state and state.get("policy_sha256")), state)


def fails(name, needle, **override):
    rc, errs, out, _, _ = run(**override)
    check(f"{name}: main() returns 1", rc == 1, (rc, errs, out))
    check(f"{name}: an err names it ({needle!r})", any(needle in e for e in errs), errs)


# ---- 1. the lock: the read Deny removed
no_read_deny = {**POLICY, "Statement": [s for s in POLICY["Statement"] if s["Sid"] != "NobodyReads"]}
fails("check 1, read Deny removed", "unconditional Deny of s3:GetObject*",
      **{"s3api get-bucket-policy": (0, {"Policy": json.dumps(no_read_deny)}, "")})

# ---- 2. a real read: HEAD succeeds instead of 403
fails("check 2, HEAD returns rc 0", "READ ALLOWED", **{"s3api head-object": (0, {}, "")})

# ---- 3. the simulator: someone is allowed to read
fails("check 3, simulator says allowed", "SIMULATOR says",
      **{"iam simulate-principal-policy": (0, ["allowed", "explicitDeny"], "")})
# ... and the cycle-354 hole: a refused principal list is a problem, not a clean run
fails("check 3, list-users refused", "IAM list-users failed",
      **{"iam list-users": (254, None, "AccessDenied")})
fails("check 3, list-roles refused", "IAM list-roles failed",
      **{"iam list-roles": (254, None, "AccessDenied")})
fails("check 3, nobody to simulate", "covered NO principal",
      **{"iam list-users": (0, [], ""), "iam list-roles": (0, [], "")})
# ... and the same hole on the per-principal call: a simulator that evaluated nobody is no pass
fails("check 3, every simulate refused", "evaluated NO principal",
      **{"iam simulate-principal-policy": (254, None, "AccessDenied")})
fails("check 3, simulate returns empty", "no decision for",
      **{"iam simulate-principal-policy": (0, [], "")})
fails("check 3, simulate returns null", "no decision for",
      **{"iam simulate-principal-policy": (0, None, "")})
GUARD = "arn:aws:iam::123456789012:role/moprox-guard/moprox-offsite-upload"
GUARD_DENY = ("An error occurred (AccessDenied) when calling the SimulatePrincipalPolicy operation: "
              "User: arn:aws:sts::123456789012:assumed-role/moprox-agent-dev/x is not authorized to "
              f"perform: iam:SimulatePrincipalPolicy on resource: {GUARD} with an explicit deny in an "
              "identity-based policy: arn:aws:iam::123456789012:policy/moprox-guard/moprox-agent-dev-chores")
THROTTLE = (254, None, "An error occurred (ThrottlingException) ...: Rate exceeded")


def per_arn(answers):
    """Simulator answer per --policy-source-arn; principals not named are denied."""
    return lambda a: answers.get(a[a.index("--policy-source-arn") + 1], (0, ["explicitDeny"] * 2, ""))


two_roles = {"iam list-roles": (0, ["arn:aws:iam::123456789012:role/mx-dev", GUARD], "")}
# a guard-path role refused with the explicit deny, the others denied: the by-design skip is a pass
rc, errs, out, _, _ = run(**two_roles, **{"iam simulate-principal-policy":
                                          per_arn({GUARD: (254, None, GUARD_DENY)})})
check("check 3, guarded skip: main() returns 0", rc == 0, (rc, errs, out))
check("check 3, guarded skip: no err", errs == [], errs)
check("check 3, guarded skip: noted", "2 principals denied, 1 guarded" in out, out)
# the same guard-path role refused by a throttle: it was not covered, and that is loud
fails("check 3, guarded role throttled", GUARD, **two_roles,
      **{"iam simulate-principal-policy": per_arn({GUARD: THROTTLE})})
# a by-design skip and a real refusal in the SAME run: the note's refused clause must quote the
# refused principal's reason and not the guarded one's, or the operator reads the benign cause as
# the refusal (the two reasons are both 160-char heads of an "An error occurred (...)" message).
rc, errs, out, _, _ = run(**two_roles, **{"iam simulate-principal-policy": per_arn(
    {GUARD: (254, None, GUARD_DENY), "arn:aws:iam::123456789012:role/mx-dev": THROTTLE})})
check("check 3, guarded + refused: counted apart", "1 guarded" in out and "1 refused" in out, out)
check("check 3, guarded + refused: only the refusal's reason is quoted",
      "Rate exceeded" in out and GUARD_DENY[:60] not in out, out)
# an ordinary principal throttled: a problem, and the ARN and the CLI's reason reach the err
rc, errs, out, _, _ = run(**{"iam simulate-principal-policy": per_arn(
    {"arn:aws:iam::123456789012:role/mx-dev": THROTTLE})})
check("check 3, ordinary principal throttled: main() returns 1", rc == 1, (rc, errs, out))
check("check 3, ordinary principal throttled: ARN and reason in the err",
      any("role/mx-dev" in e and "Rate exceeded" in e for e in errs), errs)
# the shape this guard exists for: many roles, all but one refused off the guard path, one denied
many = [f"arn:aws:iam::123456789012:role/r{i}" for i in range(11)]
rc, errs, out, _, _ = run(**{"iam list-roles": (0, many, ""), "iam simulate-principal-policy":
                             per_arn({r: (254, None, GUARD_DENY.replace(GUARD, r)) for r in many})})
check("check 3, 11 of 12 refused off the guard path: main() returns 1", rc == 1, (rc, errs, out))
check("check 3, 11 of 12 refused: each refused role named",
      all(any(r + " (" in e for e in errs) for r in many), errs)
rc, errs, out, _, _ = run(**{"iam simulate-principal-policy": lambda a: (
    254, None, "An error occurred (AccessDenied) when calling the SimulatePrincipalPolicy "
    "operation: not authorized to perform: iam:SimulatePrincipalPolicy"
    if "role/mx-dev" in a[a.index("--policy-source-arn") + 1]
    else "An error occurred (ThrottlingException) ...: Rate exceeded")})
check("check 3, all refused: main() returns 1", rc == 1, (rc, errs, out))
check("check 3, all refused: every distinct reason reaches the err",
      any("AccessDenied" in e and "ThrottlingException" in e for e in errs), errs)

# ---- 4. changes: a PutBucketPolicy in CloudTrail
fails("check 4, CloudTrail PutBucketPolicy", "bucket configuration changed: PutBucketPolicy",
      **{"cloudtrail lookup-events": (0, {"Events": [
          {"EventName": "PutBucketPolicy", "Username": "someone", "EventTime": "x"}]}, "")})

# ---- 5. freshness: newest set older than MAX_AGE_DAYS
fails("check 5, newest set too old", "newest off-site upload is",
      **{"s3api list-objects-v2": (0, objects(newest_age=60), "")})

print(f"PASS  {len(ok)} checks")
