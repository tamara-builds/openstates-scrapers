import os
import re
import pytz
import datetime as dt
from collections import Counter, defaultdict
from scrapelib import HTTPError
import lxml.html
import lxml.etree
from openstates.scrape import Scraper, Bill, VoteEvent
from openstates.utils import convert_pdf

from utils import LXMLMixin

from .utils import (
    ROLL_OPTIONS,
    house_get_actor_from_action,
    parse_journal_rolls,
    senate_get_actor_from_action,
    split_journal_pages,
)
from functools import lru_cache

bill_types = {
    "HB ": "bill",
    "HR ": "resolution",
    "HJR": "joint resolution",
    "HCR": "concurrent resolution",
    "SB ": "bill",
    "SR ": "resolution",
    "SJR": "joint resolution",
    "SCR": "concurrent resolution",
    "SRM": "resolution",
}

TIMEZONE = pytz.timezone("America/Chicago")


class UnrecognizedSessionType(BaseException):
    def __init__(self, session):
        super().__init__(f"Session {session} has the unrecognized session types.")


class MOBillScraper(Scraper, LXMLMixin):
    _house_base_url = "https://www.house.mo.gov"
    _house_archive_url = "https://archive.house.mo.gov"
    # List of URLS that aren't working when we try to visit them (but
    # probably should work):
    _bad_urls = []
    _subjects = defaultdict(list)
    _session_id = ""

    @lru_cache(maxsize=512)
    def normalize_sponsor_name(self, name: str) -> str:
        # Strip whitespace and newlines
        name = name.strip()
        # Strip district number e.g. '(16)'
        name = re.sub(r"\s*\(\d+\)", "", name)
        # Convert 'Last, First' -> 'First Last'
        if "," in name:
            parts = name.split(",", 1)
            name = f"{parts[1].strip()} {parts[0].strip()}"
        return name.strip()

    def custom_header_func(self, url):
        return {"user-agent": "openstates.org"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._header_func = self.custom_header_func

    def _get_action(self, actor, action):
        # Alright. This covers both chambers and everything else.
        flags = [
            ("Introduced", "introduction"),
            ("Offered", "introduction"),
            ("First Read", "reading-1"),
            ("Read Second Time", "reading-2"),
            ("Second Read", "reading-2"),
            # make sure passage is checked before reading-3
            ("Third Read and Passed", "passage"),
            ("Reported Do Pass", "committee-passage"),
            ("Voted Do Pass", "committee-passage"),
            ("Third Read", "reading-3"),
            ("Referred", "referral-committee"),
            ("Withdrawn", "withdrawal"),
            ("S adopted", "passage"),
            ("Truly Agreed To and Finally Passed", "passage"),
            ("Signed by Governor", "executive-signature"),
            ("Approved by Governor", "executive-signature"),
            ("Vetoed by Governor", "executive-veto"),
            ("Vetoed in Part by Governor", "executive-veto-line-item"),
            ("Legislature voted to override Governor's veto", "veto-override-passage"),
        ]
        categories = []
        for flag, acat in flags:
            if flag in action:
                categories.append(acat)

        return categories or None

    def _get_session_code(self, session):
        if len(session) == 4:
            return f"{session[2:4]}1"
        elif "S1" in session:
            return f"{session[2:4]}3"
        elif "S2" in session:
            return f"{session[2:4]}4"
        else:
            raise UnrecognizedSessionType(session)

    def _get_votes(self, date, actor, action, bill, url):
        vre = r"(?P<leader>.*)(AYES|YEAS):\s+(?P<yeas>\d+)\s+(NOES|NAYS):\s+(?P<nays>\d+).*"
        if "YEAS" in action.upper() or "AYES" in action.upper():
            match = re.match(vre, action)
            if match:
                v = match.groupdict()
                yes, no = int(v["yeas"]), int(v["nays"])
                vote = VoteEvent(
                    chamber=actor,
                    motion_text=v["leader"],
                    result="pass" if yes > no else "fail",
                    classification="passage",
                    start_date=TIMEZONE.localize(date),
                    bill=bill,
                )
                vote.add_source(url)
                yield vote

    def _parse_cosponsors_from_bill(self, bill, url):
        bill_page = self.get(url).text
        bill_page = lxml.html.fromstring(bill_page)
        table = bill_page.xpath('//table[@id="CoSponsorTable"]')
        assert len(table) == 1
        for row in table[0].xpath("./tr"):
            name = row[0].text_content()
            if re.search(r"no co-sponsors", name, re.IGNORECASE):
                continue
            bill.add_sponsorship(
                row[0].text_content(),
                entity_type="person",
                classification="cosponsor",
                primary=False,
            )

    def session_type(self, session):
        # R or S1
        if len(session) == 4:
            return "R"
        elif "S1" in session:
            return "E1"
        elif "S2" in session:
            return "E2"
        else:
            self.error("Unrecognized Session Type")

    def _scrape_senate_subjects(self, session: str):
        self.info("Collecting subject tags from upper chamber")

        subject_list_url = f"https://www.senate.mo.gov/BillTracking/bills/keywords?year={session[:4]}&session={self.session_type(session)}"
        page = self.lxmlize(subject_list_url)

        for row in page.xpath(
            "//div[contains(@class,'card') and contains(@class,'collapsed')]"
        ):
            subject = (
                row.cssselect("div.card__header span.heading--label")[0]
                .text_content()
                .strip()
            )

            for bill_id in row.xpath(".//a[contains(@href, 'BillInformation')]"):
                bill_id = bill_id.text_content().strip()
                self._subjects[bill_id].append(subject)

    def _parse_senate_billpage(
        self, bill_url, bill_identifier, bill_sponsor_link, year
    ):
        try:
            bill_page = self.get(bill_url).content
        except HTTPError:
            self.error(f"500 Error, unable to fetch {bill_url}")
            return

        bill_page = lxml.html.fromstring(bill_page)

        bill_id_and_meta_string = bill_page.xpath(
            '//div[contains(@class, "detail-grid__item") and contains(string(.), "Title")]/div[1]'
        )[0].text_content()
        bill_title = bill_page.xpath(
            '//div[contains(@class,"main-header-description")]'
        )[0].text_content()

        bill_desc = ""
        summary_nodes = bill_page.xpath(
            '//div[contains(@class,"card")][.//div[@aria-controls="billSummaryBody"]]//div[contains(@class,"text-content--preformatted")]'
        )

        if summary_nodes:
            bill_desc = summary_nodes[0].text_content().strip()
        else:
            # fallback: "No summary available" case
            # example: SR 979 https://www.senate.mo.gov/BillTracking/Bills/BillInformation?year=2026&billid=15371923&handler=Amendments%27
            fallback = bill_page.xpath(
                '//div[contains(@class,"card")][.//div[@aria-controls="billSummaryBody"]]//div[contains(@class,"card__body")]//p/text()'
            )
            bill_desc = fallback[0].strip() if fallback else None

        bill_lr = bill_page.xpath(
            '//div[contains(@class, "detail-grid__item") and contains(string(.), "LR Number")]/div[1]'
        )[0].text_content()

        bill_type = bill_types.get(bill_identifier[:3], "bill")
        subs = self._subjects.get(bill_identifier, [])
        bid = bill_id_and_meta_string.replace(" ", "")

        if bid == "XXXXXX":
            self.warning(f"Skipping Junk Bill {bid}")
            return

        bill = Bill(
            bill_identifier,
            title=bill_title,
            chamber="upper",
            legislative_session=self._session_id,
            classification=bill_type,
        )
        bill.subject = subs

        if bill_desc:
            bill.add_abstract(bill_desc, note="abstract")
        bill.add_source(bill_url)

        if bill_title:
            bill.add_title(bill_title)

        bill_sponsor = bill_page.xpath(
            '//div[contains(@class, "detail-grid__item") and contains(string(.), "Sponsor")]/div[1]'
        )[0].text_content()

        bill_sponsor = self.normalize_sponsor_name(bill_sponsor)
        if "Senators" in bill_sponsor_link:
            chamber = "upper"
        else:
            chamber = None

        bill.add_sponsorship(
            bill_sponsor,
            entity_type="person",
            classification="primary",
            primary=True,
            chamber=chamber,
        )

        if bill_lr:
            bill.extras["MO_BILL_LR"] = bill_lr

        # MO Senate website lists Senate sponsors, so we assume chamber is upper
        chamber = "upper"
        co_spons = '//div[contains(@class, "detail-grid__item") and contains(string(.), "Co-Sponsors")]/div/span'
        co_sponsors_elements = bill_page.xpath(co_spons)
        if co_sponsors_elements:
            for element in co_sponsors_elements:
                name = element.text_content()
                name = self.normalize_sponsor_name(name)
                bill.add_sponsorship(
                    name,
                    entity_type="person",
                    classification="cosponsor",
                    primary=False,
                    chamber=chamber,
                )

        # get the actions
        actions_url = f"{bill_url}&handler=Actions"
        self._parse_senate_actions(bill, actions_url)

        versions_url = f"{bill_url}&handler=BillText"
        self._parse_senate_bill_versions(bill, versions_url)

        amdts_url = f"{bill_url}&handler=Amendments"
        self._parse_senate_amends(bill, amdts_url)

        yield bill

    def _parse_senate_bill_versions(self, bill: Bill, url: str):
        try:
            page = self.get(url).content
        except HTTPError:
            self.error(f"500 Error, unable to fetch {url}")
            return
        page = lxml.html.fromstring(page)

        for link in page.cssselect("div.link-card-stack a"):
            link_url = link.xpath("@href")[0]
            link_text = link.text_content().strip()
            if link_url.endswith("pdf"):
                mimetype = "application/pdf"
            else:
                mimetype = None
            bill.add_version_link(
                link_text,
                link_url,
                media_type=mimetype,
                on_duplicate="ignore",
            )

    def _parse_senate_actions(self, bill: Bill, url: str):
        try:
            page = self.get(url).content
        except HTTPError:
            self.error(f"500 Error, unable to fetch {url}")
            return
        page = lxml.html.fromstring(page)
        for row in page.cssselect("table tbody tr"):
            tds = row.cssselect("td")
            date = tds[0].text_content().strip()
            date = dt.datetime.strptime(date, "%m/%d/%Y")
            action = tds[1].text_content().strip()
            actor = senate_get_actor_from_action(action)
            type_class = self._get_action(actor, action)
            bill.add_action(
                action,
                TIMEZONE.localize(date),
                chamber=actor,
                classification=type_class,
            )

    def _parse_senate_amends(self, bill: Bill, url: str):
        try:
            page = self.get(url)
        except HTTPError:
            self.error(f"500 Error, unable to fetch {url}")
            return
        if "No amendments available for this bill" in page.text:
            return

        page = lxml.html.fromstring(page.content)
        for link in page.cssselect("div.link-card-stack a"):
            link_url = link.xpath("@href")[0]
            link_text = " ".join(link.text_content().split())

            if "adopted" in link_text.lower():
                bill.add_version_link(
                    link_text,
                    link_url,
                    # "SA 1 to SS for SCS S offered" is an amendment; "SS ..." substitutes are full text
                    classification=(
                        "amendment" if re.search(r"\bSA \d", link_text) else ""
                    ),
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )
            else:
                bill.add_document_link(
                    link_text,
                    link_url,
                    media_type="application/pdf",
                    on_duplicate="ignore",
                )

    def _scrape_upper_chamber(self, session):
        self.info("Scraping bills from upper chamber.")

        index_url = f"https://www.senate.mo.gov/BillTracking/Bills/BillList?year={session[:4]}&session={self.session_type(session)}"

        index_page = self.get(index_url).text
        index_page = lxml.html.fromstring(index_page)

        for card_header in index_page.cssselect("div.bill-card-header"):
            bill_sponsor_link = None
            bill_identifier_element = card_header.cssselect("div.bill-number a")
            if not bill_identifier_element:
                self.warning("Missing bill identifier element. Skipping.")
                continue

            link_el = bill_identifier_element[0]
            bill_identifier = link_el.text_content().strip()
            bill_identifier_link = link_el.get("href")  # None-safe, no IndexError

            # Extract sponsor handler link if present
            sponsor_elements = card_header.cssselect("div.bill-sponsor-handler div a")
            if sponsor_elements:
                bill_sponsor_link = sponsor_elements[0].get("href")

            if bill_identifier_link is None:
                self.warning(
                    f"Missing bill identifier link for bill {bill_identifier}. Skipping."
                )
                continue

            yield from self._parse_senate_billpage(
                bill_identifier_link, bill_identifier, bill_sponsor_link, session
            )

    def _scrape_lower_chamber(self, session):
        self.info("Scraping bills from lower chamber.")
        session_id = self._get_session_code(session)

        bill_list_url = f"https://documents.house.mo.gov/xml/{session_id}-BillList.xml"
        bl_response = None
        try:
            bill_list_content = self.get(bill_list_url)
        except HTTPError as e:
            # The House may one day take an old list down (404, 410) instead of
            # serving the error page below. Any other status, 5xx included, stops
            # the run: a lasting 500 on the current session mustn't quietly switch
            # it to the archive's HTML.
            if e.response.status_code not in (404, 410):
                raise
            problem = f"is gone ({e})"
        else:
            try:
                bl_response = lxml.etree.fromstring(bill_list_content.content)
            except lxml.etree.XMLSyntaxError:
                pass
            problem = (
                f"isn't an XML bill list ({bill_list_content.status_code}, "
                f"{bill_list_content.headers.get('content-type')}, "
                f"{len(bill_list_content.content)} bytes)"
            )
        if bl_response is None or bl_response.tag != "ROOT":
            # The House serves this XML only for recent sessions; for older ones the
            # URL answers 200 with an HTML error page. Past sessions are on the
            # House's archive site as HTML.
            self.warning(
                f"{bill_list_url} {problem}; "
                f"reading the House bills from {self._house_archive_url} instead"
            )
            yield from self._scrape_lower_chamber_archive(session, bill_list_url)
            return

        for bill in bl_response.xpath("//BillXML"):
            bill_url = bill.xpath("./BillXMLLink/text()")[0]
            bill_type = bill.xpath("./BillType/text()")[0]
            bill_num = bill.xpath("./BillNumber/text()")[0]
            bill_year = bill.xpath("./SessionYear/text()")[0]
            bill_code = bill.xpath("./SessionCode/text()")[0]
            bill_id = f"{bill_type} {bill_num}"

            bill_content = self.get(bill_url)
            try:
                ib_response = lxml.etree.fromstring(bill_content.content)
            except lxml.etree.XMLSyntaxError:
                self.logger.error(
                    f"Error parsing XML for bill {bill_num} at {bill_url}"
                )
                continue

            yield from self.parse_house_bill(
                ib_response, bill_id, bill_year, bill_code, session
            )

    # Past sessions: the House's archive site, in HTML. Each bill's pages are turned
    # into the same <BillInformation> document the XML feed has, so parse_house_bill
    # (titles, sponsors, actions, roll calls, versions) handles both sources.

    def _scrape_lower_chamber_archive(self, session, xml_url):
        year = session[:4]
        code = "R" if len(session) == 4 else session[4:]
        list_url = f"{self._house_archive_url}/BillList.aspx?year={year}&code={code}"
        try:
            page = lxml.html.fromstring(self.get(list_url).content)
        except HTTPError as e:
            raise RuntimeError(
                f"No House bill list for {session}: {xml_url} isn't XML and "
                f"{list_url} failed ({e})"
            ) from None
        bill_ids = []
        for href in page.xpath('//table[@id="reportgrid"]//a/@href'):
            match = re.search(r"[Bb]ill\.aspx\?bill=([A-Z]+\d+)&", href)
            if match and match.group(1) not in bill_ids:
                bill_ids.append(match.group(1))
        if not bill_ids:
            raise RuntimeError(
                f"No House bill list for {session}: {xml_url} isn't XML and "
                f"{list_url} lists no bills"
            )
        self.info(f"{len(bill_ids)} House bills listed at {list_url}")

        if code == "R":
            # The list leaves out the budget bills numbered from HB 2000 (2025:
            # HB 2002-2013 and 2017-2020), though their pages exist.
            found = []
            for number in range(2000, 2100):
                bill_id = f"HB{number}"
                if bill_id not in bill_ids and self._archive_bill_page(
                    bill_id, year, code
                ):
                    found.append(bill_id)
            self.info(f"{len(found)} budget bills not on the list: {found}")
            bill_ids += found

        for bill_id in bill_ids:
            yield from self._scrape_archive_bill(bill_id, year, code, session)

    @lru_cache(maxsize=256)
    def _archive_bill_page(self, bill_id, year, code):
        """The bill's archive page, or None if the House has no such bill."""
        url = (
            f"{self._house_archive_url}/BillContent.aspx"
            f"?bill={bill_id}&year={year}&code={code}&style=new"
        )
        try:
            page = lxml.html.fromstring(self.get(url).content)
        except HTTPError as e:
            self.warning(f"Could not fetch {url}: {e}")
            self._bad_urls.append(url)
            return None
        title = page.xpath('//*[@class="entry-title"]/div')
        if not title or not title[0].text_content().strip():
            return None
        page.make_links_absolute(url)
        return page, url

    def _scrape_archive_bill(self, bill_id, year, code, session):
        found = self._archive_bill_page(bill_id, year, code)
        if not found:
            self.warning(f"{bill_id}: listed, but its archive page is blank")
            return
        page, url = found
        try:
            info = self._archive_bill_information(page, bill_id, year, code)
        except (HTTPError, IndexError, ValueError) as e:
            self.warning(f"{bill_id}: could not read its archive pages ({e}); skipped")
            self._bad_urls.append(url)
            return
        prefix, number = re.match(r"([A-Z]+)(\d+)", bill_id).groups()
        for obj in self.parse_house_bill(
            info, f"{prefix} {number}", year, code, session
        ):
            if isinstance(obj, Bill):
                obj.add_source(url)
                if not obj.sponsorships and prefix == "HEC":
                    obj.add_sponsorship(
                        "Petition",
                        entity_type="",
                        classification="primary",
                        primary=True,
                    )
            yield obj

    def _archive_bill_information(self, page, bill_id, year, code):
        def clean(el):
            return re.sub(r"\s+", " ", el.text_content()).strip()

        def text(parent, tag, value):
            lxml.etree.SubElement(parent, tag).text = value
            return parent

        meta = {}
        for row in page.xpath("//table/tr[th and td]"):
            meta[clean(row.xpath("th")[0])] = row.xpath("td")[0]

        root = lxml.etree.Element("ROOT")
        info = lxml.etree.SubElement(root, "BillInformation")
        text(info, "BillNumber", bill_id)
        bill_string = meta.get("Bill String:")
        if bill_string is None:
            # caught in _scrape_archive_bill: the bill is skipped and named
            raise ValueError('its page has no "Bill String:" row')
        text(info, "CurrentBillString", clean(bill_string))
        title = lxml.etree.SubElement(info, "Title")
        description = page.xpath('//*[@class="BillDescription"]')
        text(title, "LongTitle", clean(description[0]) if description else "")

        sponsor = meta.get("Sponsor:")
        sponsor = clean(sponsor) if sponsor is not None else ""
        # an HEC (petition for a recount) has no member sponsor; the XML path then
        # records a "Petition" sponsorship, added in _scrape_archive_bill
        if sponsor and sponsor != "Petition":
            element = lxml.etree.SubElement(info, "Sponsor")
            text(element, "SponsorType", "Sponsor")
            text(element, "FullName", self.normalize_sponsor_name(sponsor))

        query = f"bill={bill_id}&year={year}&code={code}"
        cosponsors = lxml.html.fromstring(
            self.get(f"{self._house_archive_url}/CoSponsors.aspx?{query}").content
        )
        for row in cosponsors.xpath("//table//tr[td]"):
            cells = row.xpath("td")
            if len(cells) >= 2 and clean(cells[0]):
                element = lxml.etree.SubElement(info, "Sponsor")
                text(element, "SponsorType", "Co-Sponsor")
                text(element, "FullName", clean(cells[0]))

        actions_url = f"{self._house_archive_url}/BillActions.aspx?{query}"
        actions = lxml.html.fromstring(self.get(actions_url).content)
        last = None
        for row in actions.xpath("//table/tr[td]"):
            cells = row.xpath("td")
            if len(cells) < 3:
                continue
            date = clean(cells[0])
            if not date:
                # a continuation of the previous action's description
                if last is not None:
                    description = last.find("Description")
                    description.text = f"{description.text} {clean(cells[2])}".strip()
                continue
            last = self._archive_action(
                info, cells, clean, f"{self._house_archive_url}/Bill.aspx?{query}"
            )
        for action in info.findall("Action"):
            self._archive_roll_call(action)

        sections = {}
        for row in page.xpath('//div[contains(@class,"DocRow")]'):
            header = row.xpath(
                'preceding-sibling::div[contains(@class,"DocHeaderRow")][1]'
            )
            links = [
                a.get("href").strip()
                for a in row.xpath(".//a[@href]")
                if ".pdf" in a.get("href")
            ]
            if header and links and "/rollcalls/" not in links[0]:
                sections.setdefault(clean(header[0]), []).append((row, links[0]))

        for row, link in sections.get("Bill Text", []):
            element = lxml.etree.SubElement(info, "BillText")
            text(element, "BillTextLink", link)
            text(element, "DocumentName", self._archive_doc_name(row, clean))
        for row, link in sections.get("Bill Summary", []):
            element = lxml.etree.SubElement(info, "BillSummary")
            text(element, "SummaryTextLink", link)
            text(element, "DocumentName", self._archive_doc_name(row, clean))
        for row, link in sections.get("Amendments", []):
            element = lxml.etree.SubElement(info, "Amendment")
            text(element, "AmendmentText", link)
            # the XML feed's AmendmentDescription is the floor label ("HA 1", "SA 2"),
            # in the page's label after the LR number; without one,
            # parse_house_bill_versions names the amendment by its file
            cell = row.xpath('.//div[contains(@class,"DocInfoCell")]')
            label = re.search(r"\b[HS]A \d+\b", clean(cell[0]) if cell else "")
            if label:
                text(element, "AmendmentDescription", label.group(0))
            status = [
                img.get("title")
                for img in row.xpath(".//img[@title]")
                if img.get("title")
                in ("Adopted", "Defeated", "Distributed", "Withdrawn")
            ]
            text(element, "StatusDescription", status[0] if status else "")
        for row, link in sections.get("Fiscal Note", []):
            text(lxml.etree.SubElement(info, "FiscalNote"), "FiscalNoteLink", link)
        for row, link in sections.get("Testimony", []):
            text(lxml.etree.SubElement(info, "Witness"), "WitnessFormsLink", link)
        return root

    def _archive_doc_name(self, row, clean):
        name = row.xpath('.//div[contains(@class,"textType")]')
        return clean(name[0]) if name else ""

    def _archive_action(self, info, cells, clean, link):
        action = lxml.etree.SubElement(info, "Action")
        lxml.etree.SubElement(action, "Link").text = link
        lxml.etree.SubElement(action, "Description").text = clean(cells[2])
        month, day, year = clean(cells[0]).split("/")
        lxml.etree.SubElement(
            action, "PubDate"
        ).text = f"{year}-{int(month):02d}-{int(day):02d}"
        # the journal column: "H 1380 - 1381", "S 1179" or empty
        journal = re.match(r"([HS])\s*(\d+)(?:\s*-\s*(\d+))?", clean(cells[1]))
        if journal:
            chamber = "House" if journal.group(1) == "H" else "Senate"
            start = journal.group(2)
            lxml.etree.SubElement(action, f"{chamber}JournalStartPage").text = start
            lxml.etree.SubElement(action, f"{chamber}JournalEndPage").text = (
                journal.group(3) or start
            )
            for href in cells[1].xpath(".//a/@href") + cells[2].xpath(".//a/@href"):
                # the House links its journal through a PDF viewer: ...?file=<pdf>#page=N
                pdf = re.search(r"file=(\S+?\.pdf(?:#page=\d+)?)", href)
                if pdf:
                    lxml.etree.SubElement(action, "JournalLink").text = pdf.group(1)
                    break
        return action

    def _archive_roll_call(self, action):
        """Move "... - AYES: 95 NOES: 34 PRESENT: 25" into a <RollCall>, as in the XML,
        so parse_house_actions rebuilds the same action text and vote."""
        description = action.find("Description")
        match = re.search(
            r"^(.*?)\s*(?:-\s*)?AYES:\s*(\d*)\s*NOES:\s*(\d*)\s*PRESENT:\s*(\d*)\s*$",
            description.text or "",
        )
        if not match:
            return
        description.text = match.group(1)
        roll = lxml.etree.Element("RollCall")
        for tag, value in zip(
            ("TotalYes", "TotalNo", "TotalPresent"), match.groups()[1:]
        ):
            lxml.etree.SubElement(roll, tag).text = value
        action.insert(list(action).index(description) + 1, roll)

    def parse_house_bill(self, response, bill_id, bill_year, bill_code, session):
        official_title = response.xpath("//BillInformation/CurrentBillString/text()")[0]
        try:
            bill_desc = response.xpath("//BillInformation/Title/LongTitle/text()")[0]
        except IndexError:
            bill_desc = "No title provided by the state website"
        bill_type = "bill"
        triplet = bill_id[:3]
        if triplet in bill_types:
            bill_type = bill_types[triplet]
            bill_number = int(bill_id[3:].strip())
        else:
            bill_number = int(bill_id[3:])
        bid = bill_id.replace(" ", "")

        if bill_desc == "":
            if bill_number <= 20:
                # blank bill titles early in session are approp. bills
                bill_desc = "Appropriations Bill"
            else:
                self.logger.error(
                    "Blank title. Skipping. {} / {} / {}".format(
                        bill_id, bill_desc, official_title
                    )
                )
                return

        bill = Bill(
            identifier=bill_id,
            title=bill_desc,
            chamber="lower",
            legislative_session=session,
            classification=bill_type,
        )

        bill.add_title(official_title, note="official")
        bill_url = f"https://www.house.mo.gov/BillContent.aspx?bill={bid}&year={bill_year}&code={bill_code}&style=new"
        bill.add_source(bill_url)

        # add sponsors
        self.parse_house_sponsors(response, bill_id, bill)
        # add actions
        votes = self.parse_house_actions(response, bill)
        # yield if there are votes in the actions
        for vote in votes:
            yield vote
        # add bill versions
        self.parse_house_bill_versions(response, bill)
        # add bill subjects
        self.parse_house_bill_subjects(response, bill)

        yield bill

    def parse_house_sponsors(self, response, bill_id, bill):
        bill_sponsors = response.xpath("//BillInformation/Sponsor")
        for sponsor in bill_sponsors:
            sponsor_type = sponsor.xpath("./SponsorType/text()")[0]
            if sponsor_type == "Co-Sponsor":
                classification = "cosponsor"
                primary = False
            elif sponsor_type == "Sponsor":
                classification = "primary"
                primary = True
            elif sponsor_type == "HouseConferee" or sponsor_type == "SenateConferee":
                # these appear not to be actual sponsors of the bill but rather people who will
                # negotiate differing versions of the bill in a cross-chamber conference
                continue
            elif sponsor_type == "Handler":
                # slightly distinct from sponsor: The member who manages a bill on the floor of the House or Senate.
                # https://house.mo.gov/billtracking/info/glossary.htm
                # we decided to consider this a "cosponsor" relationship
                classification = "cosponsor"
                primary = False
            else:
                # didn't recognize sponsorship type, so we can't make this a sponsor
                # as classification is required (cannot be empty string)
                continue

            bill_sponsor = sponsor.xpath("./FullName/text()")[0]
            if bill_sponsor == "" and "HEC" in bill_id:
                bill.add_sponsorship(
                    "Petition", entity_type="", classification="primary", primary=True
                )
            else:
                bill.add_sponsorship(
                    bill_sponsor,
                    entity_type="person",
                    classification=classification,
                    primary=primary,
                )

    # Get the house bill actions and return the possible votes
    def parse_house_actions(self, response, bill):
        # add actions
        bill_actions = response.xpath("//BillInformation/Action")
        votes = []
        used_rolls = []

        for action in bill_actions:
            action_url = (
                action.xpath("./Link/text()")[0]
                .replace(".aspx", "actions.aspx")
                .strip()
            )
            # the correct action description in the website is the combination of
            # Description, Comments, and RollCall
            # = Description - Comments - RollCall
            action_title = action.xpath("./Description/text()")[0]
            # if there is comments
            if action.xpath("./Comments"):
                action_comment = action.xpath("./Comments/text()")[0]
                action_title = f"{action_title} - {action_comment}"
            action_date = dt.datetime.strptime(
                action.xpath("./PubDate/text()")[0], "%Y-%m-%d"
            )
            actor = house_get_actor_from_action(action_title)
            type_class = self._get_action(actor, action_title)

            # if there is rollcall
            if action.xpath("./RollCall"):
                try:
                    rc_yes = action.xpath("./RollCall/TotalYes/text()")[0]
                except IndexError:
                    rc_yes = ""
                try:
                    rc_no = action.xpath("./RollCall/TotalNo/text()")[0]
                except IndexError:
                    rc_no = ""
                try:
                    rc_present = action.xpath("./RollCall/TotalPresent/text()")[0]
                except IndexError:
                    rc_present = ""
                action_title = f"{action_title} - AYES: {rc_yes} NOES: {rc_no} PRESENT: {rc_present}"

                # the action text doesn't always say which chamber voted,
                # e.g. "Truly Agreed To and Finally Passed" on a Senate roll call
                if action.xpath("./SenateJournalStartPage"):
                    vote_chamber = "upper"
                elif action.xpath("./HouseJournalStartPage"):
                    vote_chamber = "lower"
                else:
                    vote_chamber = actor
                vote = VoteEvent(
                    chamber=vote_chamber,
                    motion_text=action_title,
                    result="pass" if int(rc_yes or 0) > int(rc_no or 0) else "fail",
                    classification="passage",
                    start_date=TIMEZONE.localize(action_date),
                    bill=bill,
                )
                vote.set_count("yes", int(rc_yes or 0))
                vote.set_count("no", int(rc_no or 0))
                vote.set_count("other", int(rc_present or 0))
                self._add_journal_roll(vote, action, bill, used_rolls)

                vote.add_source(action_url)
                votes.append(vote)

            bill.add_action(
                action_title,
                TIMEZONE.localize(action_date),
                chamber=actor,
                classification=type_class,
            )

            # get journals (uncomments if this script needs)
            # journal_link = action.xpath('./JournalLink/text()').get()
            # if journal_link:
            #     house_journal_start = action.xpath(
            #         './HouseJournalStartPage/text()').get()
            #     senate_journal_start = action.xpath(
            #         './SenateJournalStartPage/text()').get()
            #     house_journal_end = action.xpath(
            #         './HouseJournalEndPage/text()').get()
            #     senate_journal_end = action.xpath(
            #         './SenateJournalEndPage/text()').get()
            #     version = ' - '.join(list(filter(None, [house_journal_start, house_journal_end]))) or ' - '.join(
            #         list(filter(None, [senate_journal_start, senate_journal_end])))
            #     if version:
            #         version = 'S' if senate_journal_start else 'H' + version
            #     else:
            #         version = "Missing description"
            #     if 'pdf' in journal_link:
            #         mimetype = "application/pdf"
            #     else:
            #         mimetype = "text/html"
            #     bill.add_version_link(
            #         version,
            #         journal_link,
            #         media_type=mimetype,
            #         on_duplicate="ignore",
            #     )
        return votes

    @lru_cache(maxsize=None)
    def _journal_rolls(self, url):
        try:
            filename, _ = self.urlretrieve(url)
        except HTTPError:
            self.warning(f"Could not fetch journal {url}")
            return [], None
        text = convert_pdf(filename, "text").decode("utf-8", "replace")
        os.remove(filename)
        # House rolls list the Speaker as "Mr. Speaker"
        speaker = re.search(
            r"\bSpeaker ([A-Z][a-z]+) (?:in the Chair|resumed the Chair)", text
        )
        return parse_journal_rolls(split_journal_pages(text)), (
            speaker.group(1) if speaker else None
        )

    @lru_cache(maxsize=None)
    def _senate_journals(self, year):
        url = f"https://www.senate.mo.gov/journallist/?SelectedYear={year}"
        # e.g. /26info/Journals/RDay6205061522-1559.pdf: day 62, May 6, pages 1522-1559.
        # R is the regular session, V the veto session, T1/T2 extraordinary sessions.
        # A few files are named "Rday" instead.
        return [
            (prefix, mmdd, int(start), int(end), f"https://www.senate.mo.gov{path}")
            for path, prefix, mmdd, start, end in set(
                re.findall(
                    r"(/\d\dinfo/Journals/([A-Z]\d?)[Dd]ay\d\d(\d{4})(\d+)-(\d+)\.pdf)",
                    self.get(url).text,
                )
            )
        ]

    def _senate_journal_url(self, page, date):
        session = self._session_id
        prefixes = ("R", "V") if len(session) == 4 else (f"T{session[-1]}",)
        candidates = [
            (mmdd, url)
            for prefix, mmdd, start, end, url in self._senate_journals(session[:4])
            if prefix in prefixes and start <= page <= end
        ]
        if not candidates:
            return None
        # veto session pages restart at 1, so take the journal closest to the action date
        day = int(date[5:7] + date[8:10])
        return min(candidates, key=lambda c: abs(int(c[0]) - day))[1]

    def _add_journal_roll(self, vote, action, bill, used_rolls):
        """Add voter names from the House or Senate journal roll call this action cites."""
        senate = action.xpath("./SenateJournalStartPage/text()")
        house = action.xpath("./HouseJournalStartPage/text()")
        date = action.xpath("./PubDate/text()")[0]
        if senate:
            start = int(senate[0])
            end = int((action.xpath("./SenateJournalEndPage/text()") or senate)[0])
            url = self._senate_journal_url(start, date)
        elif house:
            start = int(house[0])
            end = int((action.xpath("./HouseJournalEndPage/text()") or house)[0])
            url = (action.xpath("./JournalLink/text()") or [""])[0].split("#")[0]
        else:
            self._roll_stats["no journal page"] += 1
            return
        if not url or not url.endswith(".pdf"):
            self._roll_stats["no journal"] += 1
            return

        rolls, speaker = self._journal_rolls(url)
        counts = {c["option"]: c["value"] for c in vote.counts}
        # combined bills are cited as e.g. "HCS HBs 1663, 1607 & 1973"
        prefix, number = bill.identifier.split()
        bill_re = re.compile(rf"\b{prefix}s?\s+(?:\d+\s*(?:,|&|and)\s*)*{number}\b")
        status = "no roll in journal"
        for roll in rolls:
            if (
                id(roll) in used_rolls
                or not start <= (roll["page"] or 0) <= end + 1
                or not bill_re.search(roll["context"])
            ):
                continue
            yes = roll["counts"].get("ayes", roll["counts"].get("yeas"))
            no = roll["counts"].get("noes", roll["counts"].get("nays"))
            if (yes, no, roll["counts"].get("present", 0)) != (
                counts["yes"],
                counts["no"],
                counts["other"],
            ):
                status = "counts differ from journal"
                continue
            used_rolls.append(id(roll))
            if not roll["complete"]:
                status = "journal names don't match its counts"
                break
            for key, count in roll["counts"].items():
                if ROLL_OPTIONS[key] in ("absent", "excused", "abstain"):
                    vote.set_count(ROLL_OPTIONS[key], count)
            for option, name in roll["votes"]:
                if name == "Mr. Speaker" and speaker:
                    name = speaker
                vote.vote(option, name)
            vote.add_source(url)
            status = "full roll"
            break
        self._roll_stats[status] += 1
        if status != "full roll":
            self.info(
                f"{bill.identifier} {vote.motion_text}: {status} ({url} p. {start})"
            )

    # Get the house bill versions
    def parse_house_bill_versions(self, response, bill):
        # house bill text
        for row in response.xpath("//BillInformation/BillText"):
            # some rows are just broken links, not real versions
            if row.xpath("./BillTextLink/text()"):
                version = row.xpath("./DocumentName/text()")[0]
                if not version:
                    version = "Missing description"
                path = row.xpath("./BillTextLink/text()")[0]
                if ".pdf" in path:
                    mimetype = "application/pdf"
                else:
                    mimetype = "text/html"
                bill.add_version_link(
                    version, path, media_type=mimetype, on_duplicate="ignore"
                )

        # house bill summaries
        for row in response.xpath("//BillInformation/BillSummary"):
            try:
                document = row.xpath("./DocumentName/text()")[0]
            except IndexError:
                # occasionally the xml element is just empty, ignore
                continue
            if document:
                path = row.xpath("./SummaryTextLink/text()")[0]
                summary_name = "Bill Summary ({})".format(document)
                if ".pdf" in path:
                    mimetype = "application/pdf"
                else:
                    mimetype = "text/html"
                bill.add_document_link(
                    summary_name, path, media_type=mimetype, on_duplicate="ignore"
                )

        # house bill amendments
        for row in response.xpath("//BillInformation/Amendment"):
            try:
                version = row.xpath("./AmendmentDescription/text()")[0]
            except IndexError:
                version = None
            path = row.xpath("./AmendmentText/text()")[0].strip()
            path_name = path.split("/")[-1].replace(".pdf", "")
            summary_name = f"Amendment {version or path_name}"

            status_desc = (row.xpath("./StatusDescription/text()") or [""])[0]
            if status_desc:
                summary_name = f"{summary_name} ({status_desc})"

            if ".pdf" in path:
                mimetype = "application/pdf"
            else:
                mimetype = "text/html"
            bill.add_version_link(
                summary_name,
                path,
                classification="amendment",
                media_type=mimetype,
                on_duplicate="ignore",
            )

        # house fiscal notes
        for row in response.xpath("//BillInformation/FiscalNote"):
            path = row.xpath("./FiscalNoteLink/text()")[0].strip()
            version = path.split("/")[-1].replace(".pdf", "")
            summary_name = f"Fiscal Note {version}"
            if ".pdf" in path:
                mimetype = "application/pdf"
            else:
                mimetype = ""
            bill.add_document_link(
                summary_name, path, media_type=mimetype, on_duplicate="ignore"
            )

        # house Witnesses
        for row in response.xpath("//BillInformation/Witness"):
            witness_elems = row.xpath("./WitnessFormsLink/text()")
            if not witness_elems or len(witness_elems) == 0:
                self.logger.warning(
                    f"Found missing Witness Form link for bill {bill.identifier}"
                )
                continue
            path = witness_elems[0].strip()
            summary_name = "Bill Summary (Witnesses)"
            if ".pdf" in path:
                mimetype = "application/pdf"
            else:
                mimetype = ""
            bill.add_document_link(
                summary_name, path, media_type=mimetype, on_duplicate="ignore"
            )

    def parse_house_bill_subjects(self, response, bill):
        for row in response.xpath("//BillInformation/SubjectIndex"):
            subject = row.xpath("./SubjectName/text()")[0]
            if not subject:
                subject = "Missing subject"
            bill.add_subject(subject)

    def scrape(self, chamber=None, session=None):
        # special sessions and other year manipulation messes up the session variable
        # but we need it for correct output
        self._session_id = session
        self._roll_stats = Counter()

        if chamber in ["upper", None]:
            self._scrape_senate_subjects(session)
            yield from self._scrape_upper_chamber(session)
        if chamber in ["lower", None]:
            yield from self._scrape_lower_chamber(session)

        self.info(f"Journal roll calls: {dict(self._roll_stats)}")

        if len(self._bad_urls) > 0:
            self.warning("WARNINGS:")
            for url in self._bad_urls:
                self.warning("{}".format(url))
