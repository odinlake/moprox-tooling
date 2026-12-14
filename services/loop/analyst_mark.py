#!/usr/bin/env python3
"""Mark an analyst finding as worth having, or not. The operator's lever on the analyst's cadence.

    analyst-mark up <slug>      # counts as a credit (two in 7 days raise the analyst a level)
    analyst-mark down <slug>    # it earns nothing, from anyone, ever
    analyst-mark status         # level, recent credits

Any agent the operator is talking to runs this for him when he reacts to a finding, for instance
to the two the Monday roundup shows. Marks are the operator's: `--by coach|valet` is for
findings_route.py only. The file is private-data/estate/analyst-marks.jsonl (committed by the
hourly sweep, pulled by the loop box before each cycle). Rule and reasons: cadence.py.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import cadence


def main(argv):
    if argv[:1] == ["status"]:
        sys.argv = ["cadence.py", "analyst"]
        return cadence.main()
    by = "operator"
    if "--by" in argv:
        i = argv.index("--by"); by = argv[i + 1]; argv = argv[:i] + argv[i + 2:]
    if len(argv) != 2 or argv[0] not in ("up", "down"):
        print(__doc__.strip(), file=sys.stderr)      # hand-run usage error, not a unit failure
        return 2
    try:
        cadence.mark(argv[1], argv[0], by)
    except ValueError as exc:
        print(f"analyst-mark: {exc}", file=sys.stderr)
        return 2
    print(f"marked {argv[1]} {argv[0]} (by {by})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
