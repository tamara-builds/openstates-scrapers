import datetime
import logging
import re

from dateutil import parser

from openstates.scrape import Scraper, Bill
from .apiclient import OregonLegislatorODataClient
from .utils import index_legislators, get_timezone, url_fix, SESSION_KEYS

logger = logging.getLogger("openstates")

# One "Digest: ... (Flesch Readability Score: N)." sentence. On an amended measure the current
# digest is bold (<b>...</b>) and the replaced one follows in brackets and italics ([<i>...</i>]).
# Each is matched with its own markup, lazily, so the summary after them keeps no stray tags.
# The score is written several ways: "Score:", "Score", "score:", "Test:", extra spaces, no
# final period.
_SCORE = r"\(\s*Flesch\s+Readability\s+(?:Score|Test)\s*:?\s*[0-9.]+\s*\)\.?"
replaced_digest_regex = re.compile(
    r"\[\s*<i>\s*Digest:.*?" + _SCORE + r"\s*</i>\s*\]", re.S | re.I
)
current_digest_regex = re.compile(
    r"(?:<b>\s*)?Digest:(?P<text>.*?)" + _SCORE + r"(?:\s*</b>)?", re.S | re.I
)


def split_measure_summary(summary):
    """MeasureSummary holds a short plain-language digest (with its readability score) and
    then the longer summary. Returns (digest, summary): the current digest's sentence, or None,
    and the longer summary without any digest, whitespace collapsed."""
    rest = replaced_digest_regex.sub(" ", summary)
    digest = None
    match = current_digest_regex.search(rest)
    if match:
        digest = re.sub(r"\s+", " ", match.group("text")).strip() or None
        rest = rest[: match.start()] + " " + rest[match.end() :]
    # Closing tags with nothing before them (some source text starts with a stray "</b>").
    rest = re.sub(r"^(?:\s*</[bi]>)+", "", rest)
    rest = re.sub(r"\s+", " ", rest).strip()
    return digest, rest


class ORBillScraper(Scraper):
    tz = get_timezone()

    bill_types = {
        "B": "bill",
        "M": "memorial",
        "R": "resolution",
        "JM": "joint memorial",
        "JR": "joint resolution",
        "CR": "concurrent resolution",
    }

    chamber_code = {"S": "upper", "H": "lower"}

    action_classifiers = (
        (".*Presession Released to the Public.*", ["filing"]),
        (".*Introduction and first reading.*", ["introduction", "reading-1"]),
        (".*First reading.*", ["introduction", "reading-1"]),
        (".*Second reading.*", ["reading-2"]),
        (".*Referred to .*", ["referral-committee"]),
        (".*Assigned to Subcommittee.*", ["referral-committee"]),
        (".*Recommendation: Do pass.*", ["committee-passage-favorable"]),
        (".*Governor signed.*", ["executive-signature"]),
        (".*Third reading.* Passed", ["passage", "reading-3"]),
        (".*Third reading.* Failed", ["reading-3"]),
        (".*President signed.*", ["passage"]),
        (".*Speaker signed.*", ["passage"]),
        (".*Final reading.* Adopted", ["passage"]),
        (".*Read third time .* Passed", ["passage", "reading-3"]),
        (r".*Read\. .* Adopted.*", ["passage"]),
    )

    def scrape(self, session=None):
        self.api_client = OregonLegislatorODataClient(self)
        yield from self.scrape_bills(session)

    def scrape_bills(self, session):
        session_key = SESSION_KEYS[session]
        measures_response = self.api_client.get(
            "measures", page=500, session=session_key
        )

        legislators = index_legislators(self, session_key)

        for measure in measures_response:
            bid = "{} {}".format(measure["MeasurePrefix"], measure["MeasureNumber"])
            chamber = self.chamber_code[bid[0]]
            bill = Bill(
                bid.replace(" ", ""),
                legislative_session=session,
                chamber=chamber,
                title=measure["RelatingTo"],
                classification=self.bill_types[measure["MeasurePrefix"][1:]],
            )
            if measure.get("MeasureSummary", None):
                # MeasureSummary holds two abstracts: a plain-language "digest" (with its
                # readability score) and a longer summary. Each is kept, with its own note.
                digest, abstract = split_measure_summary(measure["MeasureSummary"])
                if abstract:
                    bill.add_abstract(abstract, note="summary")
                if digest:
                    bill.add_abstract(digest, note="digest")

            if measure["RelatingTo"] is None:
                self.warning("No bill title for {}, skipping.".format(bid))
                continue

            for sponsor in measure["MeasureSponsors"]:
                legislator_code = sponsor["LegislatoreCode"]  # typo in API
                if legislator_code:
                    try:
                        legislator = legislators[legislator_code]
                    except KeyError:
                        logger.warning(
                            "Legislator {} not found in session {}".format(
                                legislator_code, session
                            )
                        )
                        legislator = legislator_code
                    bill.add_sponsorship(
                        name=legislator,
                        classification={"Chief": "primary", "Regular": "cosponsor"}[
                            sponsor["SponsorLevel"]
                        ],
                        entity_type="person",
                        primary=True if sponsor["SponsorLevel"] == "Chief" else False,
                    )

            bill.add_source(
                "https://olis.oregonlegislature.gov/liz/{session}/Measures/Overview/{bid}".format(
                    session=session_key, bid=bid.replace(" ", "")
                )
            )
            for document in measure["MeasureDocuments"]:
                # TODO: probably mixing documents & versions here - should revisit
                document_url = url_fix(document["DocumentUrl"])
                try:
                    bill.add_version_link(
                        document["VersionDescription"],
                        document_url,
                        classification=(
                            "amendment"
                            if "Amendments to" in document["VersionDescription"]
                            else ""
                        ),
                        media_type="application/pdf",
                    )
                except ValueError:
                    logger.warning("Duplicate link found for {}".format(document_url))

            for agenda_item in measure["CommitteeAgendaItems"]:
                for document in agenda_item["CommitteeProposedAmendments"]:
                    if "adopted" in document["Meaning"].lower():
                        amd_name = "{} Amendment {}".format(
                            document["CommitteeCode"], document["AmendmentNumber"]
                        )
                        amendment_url = url_fix(document["ProposedAmendmentUrl"])
                        bill.add_version_link(
                            amd_name,
                            amendment_url,
                            classification="amendment",
                            media_type="application/pdf",
                            on_duplicate="ignore",
                        )
                    elif "proposed" in document["Meaning"].lower():
                        dt = parser.isoparse(document["MeetingDate"])
                        when = dt.date().isoformat()
                        note_name = f"{when} {document['Meaning']} Amendment {document['AmendmentNumber']}"
                        bill.add_document_link(
                            note=note_name,
                            url=document["ProposedAmendmentUrl"],
                            date=when,
                            media_type="application/pdf",
                        )

            for action in measure["MeasureHistoryActions"]:
                classifiers = self.determine_action_classifiers(action["ActionText"])
                when = datetime.datetime.strptime(
                    action["ActionDate"], "%Y-%m-%dT%H:%M:%S"
                )
                when = self.tz.localize(when)
                bill.add_action(
                    action["ActionText"],
                    when,
                    chamber=self.chamber_code[action["Chamber"]],
                    classification=classifiers,
                )

            yield bill

    def determine_action_classifiers(self, action):
        types = []
        for expr, types_ in self.action_classifiers:
            m = re.match(expr, action)
            if m:
                types += types_
        return types
