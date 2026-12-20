# offsite: daily check of the write-only off-site backup bucket

The Proxmox host uploads a monthly (first Sunday) copy of every guest and its own config to `s3://moprox-backups`
(eu-west-2, Deep Archive). The bucket is write-only: a Deny in its policy stops every principal,
admins included, from reading, until the operator's admin account removes that statement. Design,
setup and recovery: moprox-homelab `host/offsite.md`.

`check.py` runs daily on claude-dev as MX DEV's read-only AWS role and raises (journal, err) when:

1. the read Deny or the admin-only guard is gone or weakened, or versioning, Object Lock
   (>= 180 days), ACLs-off or the public-access block changed; or the policy changed since last run;
2. a real read (HEAD on `canary/probe.txt` and on the newest backup) is NOT refused with 403
   (S3 checks permission before storage class, so this tests the Deep Archive objects too);
3. IAM's policy simulator says any user or role can read, or the user/role list cannot be read and
   nobody was simulated, or no principal at all got a decision from the simulator (MX DEV cannot simulate its own guarded roles; check 2 covers its own);
4. CloudTrail shows a Put/Delete/Create/Restore on the bucket in the last 26 h;
5. the newest monthly set is over 38 days old, lacks its MANIFEST.tsv, or is under 70% of the one
   before.

`check.py --dry-run` prints the same without saving the policy fingerprint. Install with
`install.sh` only after the bucket is set up, or it raises an incident a day.
