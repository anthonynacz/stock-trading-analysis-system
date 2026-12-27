"""Labels on News & earnings: what a headline is about, and what an analyst changed."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.analyst_tracker import changes_for_display, rating_change
from utils.news_kind import news_kind


@pytest.mark.parametrize("headline,kind", [
    ("Barclays Upgrades Equinix to Overweight From Equalweight, Price Target is $1,164", "UPGRADE"),
    ("Rocket Companies Stock Climbs as JPMorgan Upgrades It", "UPGRADE"),
    ("Baird Downgrades Fastenal to Neutral, Price Target is $56", "DOWNGRADE"),
    ("RBC cuts Acme to Sector Perform", "DOWNGRADE"),
    ("JPMorgan cuts FIS to Underweight, upgrades ADP to Neutral", "ANALYST"),        # both ways: no single direction
    ("Mizuho Adjusts Price Target on Marathon Petroleum to $390 From $440", "TARGET_DOWN"),
    ("Evercore ISI Adjusts Price Target on Motorola Solutions to $625 From $575", "TARGET_UP"),
    ("Truist Lifts Price Target on Hilton to $317 From $316, Keeps Hold Rating", "TARGET_UP"),
    ("Rothschild & Co Redburn Initiates Republic Services at Neutral With $250 Price Target", "ANALYST"),
    ("OLLI Q3 Earnings Beat on Stronger Comps, Fiscal 2026 View Raised", "EARNINGS"),
    ("Cencora completes acquisition of EyeSouth for $900M", "DEAL"),
    ("Roblox sued by FTC over allegations it misled parents about child safety", "LEGAL"),
    ("Micron Technology Insider Sold Shares Worth $3,916,185", "INSIDER"),
    ("US consumer confidence slumps after post-election bump", "ECONOMY"),
    ("L3Harris Secures $6B Contract Extension", "PRODUCT"),
    # no category fits: no label, where the stored category says MACRO
    ("Why Did Marvell Stock Fall On Tuesday?", "OTHER"),
    ("ConocoPhillips Stock Rallies 41% in a Year: Is It Time to Buy?", "OTHER"),
    ("Verizon upgrades its network in Texas", "OTHER"),
    ("Moody's downgrades Acme's credit rating", "OTHER"),
    (None, "OTHER"),
])
def test_news_kind(headline, kind):
    assert news_kind(headline) == kind


@pytest.mark.parametrize("args,change", [
    (("Equal-Weight", "Overweight", 100, 90), "UPGRADE"),          # the grade counts before the target
    (("Buy", "Strong Buy", None, None), "UPGRADE"),
    (("Outperform", "Market Perform", 100, 100), "DOWNGRADE"),
    (("Outperform", "Buy", None, None), None),                     # the same grade in other words
    (("Buy", "Buy", 100, 120), "TARGET_UP"),
    (("Buy", "Buy", 120, 100), "TARGET_DOWN"),
    (("Buy", "Buy", 100, 100), None),
    ((None, "Buy", None, 100), "NEW"),
    (("Buy", "Not Rated", None, None), None),
])
def test_rating_change(args, change):
    assert rating_change(*args) == change


def rating(i, ticker, firm, was, now, at, source="yahoo", pts=(None, None)):
    return SimpleNamespace(id=i, ticker=ticker, analyst_firm=firm, previous_rating=was, new_rating=now, previous_pt=pts[0],
                           new_pt=pts[1], source=source, published_at=at)


def test_changes_are_newest_first_with_rating_changes_ahead_and_one_row_per_event():
    d = lambda day, h=0: datetime(2027, 1, day, h, tzinfo=timezone.utc)  # noqa: E731
    rows = [rating(1, "AAA", "Argus", "Buy", "Buy", d(20, 13), pts=(10, 12)), rating(2, "BBB", "Baird", "Buy", "Hold", d(20, 13)),
            rating(3, "BBB", "Baird", "Buy", "Hold", d(20), source="fmp"),                 # the same event from the feed
            rating(4, "AAA", "UBS", "Hold", "Buy", d(22), source="fmp"), rating(5, "AAA", "Citi", "Buy", "Buy", d(22, 13))]
    out = changes_for_display(rows, {"BBB"})
    assert [(c["ticker"], c["change"], c["date"], c["held"]) for c in out] == [
        ("AAA", "UPGRADE", "2027-01-22", False), ("BBB", "DOWNGRADE", "2027-01-20", True), ("AAA", "TARGET_UP", "2027-01-20", False)]
