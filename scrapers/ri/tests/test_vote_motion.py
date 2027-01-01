from pathlib import Path
from types import SimpleNamespace

import pytest

from ..bills import RIBillScraper, vote_motion

FIXTURES = Path(__file__).parent / "fixtures"

# Vote pages saved from webserver.rilegislature.gov (2027-01-01), one per roll call; the motion is
# the question the page asks. Pairs of consecutive Senate roll calls on one bill: the amendment,
# then passage as amended (both used to come through as "Passage").
PAIRS = {
    ("17556", "17557"),
    ("17565", "17566"),
    ("17786", "17787"),
    ("17789", "17790"),
    ("17795", "17796"),
    ("17811", "17812"),
    ("17813", "17814"),
    ("17857", "17858"),
    ("17859", "17860"),
    ("17861", "17862"),
    ("17888", "17889"),
    ("17922", "17923"),
    ("17930", "17931"),
    ("17941", "17942"),
}
EXPECTED = {f"svote-{a}.html": "Approval of Amendment" for a, _ in PAIRS}
EXPECTED.update({f"svote-{b}.html": "Passage as Amended" for _, b in PAIRS})
EXPECTED.update(
    {
        # 2026-H 7127, the budget: the article was lost ("AS AMENDED")
        "hvote-22710.html": "ARTICLE 10 PASSAGE AS AMENDED",
        "hvote-22716.html": "ARTICLE 12 PASSAGE AS AMENDED",
        # veto overrides: only "of the Governor." came through
        "hvote-23092.html": "PASSAGE Notwithstanding the veto of the Governor.",
        "hvote-23094.html": "PASSAGE Notwithstanding the veto 0f the Governor.",
        # unchanged
        "hvote-22397.html": "PASSAGE OF AMENDMENT",
        "hvote-22422.html": "PASSAGE",
        "svote-18002.html": "In Concurrence",
        # "In Concurrence" / "Passage": the question, not the generic line
        "svote-17386.html": "In Concurrence",
    }
)
# No question line on the page (the title or the item is the last line): as before, the last line.
NO_QUESTION = {
    "hvote-22382.html": "ITEM 1                26-H 7165",
    "hvote-22944.html": "ITEM 1                26-H 8627",
    "svote-17344.html": "CENTER/LADY OF FATIMA HOSPITAL",
    "svote-17345.html": "CENTER/LADY OF FATIMA HOSPITAL",
    "svote-17356.html": "EDUCATION",
    "svote-17747.html": "ASSESSMENT OF LOCAL TAXES",
}


def get_votes(name):
    scraper = RIBillScraper.__new__(RIBillScraper)
    page = (FIXTURES / name).read_bytes().decode("latin-1")
    scraper.get = lambda url: SimpleNamespace(text=page)
    scraper.warning = lambda *a, **k: None
    (vote,) = scraper.get_votes(
        f"https://webserver.rilegislature.gov/x/{name}", "2026"
    ).values()
    return vote


@pytest.mark.parametrize("name", sorted({**EXPECTED, **NO_QUESTION}))
def test_motion_is_the_pages_question(name):
    want = {**EXPECTED, **NO_QUESTION}[name]
    assert get_votes(name)["meta"]["extra"]["motion"] == want


def test_every_fixture_is_covered():
    assert sorted(p.name for p in FIXTURES.glob("*.html")) == sorted(
        {**EXPECTED, **NO_QUESTION}
    )


def test_pairs_now_differ():
    for a, b in PAIRS:
        ma = get_votes(f"svote-{a}.html")["meta"]["extra"]["motion"]
        mb = get_votes(f"svote-{b}.html")["meta"]["extra"]["motion"]
        assert ma != mb, (a, b)


def test_vote_motion_lines():
    assert vote_motion(
        ["CALENDAR", "ITEM 1 2026-S 1", "A TITLE", "Approval of Amendment", "Passage"]
    ) == ("Approval of Amendment")
    assert (
        vote_motion(["CALENDAR", "ITEM 1 2026-S 1", "A TITLE", "Passage"]) == "Passage"
    )
    assert vote_motion(
        [
            "CALENDAR",
            "ITEM 1 2026-H 1",
            "Sponsor  Cmte",
            "ARTICLE 3",
            "PASSAGE",
            "AS AMENDED",
        ]
    ) == ("ARTICLE 3 PASSAGE AS AMENDED")
    assert vote_motion(
        ["CALENDAR", "ITEM 1 2026-S 1", "A TITLE ENDING IN EDUCATION"]
    ) == ("A TITLE ENDING IN EDUCATION")
