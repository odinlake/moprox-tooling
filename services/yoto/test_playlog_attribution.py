import sqlite3, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import playlog


def conn():
    c = sqlite3.connect(":memory:")
    c.execute("create table rows (ts real primary key, state text, title text, album text, artist text,"
              " volume integer, player text)")
    c.execute("create table card_chapters (title text, album text, ts real, primary key (title, album))")
    return c


def test_library_names_the_card_when_no_row_ever_did():
    c = conn()
    c.execute("insert into rows values (1,'playing','Alfons och Milla',NULL,NULL,5,NULL)")
    c.execute("insert into card_chapters values ('Alfons och Milla','Alfons Åberg',10)")
    album_of = playlog._attribution(c)
    assert album_of("Alfons och Milla", None) == "Alfons Åberg"
    assert album_of("Wake with Jake", None) == "Wake with Jake"       # nothing to go on: the title


def test_a_played_album_beats_the_library_and_shuffle_twins_are_ignored():
    c = conn()
    c.execute("insert into rows values (1,'playing','Här kommer tåget','Halvan: Här kommer…',NULL,5,NULL)")
    c.execute("insert into card_chapters values ('Här kommer tåget','Some other card',10)")
    c.execute("insert into card_chapters values ('Solo','Card (shuffle)',10)")
    album_of = playlog._attribution(c)
    assert album_of("Här kommer tåget", None) == "Halvan: Här kommer…"
    assert album_of("Solo", None) == "Solo"


def test_the_newest_library_sighting_wins():
    c = conn()
    c.execute("insert into card_chapters values ('T','Old name',10)")
    c.execute("insert into card_chapters values ('T','New name',20)")
    assert playlog._attribution(c)("T", None) == "New name"


def test_a_shuffle_twins_own_name_beats_the_library():
    c = conn()
    c.execute("insert into rows values (1,'playing','Kapitel 1','Halvan (shuffle)',NULL,5,NULL)")
    c.execute("insert into card_chapters values ('Kapitel 1','Alfons Åberg',10)")
    album_of = playlog._attribution(c)
    assert album_of("Kapitel 1", "Halvan (shuffle)") == "Halvan"      # the row's evidence comes first
    assert album_of("Kapitel 1", "Halvan") == "Halvan"
    assert album_of("Kapitel 1", None) == "Alfons Åberg"              # album-less: the library still answers
    c.execute("insert into rows values (2,'playing','Kapitel 1','Halvan: Här kommer…',NULL,5,NULL)")
    album_of = playlog._attribution(c)                                # a real played album beats both
    assert album_of("Kapitel 1", "Halvan (shuffle)") == "Halvan: Här kommer…"


def test_a_shuffle_twins_own_name_beats_another_cards_rows():
    c = conn()
    for ts in (1, 2, 3):                                              # the majority card for the title
        c.execute("insert into rows values (?,'playing','Kapitel 1','Alfons Åberg',NULL,5,NULL)", (ts,))
    c.execute("insert into rows values (4,'playing','Kapitel 1','Halvan (shuffle)',NULL,5,NULL)")
    album_of = playlog._attribution(c)
    assert album_of("Kapitel 1", "Halvan (shuffle)") == "Halvan"      # a DIFFERENT card: the row wins
    assert album_of("Kapitel 1", None) == "Alfons Åberg"              # no own name: the rows answer


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v(); print("PASS", k)
