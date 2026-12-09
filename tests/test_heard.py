from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from harness import heard, speak
from harness.heard import numbers

NOW = datetime(2030, 3, 5, 10, 0, tzinfo=ZoneInfo("America/Chicago"))      # a Tuesday


@pytest.mark.parametrize("text,expected", [
    ("twenty four hundred", [2400]),
    ("two thousand one hundred", [2100]),
    ("two thousand and fifty", [2050]),
    ("twenty-one fifty", [2150, 21.5]),
    ("two fifty", [250, 2.5]),
    ("two oh five", [205, 2.05]),
    ("two point one", [2.1]),
    ("$2,400", [2400]),
    ("2.4k", [2400]),
    ("can you do 2100 dollars", [2100]),
    ("nineteen hundred", [1900]),
    ("three grand", [3000]),
    ("two thousand fifty", [2050]),
    ("no numbers here", []),
])
def test_numbers(text, expected):
    assert numbers.candidates(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("nine nine oh, double zero, one", "990001"),
    ("it's 9 9 0 0 0 2", "990002"),
    ("MC number nine nine zero zero zero three", "990003"),
    ("triple nine", "999"),
])
def test_digits(text, expected):
    assert [r["value"] for r in heard.read("digits", text, {}, {})] == [expected]


@pytest.mark.parametrize("text", ["nine nine oh maybe one", "double", "", "ninety one"])
def test_digits_with_a_stray_word_have_no_reading(text):
    assert heard.read("digits", text, {}, {}) == []


AMOUNT = {"units": ["total", "per_mile"], "plausible": {"min_share_of_standing_offer": 0.5}}


def amounts(text, standing, miles):
    return [(r["value"], r["unit"]) for r in
            heard.read("amount", text, AMOUNT, {"standing": standing, "quantities": {"per_mile": miles}})]


def test_amount_two_fifty_long_run_has_one_reading():
    # 250 total is far below a 2,000 offer; 2.50 a mile over 800 miles is 2,000.
    assert amounts("two fifty", 2000, 800) == [("2000", "per_mile")]


def test_amount_two_fifty_short_run_is_ambiguous():
    # 250 total, or 2.50 a mile over 120 miles: both are plausible next to a 400 offer.
    assert amounts("two fifty", 400, 120) == [("250", "total"), ("300", "per_mile")]


def test_amount_far_below_the_offer_has_no_reading():
    assert amounts("one hundred", 1850, 452) == []


def test_amount_with_a_unit_said():
    assert amounts("2.10 a mile", 1850, 1000) == [("2100", "per_mile")]
    assert amounts("twenty four hundred total", 1850, 452) == [("2400", "total")]
    assert amounts("can you do 2,100", 1850, 452) == [("2100", "total")]


@pytest.mark.parametrize("text,expected", [
    ("jay at north haul dot example dot com", "jay@northhaul.example.com"),
    ("dispatch at prairie line dot example", "dispatch@prairieline.example"),
    ("j dot smith underscore 7 at example dot org", "j.smith_7@example.org"),
    ("Ops@ColdCreek.example", "ops@coldcreek.example"),
])
def test_email(text, expected):
    assert [r["value"] for r in heard.read("email", text, {}, {})] == [expected]


def test_email_read_back_spells_unusual_parts():
    assert speak.email("jay@northhaul.example.com") == "J, A, Y, at, N, O, R, T, H, H, A, U, L dot example dot com"
    assert heard.read("email", "jay at dot com", {}, {}) == []


@pytest.mark.parametrize("text,expected", [
    ("tomorrow", ["2030-03-06"]),
    ("today", ["2030-03-05"]),
    ("the day after tomorrow", ["2030-03-07"]),
    ("friday", ["2030-03-08"]),
    ("next friday", ["2030-03-08", "2030-03-15"]),
    ("march sixth", ["2030-03-06"]),
    ("March 4th", ["2031-03-04"]),            # already past this year
    ("the twenty first of april", ["2030-04-21"]),
    ("2030-03-09", ["2030-03-09"]),
    ("4/3", ["2030-04-03", "2031-03-04"]),
    ("sometime soon", []),
])
def test_dates(text, expected):
    got = heard.read("datetime", text, {}, {"tz": "America/Chicago", "now": NOW})
    assert [r["value"] for r in got] == expected


@pytest.mark.parametrize("text,expected", [
    ("march fourth nineteen eighty five", ["1985-03-04"]),
    ("3/4/85", ["1985-03-04", "1985-04-03"]),
    ("July 9 1990", ["1990-07-09"]),
    ("march fourth", []),                     # a birth date needs its year
])
def test_past_dates(text, expected):
    got = heard.read("datetime", text, {"past": True}, {"tz": "America/Chicago", "now": NOW})
    assert [r["value"] for r in got] == expected


def test_datetime_with_time_keeps_both_halves_of_the_day():
    rule = {"part": "datetime"}
    got = heard.read("datetime", "tomorrow at nine", rule, {"tz": "America/Chicago", "now": NOW})
    assert [r["value"] for r in got] == ["2030-03-06T09:00", "2030-03-06T21:00"]
    got = heard.read("datetime", "tomorrow at 9 am", rule, {"tz": "America/Chicago", "now": NOW})
    assert [r["label"] for r in got] == ["Wednesday, March 6th at 9 AM Central"]


@pytest.mark.parametrize("words,expected", [
    ("yes, book it", True), ("yeah that's right", True), ("no, that's wrong", False),
    ("wait, actually make it Tuesday", False), ("hmm", None), ("", None), (None, None),
    ("that's not right", False), ("go ahead", True),
])
def test_confirmation(words, expected):
    assert heard.affirm(words) is expected


def test_speech_forms():
    assert speak.digits("990001") == "nine, nine, zero, zero, zero, one"
    assert speak.money(2100) == "2,100 dollars"
    assert speak.when(datetime(2030, 3, 4, 14, 0, tzinfo=ZoneInfo("UTC")), "America/Chicago") == "Monday, March 4th at 8 AM Central"
    assert speak.when(datetime(2030, 3, 4, 13, 0, tzinfo=ZoneInfo("UTC")), "America/Phoenix") == "Monday, March 4th at 6 AM Arizona"
    assert speak.mask_email("dispatch@prairieline.example") == "d***@prairieline.example"
