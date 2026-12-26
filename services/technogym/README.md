# Technogym lane: SUSPENDED since 2026-12-26

Suspended at the operator's request. Nothing fetches from mywellness and
nothing waits for it.

- `technogym-fetch.timer` is disabled on claude-dev.
- `PRE_RUN` in `services/agents/run.py` no longer pulls Technogym before coach runs.
- The `technogym-cardio` freshness lane is gone from `services/freshness/lanes.json`.
- Coach's instructions (`private-data/agents/coach/CLAUDE.md`, `notebook.md`) treat the lane as history.

The stored archive (`private-data/technogym/`, newest record 24 Nov 2026) stays, and the dashboard and
coach still read it for past sessions.

**To resume:** revert the commit that added this file, `systemctl enable --now technogym-fetch.timer`,
and undo coach's instructions. The fetcher walks `idCr` forward from the newest stored record, so it
picks up where it stopped.
