import pytest

from directory_scraper.fetcher import Fetcher, Pacer, parse_retry_after
from directory_scraper.parser import convert, to_number
from directory_scraper.pipeline import safe_name


@pytest.mark.parametrize("text, number", [
    ("€ 45,50", 45.5), ("45.50 €", 45.5), ("1.250,50 €", 1250.5), ("£1,250.50", 1250.5), ("1 250,00 zł", 1250),
    ("¥12,500", 12500), ("₹1,25,000", 125000), ("0.125", 0.125), ("-3.5", -3.5), ("1,234,567", 1234567),
    (80, 80), ("Free", None), ("", None)])
def test_numbers_written_in_different_countries(text, number):
    assert to_number(text) == number


def test_contact_details_are_tidied():
    assert convert(" 0044 (20) 7946-0000 ", "phone") == "+442079460000"
    assert convert("mailto:Hello@Example.com", "email") == "hello@example.com"
    assert convert("n/a", "phone") is None


def test_folder_names_cannot_escape():
    assert "/" not in safe_name("../../etc/passwd") and "." not in safe_name("../../etc/passwd")


def test_retry_after_number_or_date():
    assert parse_retry_after("12") == 12
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0
    assert parse_retry_after("soon") is None


def test_pacing(monkeypatch):
    clock, naps = [100.0], []
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    monkeypatch.setattr("time.sleep", naps.append)
    pacer = Pacer(2)
    for _ in range(4):
        pacer.wait()
    assert naps == [0.5, 1.0, 1.5]


def test_default_is_slow():
    assert Fetcher("x").pacer.interval == 0.5
