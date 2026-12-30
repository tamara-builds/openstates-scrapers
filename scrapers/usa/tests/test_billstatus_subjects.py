"""Subjects, policy area and summaries from BILLSTATUS 3.0.0.

Fixtures: GovInfo's BILLSTATUS files and senate.gov's roll-call XML for the 119th
Congress, trimmed to the elements these tests read. Run from scrapers/:

    python -m unittest usa.tests.test_billstatus_subjects
"""

import os
import unittest
from unittest import mock

from ..bills import USBillScraper

here = os.path.dirname(__file__)


def fixture(name):
    with open(os.path.join(here, "fixtures", name), "rb") as f:
        return f.read()


def fake_get(url, *args, **kwargs):
    name = url.rsplit("/", 1)[-1]
    if os.path.exists(os.path.join(here, "fixtures", name)):
        return mock.Mock(content=fixture(name))
    # a roll call with no fixture: the access-denied page, which the scraper skips
    return mock.Mock(content=b"You don't have permission to access this page")


def make_scraper():
    scraper = USBillScraper.__new__(USBillScraper)
    scraper.timeout = 1
    scraper.get = fake_get
    for level in ("info", "warning", "error"):
        setattr(scraper, level, mock.Mock())
    return scraper


def flatten(items):
    for item in items:
        if item is None:
            continue
        if hasattr(item, "_type"):
            yield item
        else:
            yield from flatten(item)


def parse(name):
    url = f"https://www.govinfo.gov/bulkdata/BILLSTATUS/119/s/{name}"
    out = list(flatten(make_scraper().parse_bill(url, scrape_hearings=False)))
    [bill] = [o for o in out if o._type == "bill"]
    votes = [o for o in out if o._type == "vote_event"]
    return bill, votes


@mock.patch("requests.get", side_effect=fake_get)
class TestSubjectsAndSummaries(unittest.TestCase):
    def test_subjects_policy_area_and_summaries(self, requests_get):
        bill, _ = parse("BILLSTATUS-119s5.xml")
        self.assertEqual(len(bill.subject), 11)
        self.assertEqual(bill.extras["policy_area"], "Immigration")
        self.assertNotIn("Immigration", bill.subject)
        self.assertEqual(
            [a["note"] for a in bill.abstracts], ["Introduced in Senate", "Public Law"]
        )

    def test_one_subject_one_summary(self, requests_get):
        bill, _ = parse("BILLSTATUS-119hr4584.xml")
        self.assertEqual(bill.subject, ["Indian social and development programs"])
        self.assertEqual(bill.extras["policy_area"], "Native Americans")
        self.assertEqual([a["note"] for a in bill.abstracts], ["Introduced in House"])


if __name__ == "__main__":
    unittest.main()
