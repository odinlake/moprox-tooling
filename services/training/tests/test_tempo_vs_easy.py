"""A continuous run over 160 bpm is tempo only if its hard part ends; HR held to the end is easy."""
import sys
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analysis import engine as E

ATH = E.Athlete()


def _run(segments):
    return np.concatenate([np.linspace(a, b, int(m * 60)) for a, b, m in segments])


def test_tempo_with_cooldown_stays_tempo():
    hr = _run([(120, 150, 5), (150, 172, 3), (172, 176, 27), (176, 140, 10)])
    assert E.classify_session(hr, 45, ATH).session_type == "tempo"


def test_easy_run_drifting_over_ceiling_is_easy():
    hr = _run([(120, 150, 5), (150, 168, 40)])
    assert E.classify_session(hr, 45, ATH).session_type == "easy"


def test_easy_under_ceiling_unchanged():
    hr = _run([(120, 145, 5), (145, 155, 40)])
    assert E.classify_session(hr, 45, ATH).session_type == "easy"
