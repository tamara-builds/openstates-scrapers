import os

import lxml.html

from ..bills import vote_roll

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def roll(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return list(vote_roll(lxml.html.fromstring(f.read())))


# House roll call 778 of the 2025 session (HB 1104, 7/1/2026), cut to the vote card:
# https://www.ncleg.gov/Legislation/Votes/RollCallVoteTranscript/2025/H/778
# Ayes 105, Noes 10, Not Voting 0, Excused Absence 5, Excused Vote 0.


def test_unaffiliated_members_are_read():
    votes = roll("rollcall_2025_H_778.html")
    assert ("yes", "Cunningham") in votes
    assert ("yes", "Majeed") in votes


def test_the_roll_matches_the_page_counts():
    votes = roll("rollcall_2025_H_778.html")
    options = [option for option, _ in votes]
    assert options.count("yes") == 105
    assert options.count("no") == 10
    assert options.count("absent") == 5
    assert len(votes) == 120


def test_each_member_is_read_once():
    # the "mt-3" rows repeat two party blocks side by side
    names = [name for _, name in roll("rollcall_2025_H_778.html")]
    assert len(names) == len(set(names))
