#!/usr/bin/env python3
"""The two rules of cases.py that the experiment's result rests on: which fact counts as an answer
to an audit objection, and how the cases are split. Synthetic input, no network, no state dir.

    python3 services/loop/lessons/test_cases.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cases

results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"\n     got  {got!r}\n     want {want!r}"))


# ---- the description pattern -------------------------------------------------------------------
check("single objection", cases.answers("The cycle-1207 [claim] objection is CONCEDED in full and reproduces"),
      (1207, "CONCEDED"))
check("both objections", cases.answers("Both cycle-634 objections are CONCEDED; the cadence argument is VOID"),
      (634, "CONCEDED"))
check("both prongs", cases.answers("Both prongs of the cycle-88 [claim] objection are CONCEDED."), (88, "CONCEDED"))
check("upheld, 'cycle N' with a space", cases.answers("The cycle 901 [check] objection is UPHELD: the mutant"),
      (901, "UPHELD"))
check("refuted is read (the caller drops it)", cases.answers("The cycle-70 objection is REFUTED on the record"),
      (70, "REFUTED"))
check("prose about a dispute is not an answer", cases.answers("cycle 584 was then DISPUTED and nothing answered it"), None)
check("a verdict in another sentence is not an answer",
      cases.answers("Measured at cycle-90. A later note says the objection is CONCEDED"), None)
check("a verdict far into the text is not an opening",
      cases.answers("x" * 300 + " The cycle-5 objection is CONCEDED"), None)
check("None", cases.answers(None), None)

check("description line, quoted",
      cases.description('---\nname: a-b\ndescription: "The cycle-12 objection is CONCEDED…"\nmetadata:\n---\n# t\n'),
      "The cycle-12 objection is CONCEDED…")
check("no description line", cases.description("---\nname: a\n---\n"), "")

# ---- the digest row ----------------------------------------------------------------------------
H = "DISPUTED — the verifier passed but the audit objected\n"
check("digest: claim then objections", cases.digest_claim(H + "The claim.\nline two\n\n[claim] not so"),
      ("The claim.\nline two", False))
check("digest: cut inside the claim", cases.digest_claim(H + "The claim that runs to the cap"),
      ("The claim that runs to the cap", True))
check("digest: a disputed CHANGE is not a claim", cases.digest_claim("DISPUTED: the change passed its differential"),
      (None, False))

# ---- the split ---------------------------------------------------------------------------------
# 20 disputes, cycles 100..119. Odd cycles carry a [check] objection. 104 has no claim text.
# 112 is itself the answer to 108.
pairs = {n: {"has_claim": n != 104, "lenses": ["check", "claim"] if n % 2 else ["claim"],
             "is_answer": n == 112, "answers_n": 108 if n == 112 else None} for n in range(100, 120)}
# Controls 90..139 (never a pair cycle); every fifth is an answer; 125 answers training dispute 107.
controls = {n: {"is_answer": n % 5 == 0, "answers_n": 107 if n == 125 else (1 if n % 5 == 0 else None)}
            for n in list(range(90, 100)) + list(range(120, 140))}
s = cases.split(pairs, controls, seed=7, n_test=6, n_control=6, n_train=8)
check("test = the most recent with claim text", s["test_disputed"], [114, 115, 116, 117, 118, 119])
check("lowest test N", s["lowest_test_n"], 114)
check("train: 4 with [check], 4 [claim] only, most recent, below the test range",
      (s["train_with_check"], s["train_claim_only"]), ([107, 109, 111, 113], [106, 108, 110, 112]))
s2 = cases.split({**pairs, 115: {**pairs[115], "is_answer": True, "answers_n": 113}}, controls,
                 seed=7, n_test=6, n_control=6, n_train=8)
check("a dispute that a test claim answers stays out of training", 113 in s2["train"], False)
check("...and is named", s2["excluded_from_train_answered_by_test"], [113])
check("controls: the count asked for, in the test cycle range, never a pair",
      (len(s["test_control"]), all(n >= 114 and n not in pairs for n in s["test_control"])), (6, True))
check("controls: as many answers as the test disputes hold",
      (sum(controls[n]["is_answer"] for n in s2["test_control"]), s2["test_answers"]), (1, 1))
check("controls: none that answers a training dispute", 125 in s2["test_control"], False)
check("the three sets are disjoint",
      len(set(s["test_disputed"]) | set(s["test_control"]) | set(s["train"])), 6 + 6 + 8)
check("deterministic", cases.split(pairs, controls, seed=7, n_test=6, n_control=6, n_train=8), s)
check("the seed moves the control draw only",
      [cases.split(pairs, controls, seed=8, n_test=6, n_control=6, n_train=8)[k] for k in ("test_disputed", "train")],
      [s["test_disputed"], s["train"]])
check("nothing short", s["short"], [])

few = {n: p for n, p in pairs.items() if n >= 110}
check("too few to train on is said, not hidden",
      cases.split(few, controls, seed=7, n_test=6, n_control=6, n_train=8)["short"], ["train: 4 of 8"])
odd = {n: {**p, "lenses": ["claim"]} for n, p in pairs.items()}
s3 = cases.split(odd, controls, seed=7, n_test=6, n_control=6, n_train=8)
check("one kind short: filled from the other", (s3["train_with_check"], len(s3["train_claim_only"])), ([], 8))

print("\n%d/%d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
