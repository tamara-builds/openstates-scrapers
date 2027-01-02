from pathlib import Path
from types import SimpleNamespace

from openstates.scrape import Bill

from .. import bills
from ..bills import (
    RIBillScraper,
    parse_section_rows,
    translate_bill_id,
    version_html_url,
)

# Pages saved from status.rilegislature.gov (2027-01-02), ASP.NET state trimmed.
FIXTURES = Path(__file__).parent / "fixtures" / "substance"


def page(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def scraper():
    s = RIBillScraper.__new__(RIBillScraper)
    s.warning = s.info = lambda *a, **k: None
    return s


def test_translate_bill_id():
    assert translate_bill_id("House Bill No. 7122\xa0 SUB A") == "HB7122"
    assert translate_bill_id("Senate Bill No. 2033 SUB A") == "SB2033"
    assert translate_bill_id("Senate Concurrent Resolution No. 2901") == "SCR2901"


def test_version_html_url_sits_beside_the_pdf():
    base = "http://webserver.rilegislature.gov/BillText/BillText26/HouseText26/"
    assert version_html_url(base + "H7127Aaa.pdf") == base + "H7127Aaa.htm"
    assert version_html_url(base + "H7120.PDF") == base + "H7120.htm"
    assert version_html_url("http://status.rilegislature.gov/documents/x.doc") is None


def test_subjects_choose_the_year_first(monkeypatch):
    posts = []
    monkeypatch.setattr(bills, "bill_subjects", None)
    monkeypatch.setattr(bills, "get_postable_subjects", lambda: {"Abortion": "131"})
    monkeypatch.setattr(bills, "get_default_headers", lambda url: {"__EVENTTARGET": ""})
    s = scraper()

    def post(url, data):
        posts.append(dict(data))
        if data.get("__EVENTTARGET") == "ctl00$rilinContent$cbYear":
            return SimpleNamespace(text=page("status-year-2026.html"))
        return SimpleNamespace(text=page("status-subject-abortion-2026.html"))

    s.post = post
    got = s.get_subject_bill_dict("2026")
    # the year post-back first, then the category from that page's state
    assert posts[0]["ctl00$rilinContent$cbYear"] == "2026"
    assert posts[1]["ctl00$rilinContent$cbCategory"] == "131"
    assert posts[1]["__EVENTTARGET"] == ""
    assert posts[1]["__VIEWSTATE"] == "trimmed"
    assert got == {
        "SB2033": ["Abortion"],
        "SB2284": ["Abortion"],
        "SB2477": ["Abortion"],
        "HB7185": ["Abortion"],
        "HB7435": ["Abortion"],
    }


def test_parse_section_rows():
    rows, pages = parse_section_rows(page("sections-2026-7122.html"))
    assert rows == [
        (
            "44",
            "44-3-3",
            "Amend",
            "H7122A",
            "law26310",
            "",
            "http://webserver.rilegislature.gov/PublicLaws/Law26/law26310.htm",
            None,
        )
    ]
    assert pages == set()
    rows, pages = parse_section_rows(page("sections-2026-7127-page1.html"))
    assert len(rows) == 50 and pages == {2, 3, 4}
    assert rows[0][:6] == ("5", "5-19.1-2", "Amend", "H7127Aaa", "law26084", "12")


def law_bill(identifier):
    return Bill(identifier, "2026", "x", chamber="lower", classification="bill")


def test_law_citations_one_page():
    s = scraper()
    s.get = lambda url: SimpleNamespace(text=page("sections-2026-7122.html"))
    searched = []

    def post(url, data):
        searched.append(data["txtBill"])
        return SimpleNamespace(text=page("sections-2026-7122.html"))

    s.post = post
    b = law_bill("HB7122")
    s.add_law_citations(b, "2026", "Chapter 310")
    assert searched == ["7122"]
    assert b.citations == [
        {
            "publication": "Rhode Island Public Laws 2026",
            "citation": "Chapter 310",
            "citation_type": "chapter",
            "effective": None,
            "expires": None,
            "url": None,
        },
        {
            "publication": "Rhode Island General Laws",
            "citation": "44-3-3",
            "citation_type": "final",
            "effective": None,
            "expires": None,
            "url": "http://webserver.rilegislature.gov/PublicLaws/Law26/law26310.htm",
        },
    ]
    assert b.extras["general_laws_sections"] == [
        {
            "section": "44-3-3",
            "action": "Amend",
            "public_law": "law26310",
            "article": "",
        }
    ]


def test_law_citations_follow_the_pager_and_skip_other_bills():
    s = scraper()
    s.get = lambda url: SimpleNamespace(text=page("sections-2026-7122.html"))
    turns = []

    def post(url, data):
        turns.append(data.get("__EVENTARGUMENT") or "search")
        # a page turn posts back the page's own state, the bill number included
        name = "page2" if data.get("__EVENTARGUMENT") else "page1"
        return SimpleNamespace(text=page(f"sections-2026-7127-{name}.html"))

    s.post = post
    b = law_bill("HB7127")
    s.add_law_citations(b, "2026", "Chapter 084")
    # page 1, then every page the pagers name, once each
    assert turns == ["search", "Page$2", "Page$3", "Page$4"]
    sections = b.extras["general_laws_sections"]
    assert len(sections) == 100
    assert sections[0]["article"] == "12"
    assert b.citations[1]["url"].endswith("/law26084-12.htm")
    # H712 is another bill: none of H7127's rows belong to it
    other = law_bill("HB712")
    s.add_law_citations(other, "2026", "Chapter 001")
    assert "general_laws_sections" not in other.extras
    assert [c["citation"] for c in other.citations] == ["Chapter 001"]


def test_subjects_not_honoured_skips_all_subjects_and_goes_on(monkeypatch):
    monkeypatch.setattr(bills, "bill_subjects", None)
    # the first category runs, the second comes back unrun: no bill keeps any subject
    monkeypatch.setattr(
        bills, "get_postable_subjects", lambda: {"Abortion": "131", "Taxation": "115"}
    )
    monkeypatch.setattr(bills, "get_default_headers", lambda url: {"__EVENTTARGET": ""})
    s = scraper()
    warnings = []
    s.warning = lambda msg, *a, **k: warnings.append(msg)
    s.jurisdiction = SimpleNamespace(
        legislative_sessions=[{"identifier": "2026", "extras": {}}]
    )

    def post(url, data):
        if data.get("__EVENTTARGET") == "ctl00$rilinContent$cbYear":
            return SimpleNamespace(text=page("status-year-2026.html"))
        if data["ctl00$rilinContent$cbCategory"] == "131":
            return SimpleNamespace(text=page("status-subject-abortion-2026.html"))
        return SimpleNamespace(text=page("status-subject-not-run.html"))

    s.post = post
    got = {}

    def scrape_bills(chamber, session, subjects):
        got[chamber] = subjects
        return iter(())

    s.scrape_bills = scrape_bills
    s.scrape_chamber_votes = lambda chamber, session: iter(())
    assert list(s.scrape(session="2026")) == []
    assert got == {"upper": {}, "lower": {}}
    assert "RI subjects skipped: subject search not honoured (Taxation)" in warnings


def test_subjects_http_error_still_stops(monkeypatch):
    import pytest
    import requests

    monkeypatch.setattr(bills, "bill_subjects", None)
    monkeypatch.setattr(bills, "get_postable_subjects", lambda: {"Abortion": "131"})
    monkeypatch.setattr(bills, "get_default_headers", lambda url: {"__EVENTTARGET": ""})
    s = scraper()

    def post(url, data):
        raise requests.HTTPError("403 Client Error: Forbidden")

    s.post = post
    with pytest.raises(requests.HTTPError):
        s.get_subject_bill_dict("2026")
