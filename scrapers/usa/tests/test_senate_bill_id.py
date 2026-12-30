"""Senate votes name their bill the way the bill scraper does.

Fixtures: GovInfo's BILLSTATUS files and senate.gov's roll-call XML for the 119th
Congress, trimmed to the elements these tests read. Run from scrapers/:

    python -m unittest usa.tests.test_senate_bill_id
"""

import os
import unittest
from unittest import mock

import lxml.html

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


class TestSenateBillIdentifier(unittest.TestCase):
    def bill_id(self, name):
        page = lxml.html.fromstring(fixture(name))
        [vote] = list(make_scraper().scrape_senate_votes(page, name))
        return vote.bill_identifier

    def test_resolution_is_upper_case_like_the_bill(self):
        self.assertEqual(self.bill_id("vote_119_1_00191.xml"), "HCONRES 14")

    def test_bill_unchanged(self):
        self.assertEqual(self.bill_id("vote_119_1_00007.xml"), "S 5")

    def test_second_degree_amendment_names_the_bill(self):
        self.assertEqual(self.bill_id("vote_119_1_00003.xml"), "S 5")


if __name__ == "__main__":
    unittest.main()
