"""statements_import: the name comes from the statement's text, so identically named uploads
(Halifax serves every one as "Credit Card Statement.pdf") land as distinct files."""
import importlib
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
si = importlib.import_module("statements_import")

AMEX = """Prepared for   Membership Number   Date
MR X   xxxx-xxxxxx-11005   10/06/26
Statement Period                       From 11 May to 10 June 2026
"""
HAL = """ Your credit card statement          Your new balance   £1.00
 0{d} October 2026                     Minimum payment due   £5.00
 Halifax
"""


def test_classify():
    assert si.classify(AMEX) == ("amex", "2026-05-11_2026-06-10.pdf")
    wrap = AMEX.replace("11 May to 10 June 2026", "11 December to 10 January 2027")
    assert si.classify(wrap) == ("amex", "2026-12-11_2027-01-10.pdf")
    assert si.classify(AMEX.replace("11005", "51004"))[0] is None      # the other account
    assert si.classify(HAL.format(d=4)) == ("halifax", "2026-10-04.pdf")
    assert si.classify("HSBC Premier statement")[0] is None


def test_same_name_different_statements(tmp_path):
    si.STMT = tmp_path / "statements"
    si.pdf_text = lambda p: Path(p).read_text()
    a, b = tmp_path / "a" / "Credit Card Statement.pdf", tmp_path / "b" / "Credit Card Statement.pdf"
    for f, d in ((a, 4), (b, 5)):
        f.parent.mkdir()
        f.write_text(HAL.format(d=d))
    assert si.place(a) == ("imported", "halifax/2026-10-04.pdf")
    assert si.place(b) == ("imported", "halifax/2026-10-05.pdf")
    assert si.place(a) == ("present", "halifax/2026-10-04.pdf")         # same upload twice
    a.write_text(HAL.format(d=4) + "x")                                 # same date, other bytes
    assert si.place(a)[0] == "conflict"
    assert (tmp_path / "statements/halifax/2026-10-04.pdf").read_text() == HAL.format(d=4)


def test_amex_overlap_and_gaps(tmp_path):
    si.STMT = tmp_path
    si.pdf_text = lambda p: Path(p).read_text()
    (tmp_path / "amex").mkdir()
    (tmp_path / "halifax").mkdir()
    (tmp_path / "amex/2026-05-01_2026-06-10.pdf").write_text("old")
    (tmp_path / "amex/2026-07-11_2026-08-10.pdf").write_text("old")
    src = tmp_path / "x.pdf"
    src.write_text(AMEX)
    assert si.place(src)[0] == "conflict"                               # overlaps the first
    assert si.gaps() == ["amex: nothing between 2026-06-10 and 2026-07-11"]


if __name__ == "__main__":            # no pytest on the estate: python3 test_statements_import.py
    test_classify()
    for t in (test_same_name_different_statements, test_amex_overlap_and_gaps):
        with tempfile.TemporaryDirectory() as d:
            t(Path(d))
    print("statements_import: ok")
