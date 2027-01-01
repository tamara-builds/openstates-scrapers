from ..bills import split_measure_summary

# Real MeasureSummary text from the Oregon Legislature's API (shortened where marked "...").

PLAIN = (
    "\tDigest: Honors an important agency that helps fight fires as it turns 75 years old. "
    "(Flesch Readability Score: 71.7). \n\tCelebrates the 75th anniversary of the Oregon Fire "
    "District Directors Association."
)

# 2026R1 SJR 203: an amended measure, the current digest in bold, the replaced one in brackets.
AMENDED = (
    "\t<b>Digest: Amends the Constitution to say that there is a right to be free from enforcement "
    "of the law by secret police. (Flesch Readability Score: 64.6).</b> \n\t[<i>Digest: Amends the "
    "Constitution to say that police may not wear masks and must wear ID. (Flesch Readability "
    "Score: 78.8).</i>] \n\tProposes an amendment to the Oregon Constitution [<i>providing that law "
    "enforcement officers may not be masked</i>] ..."
)

# 2025R1 HB 3740: the source starts with a stray closing tag.
STRAY_CLOSE = (
    "\t</b> \n\tDigest: The Act tells school districts and certain private schools to designate "
    "sports by gender. (Flesch Readability Score: 77.4). \n\tRequires school districts ..."
)

# 2025R1 HJR 9: the score in lower case.
LOWER_CASE = (
    "\tDigest: The measure asks voters to change when recall elections take place. (Flesch "
    "readability score: 74.8). \n\tProposes an amendment to the Oregon Constitution ..."
)


def test_plain():
    assert split_measure_summary(PLAIN) == (
        "Honors an important agency that helps fight fires as it turns 75 years old.",
        "Celebrates the 75th anniversary of the Oregon Fire District Directors Association.",
    )


def test_amended_keeps_no_stray_tags_and_the_current_digest():
    digest, summary = split_measure_summary(AMENDED)
    assert digest == (
        "Amends the Constitution to say that there is a right to be free from enforcement of the "
        "law by secret police."
    )
    assert summary.startswith("Proposes an amendment to the Oregon Constitution [<i>providing")
    assert "Digest" not in summary and "Flesch" not in summary


def test_stray_closing_tag_at_the_start():
    digest, summary = split_measure_summary(STRAY_CLOSE)
    assert digest.startswith("The Act tells school districts")
    assert summary == "Requires school districts ..."


def test_score_written_another_way():
    for text in (
        LOWER_CASE,
        LOWER_CASE.replace("readability score: 74.8)", "Readability Score 74.8)"),
        LOWER_CASE.replace("readability score: 74.8)", "Readability Test: 74.8)"),
        LOWER_CASE.replace("readability score: 74.8).", "Readability Score: 74.8)"),
    ):
        digest, summary = split_measure_summary(text)
        assert digest == "The measure asks voters to change when recall elections take place."
        assert summary == "Proposes an amendment to the Oregon Constitution ..."


def test_no_digest():
    assert split_measure_summary("Requires the study of X.") == (None, "Requires the study of X.")


def test_digest_without_a_score_keeps_the_summary_whole():
    # With no score to end it, no digest is cut: the lazy match must not run into the summary.
    text = "\tDigest: Honors a fire agency. \n\tCelebrates the 75th anniversary of the association."
    assert split_measure_summary(text) == (
        None,
        "Digest: Honors a fire agency. Celebrates the 75th anniversary of the association.",
    )


def test_replaced_digest_without_a_score_is_left_alone():
    text = "[<i>Digest: Old wording.</i>] Requires the study of X."
    assert split_measure_summary(text) == (None, text)
