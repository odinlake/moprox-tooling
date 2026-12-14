#!/usr/bin/env python3
"""findings_route: whose desk a finding lands on, and reading the judge's answer.

    python3 services/forward/tests/test_findings_route.py
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import findings_route as f

for slug, desc, want in [
    ("ultrahuman-night-rhr-echo", "night_rhr_avg carries no information of its own", "coach"),
    ("wattbike-hub-holds-unpulled-rides", "", "coach"),
    ("primary-weight-series-one-usable-morning", "", "coach"),
    ("netflix-booked-as-transport", "Every Netflix charge the estate holds is booked as Transport", "valet"),
    ("swedbank-session-pre-expiry-unread", "", "valet"),
    ("octopus-dd-absent-from-finance-lanes", "", "valet"),
    ("logview-multihost-answers-one-host", "search_logs answers a multi-host list from one host", None),
    ("yoto-shuffle-twin-loses-to-the-rows-map", "", None),
    # money wins over health when both appear: checked in ROUTES order
    ("finance-statements-stamp-now-tracks-the-mail", "the Amex reminder mail keeps arriving", "valet"),
    # a word inside another word does not route: "spring" is not "ring"
    ("offspring-cache-key-collides", "the spring clean", None),
]:
    assert f.route(slug, desc) == want, (slug, f.route(slug, desc), want)

items = f.parse('Done.\n```json\n{"items": [{"slug": "a-b", "keep": true, "why": "x"}]}\n```')
assert items == [{"slug": "a-b", "keep": True, "why": "x"}], items
try:
    f.parse("I kept two of them."); raise AssertionError("accepted an answer with no JSON")
except ValueError:
    pass
print("test_findings_route: ok")
