#!/usr/bin/env python3
"""weight_note.py: every row carries an offset-aware ts; refusals write nothing."""
import json, os, subprocess, sys, tempfile, unittest
from datetime import datetime, timedelta
from pathlib import Path

CLI = Path(__file__).resolve().parent / "weight_note.py"
sys.path.insert(0, str(CLI.parent))


def rid_of(row):
    import weight_note
    return weight_note.rid(row)


class T(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.log = Path(self.dir.name) / "w.jsonl"

    def tearDown(self):
        self.dir.cleanup()

    def run_cli(self, *args, hour="7"):
        env = dict(os.environ, WEIGHT_LOG=str(self.log), AGENT_ID="coach", WEIGHT_NOTE_HOUR=hour)
        return subprocess.run([sys.executable, str(CLI), *args], env=env,
                              capture_output=True, text=True)

    def rows(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_row_has_offset_aware_ts_first(self):
        p = self.run_cli("--kg", "73.4", "--time", "morning")
        self.assertEqual(p.returncode, 0, p.stderr)
        (r,) = self.rows()
        self.assertEqual(next(iter(r)), "ts")
        ts = datetime.fromisoformat(r["ts"])
        self.assertIsNotNone(ts.utcoffset())
        self.assertLess(abs((datetime.now().astimezone() - ts).total_seconds()), 60)
        self.assertEqual((r["kg"], r["time"], r["scale"], r["source"], r["agent"], r["approx"]),
                         (73.4, "morning", "tanita", "operator", "coach", False))
        self.assertEqual(r["date"], ts.date().isoformat())
        self.assertNotIn("reference", r)
        self.assertNotIn("exclude", r)
        self.assertEqual(r["model"], "HD-395")          # the live scale, without being asked
        self.assertEqual(json.loads(p.stdout), r)
        self.assertNotIn("retired", p.stderr)

    def test_explicit_tanita_is_the_primary_series_too(self):
        self.run_cli("--kg", "75.4", "--time", "evening", "--reported-late", "--scale", "tanita", "--note", "pair")
        (r,) = self.rows()
        self.assertNotIn("reference", r)
        self.assertEqual((r["scale"], r["model"], r["note"]), ("tanita", "HD-395", "pair"))

    def test_retired_salter_is_accepted_as_reference_and_says_so(self):
        p = self.run_cli("--kg", "73.4", "--time", "morning", "--scale", "salter")
        self.assertEqual(p.returncode, 0, p.stderr)
        (r,) = self.rows()
        self.assertIs(r["reference"], True)
        self.assertEqual(r["scale"], "salter")
        self.assertNotIn("model", r)
        self.assertEqual(list(r)[-3:], ["scale", "reference", "note"])
        self.assertEqual(len([l for l in p.stderr.splitlines() if "retired" in l]), 1)

    def test_old_tanita_is_reference(self):
        p = self.run_cli("--kg", "73.8", "--time", "morning", "--model", "BC-730")    # no --scale
        self.assertEqual(p.returncode, 0, p.stderr)
        (r,) = self.rows()
        self.assertIs(r["reference"], True)
        self.assertEqual(list(r)[-4:], ["scale", "model", "reference", "note"])
        self.assertEqual((r["scale"], r["model"]), ("tanita", "BC-730"))

    def test_views_print_reference_from_the_rule_not_from_the_file(self):
        """The HD-395 rows written while every Tanita row was flagged are the primary series."""
        sys.path.insert(0, str(CLI.parent))
        import weight_note
        base = {"date": "2026-11-26", "time": "evening", "kg": 75.0, "approx": False,
                "source": "operator", "agent": "coach", "note": ""}
        raw = [dict(base),                                                       # no ts, no scale
               dict(base, ts="2026-11-21T21:51:00+00:00", scale="salter"),
               dict(base, ts="2026-11-21T21:51:00+00:00", scale="tanita", model="BC-730", reference=True),
               dict(base, ts="2026-11-26T06:19:32+00:00", scale="tanita", model="HD-395", reference=True),
               dict(base, ts="2026-11-26T21:37:37+00:00", scale="tanita", model="HD-395", reference=True),
               dict(base, ts="2026-11-26T22:37:37+01:00", scale="tanita", model="HD-395", reference=True),
               dict(base, ts="2026-11-26T22:36:59+01:00", scale="tanita", model="HD-395", reference=True),
               dict(base, ts="2026-12-08T06:26:14+00:00", scale="tanita", model="BC-730", reference=True),
               dict(base, ts="2026-12-08T06:26:14+00:00", scale="tanita", model="HD-395"),
               dict(base, ts="2026-12-08T06:26:15+00:00", scale="salter")]
        want = [False, False, True, True, False, False, True, True, False, True]
        self.log.write_text("".join(json.dumps(r) + "\n" for r in raw))
        for flag in ("--live", "--show"):
            p = self.run_cli(flag)
            self.assertEqual(p.returncode, 0, p.stderr)
            shown = [json.loads(l) for l in p.stdout.splitlines()]
            self.assertEqual([r.get("reference", False) for r in shown], want, flag)
            self.assertEqual([r["rid"] for r in shown], [weight_note.rid(r) for r in raw], flag)
        self.assertEqual(self.rows(), raw)                                       # the file is untouched

    def test_tanita_model_defaults_to_the_current_one_right_after_scale(self):
        self.run_cli("--kg", "75.4", "--time", "evening", "--reported-late", "--scale", "tanita")
        (r,) = self.rows()
        self.assertEqual(r["model"], "HD-395")
        keys = list(r)
        self.assertEqual(keys[keys.index("scale"):], ["scale", "model", "note"])

    def test_tanita_model_can_name_the_old_one(self):
        p = self.run_cli("--kg", "75.4", "--time", "evening", "--reported-late", "--scale", "tanita",
                         "--model", "BC-730")
        self.assertEqual(p.returncode, 0, p.stderr)
        (r,) = self.rows()
        self.assertEqual((r["scale"], r["model"]), ("tanita", "BC-730"))

    def test_exclude_reason_is_a_field_before_note(self):
        p = self.run_cli("--kg", "72.4", "--time", "morning", "--exclude", "illness",
                         "--note", "fever 38 C")
        self.assertEqual(p.returncode, 0, p.stderr)
        (r,) = self.rows()
        self.assertEqual((r["exclude"], r["note"]), ("illness", "fever 38 C"))
        self.assertNotIn("reference", r)
        self.assertEqual(list(r)[-2:], ["exclude", "note"])

    def test_tanita_and_exclude_carry_both(self):
        self.run_cli("--kg", "75.5", "--time", "evening", "--reported-late", "--scale", "tanita",
                     "--exclude", "illness")
        (r,) = self.rows()
        self.assertNotIn("reference", r)
        self.assertEqual(r["exclude"], "illness")
        self.assertEqual(list(r)[-3:], ["model", "exclude", "note"])
        self.log.unlink()
        self.run_cli("--kg", "75.5", "--time", "evening", "--reported-late", "--model", "BC-730",
                     "--exclude", "illness")
        (r,) = self.rows()
        self.assertEqual(list(r)[-3:], ["reference", "exclude", "note"])

    def test_unknown_time_is_null_and_date_is_kept(self):
        self.run_cli("--kg", "71", "--time", "unknown", "--date", "2026-08-23", "--approx")
        (r,) = self.rows()
        self.assertIsNone(r["time"])
        self.assertEqual((r["date"], r["approx"]), ("2026-08-23", True))

    def test_appends(self):
        self.run_cli("--kg", "73.4", "--time", "morning")
        self.run_cli("--kg", "74.4", "--time", "evening", hour="21")
        self.assertEqual([r["kg"] for r in self.rows()], [73.4, 74.4])

    def live(self):
        p = self.run_cli("--live")
        return [json.loads(l) for l in p.stdout.splitlines()]

    def test_morning_in_the_evening_is_refused_until_confirmed(self):
        """2026-12-07: an evening reading sent at 21:36 was logged as that morning's."""
        p = self.run_cli("--kg", "72.9", "--time", "morning", hour="21")
        self.assertEqual(p.returncode, 2)
        self.assertIn("ASK the operator", p.stderr)
        self.assertFalse(self.log.exists())
        p = self.run_cli("--kg", "72.9", "--time", "evening", hour="6")
        self.assertEqual(p.returncode, 2)
        # --date <today> is today: the guard resolves the date, it does not test for the flag
        today = datetime.now().date().isoformat()
        for time, hour in (("morning", "21"), ("evening", "6")):
            p = self.run_cli("--kg", "72.9", "--time", time, "--date", today, hour=hour)
            self.assertEqual(p.returncode, 2, (time, p.stderr))
            self.assertIn("ASK the operator", p.stderr)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.run_cli("--kg", "72.9", "--time", "morning", "--reported-late",
                                      hour="21").returncode, 0)
        self.assertIs(self.rows()[0]["reported_late"], True)
        self.assertEqual(self.run_cli("--kg", "72.9", "--time", "morning", "--date", "2026-12-01",
                                      hour="21").returncode, 0)
        self.assertEqual(self.run_cli("--kg", "72.9", "--time", "unknown", hour="21").returncode, 0)
        self.assertEqual(len(self.rows()), 3)
        self.assertNotIn("reported_late", self.rows()[1])       # a past date never hit the guard
        # the flag on a reading the clock agrees with records nothing
        self.run_cli("--kg", "72.9", "--time", "evening", "--reported-late", hour="21")
        self.assertNotIn("reported_late", self.rows()[3])
        # on a past-dated row an explicit confirmation is written, not dropped (i-20261208-101102)
        for time, hour in (("morning", "21"), ("evening", "6"), ("evening", "21")):
            self.assertEqual(self.run_cli("--kg", "72.9", "--time", time, "--date", "2026-12-01",
                                          "--reported-late", hour=hour).returncode, 0)
            self.assertIs(self.rows()[-1]["reported_late"], True, (time, hour))
            self.assertEqual(list(self.rows()[-1])[:4], ["ts", "date", "time", "reported_late"])

    def test_no_time_goes_by_the_clock(self):
        """Operator's rule 2026-12-08: unless he says otherwise, go by the clock."""
        for kg, hour, want in (("73.1", "6", "morning"), ("73.2", "11", "morning"),
                               ("73.3", "12", "evening"), ("73.4", "21", "evening")):
            p = self.run_cli("--kg", kg, hour=hour)
            self.assertEqual(p.returncode, 0, p.stderr)
            r = self.rows()[-1]
            self.assertEqual((r["time"], r["time_from_clock"]), (want, True), hour)
        # his word wins, and an explicit --time is not marked as from the clock
        self.run_cli("--kg", "73.3", "--time", "evening", hour="21")
        self.assertNotIn("time_from_clock", self.rows()[-1])
        # amend a clock guess
        first = self.rows()[0]                          # labelled morning by the clock at 06
        p = self.run_cli("--kg", "73.3", "--time", "evening", "--supersedes", rid_of(first), hour="21")
        self.assertEqual(p.returncode, 0, p.stderr)
        # a past date has no clock to go by
        p = self.run_cli("--kg", "73.3", "--date", "2026-12-01", hour="21")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--time is required with a past", p.stderr)

    def test_future_date_is_refused_at_any_hour(self):
        """A future --date is not today, so it used to pass the clock guard unmarked."""
        tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
        for time, hour, day in (("morning", "21", tomorrow), ("evening", "6", tomorrow),
                                ("morning", "7", tomorrow), ("evening", "21", tomorrow),
                                ("morning", "7", "2030-01-01"), ("unknown", "7", tomorrow)):
            p = self.run_cli("--kg", "72.9", "--time", time, "--date", day, hour=hour)
            self.assertEqual(p.returncode, 2, (time, hour, day, p.stderr))
            self.assertIn("is in the future", p.stderr)
        # --reported-late confirms the time of day, not a date that has not happened
        p = self.run_cli("--kg", "72.9", "--time", "morning", "--date", tomorrow,
                         "--reported-late", hour="21")
        self.assertEqual(p.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_supersedes_replaces_a_row(self):
        p = self.run_cli("--kg", "72.9", "--time", "morning")
        bad = p.stderr.split()[1]
        self.run_cli("--kg", "71.0", "--time", "morning")
        p = self.run_cli("--kg", "72.9", "--time", "evening", "--supersedes", bad, hour="21")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.rows()[-1]["supersedes"], bad)
        self.assertEqual([(r["time"], r["kg"]) for r in self.live()],
                         [("morning", 71.0), ("evening", 72.9)])
        shown = [json.loads(l) for l in self.run_cli("--show").stdout.splitlines()]
        self.assertEqual(len(shown), 3)
        self.assertEqual(shown[0]["superseded_by"], shown[2]["rid"])
        # a row already corrected cannot be corrected again
        p = self.run_cli("--kg", "70", "--time", "morning", "--supersedes", bad)
        self.assertEqual(p.returncode, 2)

    def test_supersedes_by_ts_and_unknown_ref(self):
        self.run_cli("--kg", "72.9", "--time", "morning")
        ts = self.rows()[0]["ts"]
        p = self.run_cli("--kg", "73.0", "--time", "morning", "--supersedes", ts)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([r["kg"] for r in self.live()], [73.0])
        p = self.run_cli("--kg", "73.0", "--time", "morning", "--supersedes", "ffffffffffff")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(len(self.rows()), 2)

    def test_retract_leaves_no_live_row(self):
        self.run_cli("--kg", "72.9", "--time", "morning")
        self.run_cli("--kg", "72.9", "--time", "evening", hour="21")
        ts = self.rows()[0]["ts"]
        self.assertEqual(self.run_cli("--retract", ts).returncode, 2)       # no reason
        self.assertEqual(self.run_cli("--retract", ts, "--kg", "1", "--note", "x").returncode, 2)
        p = self.run_cli("--retract", ts[:0] + self.run_cli("--show").stdout.split('"rid": "')[1][:12],
                         "--note", "was the evening reading")
        self.assertEqual(p.returncode, 0, p.stderr)
        tomb = self.rows()[-1]
        self.assertEqual((tomb["exclude"], tomb["kg"]), ("retracted", 72.9))
        self.assertEqual([(r["time"], r["kg"]) for r in self.live()], [("evening", 72.9)])

    # --- a correction takes its side of the scale switch, and its default scale/model, from the
    # --- row it corrects (i-20261208-174127). Pre-switch rows are seeded straight into the log.
    PRE = {"date": "2026-11-26", "time": "morning", "kg": 74.2, "approx": False,
           "source": "operator", "agent": "coach", "note": ""}

    def seed(self, **kw):
        row = dict(self.PRE, **kw)
        with self.log.open("a") as f:
            f.write(json.dumps(row) + "\n")
        return row

    def correct(self, ref, *extra):
        p = self.run_cli("--kg", "74.0", "--time", "morning", "--date", "2026-11-26",
                         "--supersedes", ref, *extra)
        self.assertEqual(p.returncode, 0, p.stderr)
        return self.rows()[-1], p

    def shown(self, flag="--live"):
        p = self.run_cli(flag)
        self.assertEqual(p.returncode, 0, p.stderr)
        return [json.loads(l) for l in p.stdout.splitlines()]

    def test_bare_correction_of_a_pre_switch_salter_row_stays_primary_salter(self):
        self.seed(ts="2026-11-26T06:19:32+00:00", scale="salter")
        r, p = self.correct("2026-11-26T06:19:32+00:00")
        self.assertEqual(r["scale"], "salter")
        self.assertNotIn("model", r)
        self.assertNotIn("reference", r)
        self.assertNotIn("retired", p.stderr)
        self.assertEqual(list(r)[-3:], ["scale", "supersedes", "note"])
        (live,) = self.shown()
        self.assertEqual(live["kg"], 74.0)
        self.assertNotIn("reference", live)

    def test_bare_correction_of_a_row_without_scale_or_ts_is_salter(self):
        for kw in ({"ts": "2026-11-12T06:10:00+00:00"}, {}):          # no `scale`; no `ts` either
            self.log.write_text("")
            t = self.seed(**kw)
            sys.path.insert(0, str(CLI.parent))
            import weight_note
            r, p = self.correct(weight_note.rid(t))
            self.assertEqual(r["scale"], "salter", kw)
            self.assertNotIn("model", r)
            self.assertNotIn("reference", r)
            self.assertNotIn("retired", p.stderr)

    def test_bare_correction_of_a_pre_switch_tanita_row_stays_reference(self):
        for model in ("HD-395", "BC-730"):
            self.log.write_text("")
            self.seed(ts="2026-11-26T06:19:40+00:00", scale="tanita", model=model, reference=True)
            r, _ = self.correct("2026-11-26T06:19:40+00:00")
            self.assertEqual((r["scale"], r["model"]), ("tanita", model))
            self.assertIs(r["reference"], True)
            (live,) = self.shown()
            self.assertIs(live["reference"], True, model)

    def test_correction_of_a_correction_keeps_the_roots_side(self):
        self.seed(ts="2026-11-26T06:19:32+00:00", scale="salter")
        first, _ = self.correct("2026-11-26T06:19:32+00:00")
        self.assertGreater(datetime.fromisoformat(first["ts"]),
                           datetime.fromisoformat("2026-11-26T21:37:00+00:00"))
        sys.path.insert(0, str(CLI.parent))
        import weight_note
        second, p = self.correct(weight_note.rid(first))
        self.assertEqual(second["scale"], "salter")
        self.assertNotIn("reference", second)
        self.assertNotIn("retired", p.stderr)
        (live,) = self.shown()
        self.assertEqual(live["rid"], weight_note.rid(second))
        self.assertNotIn("reference", live)
        self.assertEqual([r.get("reference", False) for r in self.shown("--show")], [False] * 3)

    def test_explicit_scale_on_a_correction_wins_and_is_judged_on_the_targets_side(self):
        self.seed(ts="2026-11-26T06:19:32+00:00", scale="salter")
        r, _ = self.correct("2026-11-26T06:19:32+00:00", "--scale", "tanita")
        self.assertEqual((r["scale"], r["model"]), ("tanita", "HD-395"))
        self.assertIs(r["reference"], True)               # the HD-395 was not primary then
        self.log.write_text("")
        self.seed(ts="2026-11-26T06:19:32+00:00", scale="salter")
        r, _ = self.correct("2026-11-26T06:19:32+00:00", "--model", "BC-730")   # implies tanita
        self.assertEqual((r["scale"], r["model"], r["reference"]), ("tanita", "BC-730", True))

    def test_correction_of_a_post_switch_row_is_unchanged(self):
        sys.path.insert(0, str(CLI.parent))
        import weight_note
        self.run_cli("--kg", "73.4", "--time", "morning")
        (t,) = self.rows()
        p = self.run_cli("--kg", "73.5", "--time", "morning", "--supersedes", weight_note.rid(t))
        self.assertEqual(p.returncode, 0, p.stderr)
        r = self.rows()[-1]
        self.assertEqual((r["scale"], r["model"]), ("tanita", "HD-395"))
        self.assertNotIn("reference", r)
        p = self.run_cli("--kg", "73.6", "--time", "morning", "--supersedes", weight_note.rid(r),
                         "--scale", "salter")
        self.assertEqual(p.returncode, 0, p.stderr)
        r = self.rows()[-1]
        self.assertEqual(r["scale"], "salter")
        self.assertIs(r["reference"], True)               # the Salter after its retirement
        self.assertEqual(len([l for l in p.stderr.splitlines() if "retired" in l]), 1)

    def test_retract_of_a_pre_switch_row_takes_the_targets_side(self):
        self.seed(ts="2026-11-26T06:19:32+00:00", scale="salter")
        p = self.run_cli("--retract", "2026-11-26T06:19:32+00:00", "--note", "never given")
        self.assertEqual(p.returncode, 0, p.stderr)
        tomb = self.rows()[-1]
        self.assertEqual((tomb["scale"], tomb["exclude"]), ("salter", "retracted"))
        self.assertNotIn("reference", tomb)
        self.assertEqual([r.get("reference", False) for r in self.shown("--show")], [False, False])
        self.assertEqual(self.shown(), [])
        self.log.write_text("")
        self.seed(ts="2026-11-26T06:19:40+00:00", scale="tanita", model="HD-395", reference=True)
        self.run_cli("--retract", "2026-11-26T06:19:40+00:00", "--note", "never given")
        self.assertIs(self.rows()[-1]["reference"], True)

    def test_unresolvable_supersedes_falls_back_to_the_rows_own_ts(self):
        self.seed(ts="2026-12-01T06:00:00+00:00", scale="salter", supersedes="feedfacefeed")
        self.seed(ts="2026-11-20T06:00:00+00:00", scale="salter", supersedes="feedfacefeed")
        self.assertEqual([r.get("reference", False) for r in self.shown("--show")], [True, False])

    def test_persona_name_is_refused_and_writes_nothing(self):
        """--agent takes an estate AGENT_ID, not the persona name a prompt gave the session."""
        if not (Path.home() / "projects/private-data/agents/coach").is_dir():
            self.skipTest("no agent registry on this host")
        p = self.run_cli("--kg", "73.4", "--time", "morning", "--agent", "odinlake-ai-coach")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertFalse(self.log.exists())
        self.assertIn("coach", p.stderr)

    def test_dev_session_instance_ids_are_agent_ids(self):
        """A moprox-dev@ instance id is an agent id whether or not agents/ has a directory for it:
        the unit exports it as %i. (one|two|three were retired on 2026-12-10; dev and cook remain.)"""
        if not (Path.home() / "projects/private-data/agents/coach").is_dir():
            self.skipTest("no agent registry on this host")
        for inst in ("dev", "cook", "bard"):
            p = self.run_cli("--kg", "73.4", "--time", "morning", "--agent", inst)
            self.assertEqual(p.returncode, 0, (inst, p.stderr))
        self.assertEqual([r["agent"] for r in self.rows()], ["dev", "cook", "bard"])

    def test_refusals_write_nothing(self):
        for args in (["--kg", "73.4", "--date", "2026-12-01"],                # past date, no --time
                     ["--kg", "73.4", "--time", "noon"],
                     ["--kg", "73.4", "--time", "morning", "--date", "25 Nov"],
                     ["--kg", "734", "--time", "morning"],
                     ["--kg", "nan", "--time", "morning"],
                     ["--kg", "heavy", "--time", "morning"],
                     ["--kg", "73.4", "--time", "morning", "--ts", "2026-01-01T00:00:00+00:00"],
                     ["--kg", "73.4", "--time", "morning", "--exclude", "ILL today"],
                     ["--kg", "73.4", "--time", "morning", "--exclude", ""],
                     ["--kg", "73.4", "--time", "morning", "--exclude", "Illness"],
                     ["--kg", "73.4", "--time", "morning", "--exclude", "x"],
                     ["--kg", "73.4", "--time", "morning", "--exclude"],
                     ["--kg", "73.4", "--time", "morning", "--scale", "salter", "--model", "BC-730"],
                     ["--kg", "75.4", "--time", "evening", "--reported-late", "--scale", "tanita", "--model", "hd395"],
                     ["--kg", "75.4", "--time", "evening", "--reported-late", "--scale", "tanita", "--model"],
                     ["--time", "morning"]):
            p = self.run_cli(*args)
            self.assertEqual(p.returncode, 2, args)
            self.assertFalse(self.log.exists(), args)


if __name__ == "__main__":
    unittest.main()
