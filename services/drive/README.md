# services/drive: command-line Google Drive for the agents

Two commands, both symlinked into `~/.local/bin` on claude-dev:

    ln -sf /opt/moprox-tooling/services/drive/gdrive    /home/mikael/.local/bin/gdrive
    ln -sf /opt/moprox-tooling/services/drive/drive-put /home/mikael/.local/bin/drive-put

## gdrive (use this)

    gdrive put FILE_OR_DIR... --to DEST [--name NAME]   upload, any size, many files, whole directories
    gdrive get SRC [LOCAL_DIR]                           download a file or a folder (Google Docs export to PDF/XLSX)
    gdrive ls [DEST]                                     list a folder
    gdrive find TEXT                                     search names and contents
    gdrive mkdir DEST                                    create a folder path

DEST / SRC: a Drive URL or id, `/Path/From/My Drive`, or a path relative to `/agent`.
`--json` (before the verb) prints one JSON object per line.

Why it exists: the Drive connectors cap uploads at 10 MB, take one file per call and only accept chat
attachments. On 2026-12-06 an Axis chat needed about two minutes for 15 photos and then failed on a
19 MB video. `gdrive put` sent that video in 5 s and a 30 MB file in under 15 s.

- Uploads are chunked and resumable, retried on 429/5xx, and checksum-verified against Drive.
- A re-run skips files already there with the same name and content, so retrying is safe.
- One failed file does not stop the rest; failures are listed at the end and the exit code is 1.
- Auth: service account + domain-wide delegation as the operator, scopes `drive.readonly` +
  `drive.file`. So it reads everything and creates anywhere, but can only rename, move, overwrite or
  trash what this tool created. No delete verb, on purpose.

## drive-put (kept for the agents whose allowlist names it)

    drive-put <file> [folder] [--name N]     one file into /agent/<folder>

Same auth. New work should call `gdrive put`.

Tests: `python3 services/drive/tests/test_gdrive.py` (pure, no network).
