"""Roll calls on a bill's amendments, from BILLSTATUS 3.0.0.

Fixtures: GovInfo's BILLSTATUS files and senate.gov's roll-call XML for the 119th
Congress, trimmed to the elements these tests read. Run from scrapers/:

    python -m unittest usa.tests.test_billstatus_votes
"""

import json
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


def requested_roll_calls(requests_get):
    return sorted(
        call.args[0].rsplit("/", 1)[-1]
        for call in requests_get.call_args_list
        if "roll" in call.args[0] or "vote_" in call.args[0]
    )


@mock.patch("requests.get", side_effect=fake_get)
class TestAmendmentRollCalls(unittest.TestCase):
    def test_amendment_roll_calls_are_scraped(self, requests_get):
        _, votes = parse("BILLSTATUS-119s5.xml")
        names = requested_roll_calls(requests_get)
        self.assertEqual(
            names,
            [
                "roll023.xml",
                "vote_119_1_00001.xml",
                "vote_119_1_00002.xml",
                # on S.Amdt. 14 (to S.Amdt. 8), S.Amdt. 23 and S.Amdt. 8
                "vote_119_1_00003.xml",
                "vote_119_1_00004.xml",
                "vote_119_1_00005.xml",
                "vote_119_1_00006.xml",
                "vote_119_1_00007.xml",
            ],
        )
        # BILLSTATUS lists each amendment roll call 3 times; each is fetched once
        self.assertEqual(len(names), len(set(names)))
        # passage of S. 5, an amendment and a second-degree amendment: each
        # names S. 5 as its bill
        self.assertEqual(
            sorted(v.extras["senate-rollcall-num"] for v in votes), ["3", "4", "7"]
        )
        self.assertEqual({v.bill_identifier for v in votes}, {"S 5"})

    def test_bill_and_amendment_roll_calls_on_hr1(self, requests_get):
        parse("BILLSTATUS-119hr1.xml")
        # 23 on the bill, 24 on its amendments
        self.assertEqual(len(requested_roll_calls(requests_get)), 47)


class TestSenateVoteBillChamber(unittest.TestCase):
    def bill(self, name):
        page = lxml.html.fromstring(fixture(name))
        [vote] = list(make_scraper().scrape_senate_votes(page, name))
        return json.loads(vote.bill.lstrip("~"))

    def test_senate_amendment_to_a_house_bill_points_at_the_house_bill(self):
        # roll call 330: S.Amdt. 2360 to H.R. 1, document type "S.Amdt."
        bill = self.bill("vote_119_1_00330.xml")
        self.assertEqual(bill["identifier"], "HR 1")
        self.assertEqual(bill["from_organization__classification"], "lower")

    def test_senate_bill_stays_a_senate_bill(self):
        bill = self.bill("vote_119_1_00007.xml")
        self.assertEqual(bill["identifier"], "S 5")
        self.assertEqual(bill["from_organization__classification"], "upper")


if __name__ == "__main__":
    unittest.main()
