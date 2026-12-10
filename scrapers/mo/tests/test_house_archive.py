"""The House's past sessions, read from archive.house.mo.gov when the XML feed has no
bill list for them. The fixtures are pages saved from the live sites on 2026-12-10."""

import os
import unittest
from collections import Counter
from unittest import mock

from openstates.scrape import Bill, VoteEvent
from scrapelib import HTTPError

from mo.bills import MOBillScraper

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
ARCHIVE = "https://archive.house.mo.gov"

PAGES = {
    "https://documents.house.mo.gov/xml/253-BillList.xml": "xml-error-page.html",
    f"{ARCHIVE}/BillList.aspx?year=2025&code=S1": "archive-billlist-2025S1.html",
}
for code in ("R", "S1"):
    query = f"bill=HB2&year=2025&code={code}"
    PAGES[f"{ARCHIVE}/BillContent.aspx?{query}&style=new"] = (
        f"archive-billcontent-HB2-2025{code}.html"
    )
    PAGES[f"{ARCHIVE}/BillActions.aspx?{query}"] = (
        f"archive-billactions-HB2-2025{code}.html"
    )
    PAGES[f"{ARCHIVE}/CoSponsors.aspx?{query}"] = (
        f"archive-cosponsors-HB2-2025{code}.html"
    )


def fake_get(url, **kwargs):
    if url not in PAGES:
        response = mock.Mock(status_code=404, url=url)
        raise HTTPError(response)
    with open(os.path.join(FIXTURES, PAGES[url]), "rb") as f:
        content = f.read()
    return mock.Mock(
        status_code=200,
        headers={"content-type": "text/html"},
        content=content,
        text=content.decode("utf-8", "replace"),
    )


def make_scraper():
    scraper = MOBillScraper.__new__(MOBillScraper)
    scraper._bad_urls = []
    scraper._roll_stats = Counter()
    scraper._session_id = "2025"
    scraper.get = mock.Mock(side_effect=fake_get)
    scraper.info = mock.Mock()
    scraper.warning = mock.Mock()
    scraper.logger = mock.Mock()
    # journal PDFs aren't part of these fixtures
    scraper._journal_rolls = mock.Mock(return_value=([], None))
    scraper._senate_journal_url = mock.Mock(return_value=None)
    return scraper


