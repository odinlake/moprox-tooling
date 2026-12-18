"""statements_import: the name comes from the statement's text, so identically named uploads
(Halifax serves every one as "Credit Card Statement.pdf") land as distinct files."""
import importlib
import json
import shutil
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
    assert si.classify("HSBC Premier leaflet")[0] is None
    # A bank statement names the card companies as payees: the letterhead decides, not a mention.
    hsbc = """   Your HSBC Premier Statement
2 December 2025 to 1 January 2026
Dr X      40-03-16   11752111   246
24 Dec 25  DD  AMERICAN EXPRESS   5,359.12
30 Dec 25  DD  HALIFAX   10.00   Membership Number
"""
    assert si.classify(hsbc) == ("hsbc", "2025-12-02_2026-01-01.pdf")
    assert si.classify(hsbc.replace("11752111", "90222208"))[0] is None


def test_csv_export(tmp_path):
    si.STMT = tmp_path / "statements"
    a = tmp_path / "HSBC_transaction_history.csv"
    a.write_text('14/12/2026,Someone BP,-51.00\n28/11/2026,X TFR,"-2,000.00"\n')
    assert si.place(a) == ("imported", "hsbc/export-2026-11-28_2026-12-14.csv")
    assert si.place(a)[0] == "present"
    a.write_text('14/12/2026,Someone BP,-51.00\n14/12/2026,New VIS,-3.00\n28/11/2026,X TFR,"-2,000.00"\n')
    st, name = si.place(a)                      # same days, more rows: kept beside the first
    assert st == "imported" and name.startswith("hsbc/export-2026-11-28_2026-12-14-")
    a.write_text("Date,Thing\nfoo,bar\n")
    assert si.place(a)[0] == "not-ours"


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
    assert si.place(src)[0] == "overlap"                                # overlaps the first
    assert si.gaps() == ["amex: nothing between 2026-06-10 and 2026-07-11"]


def _run(tmp_path, card, archived, upload):
    """main() over one candidate, with Drive and the journal stubbed. -> (fetches, errs, state)"""
    si.STMT, si.STATE, si.FILED = tmp_path / "s", tmp_path / "state.json", tmp_path / "filed.jsonl"
    si.pdf_text = lambda p: Path(p).read_text()
    (si.STMT / card).mkdir(parents=True)
    for n, body in archived.items():
        (si.STMT / card / n).write_text(body)
    src = tmp_path / "upload.pdf"
    src.write_text(upload)
    si.FILED.write_text(json.dumps({"old_name": "Statement.pdf", "drive_id": "D1",
                                    "proposed": f"{card} statement"}) + "\n")
    fetched, errs = [], []
    si.fetch = lambda fid, into: (fetched.append(fid),
                                  shutil.copyfile(src, Path(into) / "x.pdf"))[1]
    si.errlog.err = lambda *a, **k: errs.append(str(a[0]))
    return fetched, errs, (lambda: json.loads(si.STATE.read_text()))


def test_overlap_is_retried_conflict_is_not(tmp_path):
    """`overlap` is left undone so fixing the folder imports the upload; `conflict` is said once.

    Both are errs every time they are reached. The difference is whether the next run reaches them
    again: an overlap the operator can clear from the folder must be picked up when he does, and a
    re-upload of a period already filed under its own name must not re-download hourly for ever.
    """
    real_err = si.errlog.err
    try:
        # (a) overlap: amex upload 2026-05-11_2026-06-10 against an archived 2026-05-01_2026-06-10
        fetched, errs, state = _run(tmp_path / "a", "amex",
                                    {"2026-05-01_2026-06-10.pdf": "the superseded file"}, AMEX)
        for _ in (1, 2):
            si.main([])
        assert fetched == ["D1", "D1"], fetched              # retried, not marked done
        assert len(errs) == 2 and all("overlaps" in e for e in errs), errs
        assert "D1" not in state() and si.gaps() == []       # gaps() cannot see it
        (si.STMT / "amex/2026-05-01_2026-06-10.pdf").unlink()          # the operator resolves it
        si.main([])
        assert (si.STMT / "amex/2026-05-11_2026-06-10.pdf").read_text() == AMEX
        assert len(errs) == 2, errs                                    # quiet once it is in
        si.main([])
        assert fetched == ["D1"] * 3, fetched                          # imported IS done

        # (b) conflict: the same halifax date already filed, with other bytes
        fetched, errs, state = _run(tmp_path / "b", "halifax",
                                    {"2026-10-04.pdf": "the filed statement"}, HAL.format(d=4))
        for _ in (1, 2):
            si.main([])
        assert fetched == ["D1"], fetched                              # said once, never refetched
        assert len(errs) == 1 and "already exists" in errs[0], errs
        assert state()["D1"]["status"] == "conflict"
        assert (si.STMT / "halifax/2026-10-04.pdf").read_text() == "the filed statement"
    finally:
        si.errlog.err = real_err


if __name__ == "__main__":            # no pytest on the estate: python3 test_statements_import.py
    test_classify()
    for t in (test_csv_export, test_same_name_different_statements, test_amex_overlap_and_gaps,
              test_overlap_is_retried_conflict_is_not):
        with tempfile.TemporaryDirectory() as d:
            t(Path(d))
    print("statements_import: ok")
