# services/training/analysis — session analysis engine

The classifier + peak/trough detection + per-type chart spec for running HR sessions, distilled
from the athlete's "workout chat 3" and handed off as a self-contained artefact. Entry point:

```python
from part_a_logic import Athlete
from part_a_revisions import analyse_safe
res = analyse_safe(hr_per_second, duration_min, Athlete(), sport_label, timestamps_s=None)
```

- **Per-second HR only** — `analyse_safe` will reject pre-binned input (R1 guard). Feed the raw
  1 Hz series, NOT the downsampled dashboard trace.
- Deps: numpy and scipy, both **required** (`apt install python3-numpy python3-scipy`). scipy is not
  only for the fits: `scipy.signal.find_peaks` IS the work-bout detector, and importing this package
  without it raises. It used to fall back to a dependency-free substitute, which reclassified 5 of
  the 25 published `vo2max` sessions as `tempo` — see moprox-memory/training-cat-depends-on-scipy.
  scipy.optimize additionally enables the bi-exp / envelope fits.
- `part_a_logic.py` = base logic; `part_a_revisions.py` = R1–R7 fixes, use `analyse_safe`.
- Validated against the full export: reproduces the trusted recent classifications and corrects
  two that the previous first-cut got wrong (interval sessions mislabelled tempo).
- Tempo vs easy (2026-12-28): a continuous run over the easy ceiling is `easy`, not `tempo`, when its
  60s-smoothed HR is still near peak after `TEMPO_END_MAX_MIN` (40) minutes: a tempo's hard part has
  ended by then, an easy run drifts to the finish. Raise the constant if tempo sessions get longer.
- Persona / commentary context (private, drives the training agent) lives in
  `odinlake/private-data: agents/training/training-context.md`.