class TestHouseArchive(unittest.TestCase):
    def test_falls_back_to_the_archive_when_the_xml_list_is_an_error_page(self):
        scraper = make_scraper()
        listed = []
        scraper._scrape_archive_bill = mock.Mock(
            side_effect=lambda bill_id, *args: listed.append(bill_id) or []
        )

        list(scraper._scrape_lower_chamber("2025S1"))

        self.assertEqual(len(listed), 11)
        self.assertEqual(listed[:3], ["HB1", "HB2", "HB3"])
        warning = scraper.warning.call_args_list[0].args[0]
        self.assertIn("253-BillList.xml isn't an XML bill list", warning)
        # no budget-bill probe outside regular sessions
        self.assertFalse(
            any("BillContent" in c.args[0] for c in scraper.get.call_args_list)
        )

    def xml_list_answers(self, status):
        scraper = make_scraper()

        def get(url, **kwargs):
            if url.endswith("-BillList.xml"):
                raise HTTPError(mock.Mock(status_code=status, url=url, text=""))
            return fake_get(url, **kwargs)

        scraper.get = mock.Mock(side_effect=get)
        listed = []
        scraper._scrape_archive_bill = mock.Mock(
            side_effect=lambda bill_id, *args: listed.append(bill_id) or []
        )
        return scraper, listed

    def test_falls_back_to_the_archive_when_the_xml_list_is_gone(self):
        for status in (404, 410):
            with self.subTest(status=status):
                scraper, listed = self.xml_list_answers(status)

                list(scraper._scrape_lower_chamber("2025S1"))

                self.assertEqual(len(listed), 11)
                warning = scraper.warning.call_args_list[0].args[0]
                self.assertIn(f"253-BillList.xml is gone ({status}", warning)
                self.assertIn("instead", warning)

    def test_a_server_error_on_the_xml_list_stops_the_run(self):
        scraper, listed = self.xml_list_answers(500)

        with self.assertRaises(HTTPError):
            list(scraper._scrape_lower_chamber("2025S1"))

        self.assertEqual(listed, [])
        scraper.warning.assert_not_called()

    def test_a_bill_page_without_a_bill_string_is_skipped_and_named(self):
        scraper = make_scraper()
        content_url = f"{ARCHIVE}/BillContent.aspx?bill=HB2&year=2025&code=S1&style=new"

        def get(url, **kwargs):
            response = fake_get(url, **kwargs)
            if url == content_url:
                response.content = response.content.replace(
                    b"Bill String:", b"Something else:"
                )
            return response

        scraper.get = mock.Mock(side_effect=get)

        objects = list(scraper._scrape_archive_bill("HB2", "2025", "S1", "2025S1"))

        self.assertEqual(objects, [])
        warning = scraper.warning.call_args_list[0].args[0]
        self.assertIn("HB2", warning)
        self.assertIn("Bill String:", warning)
        self.assertIn("skipped", warning)

    def test_a_clear_error_when_the_archive_list_fails_too(self):
        scraper = make_scraper()
        with self.assertRaises(RuntimeError) as raised:
            list(scraper._scrape_lower_chamber_archive("2025S2", "xml-url"))
        self.assertIn("xml-url", str(raised.exception))
        self.assertIn("BillList.aspx?year=2025&code=S2", str(raised.exception))

    def test_a_regular_session_bill_with_roll_calls_and_amendments(self):
        scraper = make_scraper()
        objects = list(scraper._scrape_archive_bill("HB2", "2025", "R", "2025"))
        (bill,) = [o for o in objects if isinstance(o, Bill)]
        votes = [o for o in objects if isinstance(o, VoteEvent)]

        self.assertEqual(bill.identifier, "HB 2")
        self.assertTrue(bill.title.startswith("Appropriates money for the expenses"))
        self.assertEqual(
            [(s["name"], s["primary"]) for s in bill.sponsorships],
            [("Dirk Deaton", True)],
        )
        descriptions = [a["description"] for a in bill.actions]
        self.assertEqual(descriptions[0], "Introduced and Read First Time (H)")
        self.assertIn(
            "Third Read and Passed (H) - AYES: 95 NOES: 34 PRESENT: 25", descriptions
        )
        self.assertEqual(str(bill.actions[0]["date"])[:10], "2025-02-19")

        counts = {
            (v.motion_text, "lower" if "lower" in v.organization else "upper"): {
                c["option"]: c["value"] for c in v.counts
            }
            for v in votes
        }
        self.assertEqual(
            counts[
                ("Third Read and Passed (H) - AYES: 95 NOES: 34 PRESENT: 25", "lower")
            ],
            {"yes": 95, "no": 34, "other": 25},
        )
        self.assertEqual(
            counts[
                ("Third Read and Passed (S) - AYES: 26 NOES: 8 PRESENT: 0", "upper")
            ],
            {"yes": 26, "no": 8, "other": 0},
        )

        urls = [link["url"] for version in bill.versions for link in version["links"]]
        links = {
            link["url"].rsplit("/", 1)[-1]: version["note"]
            for version in bill.versions
            for link in version["links"]
        }
        self.assertEqual(links["0002H.06T.pdf"], "Truly Agreed")
        self.assertEqual(links["0002H.01I.pdf"], "Introduced")
        self.assertIn("(Defeated)", links["0002H03.01H.pdf"])
        self.assertIn("(Adopted)", links["0002H03.03H.pdf"])
        # roll-call PDFs are not versions
        self.assertFalse([url for url in urls if "/rollcalls/" in url])

        sources = [s["url"] for s in bill.sources]
        self.assertIn(
            f"{ARCHIVE}/BillContent.aspx?bill=HB2&year=2025&code=R&style=new", sources
        )

    def test_a_special_session_bill_with_a_summary(self):
        scraper = make_scraper()
        scraper._session_id = "2025S1"
        objects = list(scraper._scrape_archive_bill("HB2", "2025", "S1", "2025S1"))
        (bill,) = [o for o in objects if isinstance(o, Bill)]

        self.assertEqual(bill.identifier, "HB 2")
        self.assertEqual(bill.legislative_session, "2025S1")
        self.assertEqual(bill.sponsorships[0]["name"], "Ray Reed")
        self.assertEqual(
            [a["description"] for a in bill.actions],
            [
                "Introduced and Read First Time (H)",
                "Read Second Time (H)",
                "Referred: Emerging Issues(H)",
            ],
        )
        self.assertIn("Bill Summary (Introduced)", [d["note"] for d in bill.documents])


if __name__ == "__main__":
    unittest.main()
