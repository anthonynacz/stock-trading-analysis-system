"""utils/company_match.py: ordinary words are not companies, and real mentions still link."""
import pytest

from utils.company_match import find_company
from utils.scoring import compute_ticker_relevance

NAMED = [
    ("NOW", "ServiceNow, Inc.", "ServiceNow raises its outlook"), ("NOW", "ServiceNow, Inc.", "Why (NYSE: NOW) fell"),
    ("TGT", "Target Corporation", "Target's holiday sales beat"), ("TGT", "Target Corporation", "Target Stock Jumps 8%"),
    ("TGT", "Target Corporation", "Costco vs. Target: Which Is the Better Buy?"),
    ("V", "Visa Inc.", "Visa raises dividend"), ("GAP", "The Gap, Inc.", "Gap Reports Third Quarter Results"),
    ("BAC", "Bank of America Corporation", "Bank of America Tops Estimates"),
    ("ARM", "Arm Holdings plc", "Arm Stock Slides After Results"),
    ("META", "Meta Platforms, Inc.", "Alphabet and Meta cut buybacks"),
    ("GOOGL", "Alphabet Inc.", "Google Cloud signs a deal"), ("NVDA", "NVIDIA Corporation", "Nvidia's new chip ships"),
    ("USB", "U.S. Bancorp", "U.S. Bancorp names a new CEO"), ("AMD", "Advanced Micro Devices, Inc.", "AMD wins an order"),
    ("PANW", "Palo Alto Networks, Inc.", "Palo Alto Soars 5%"), ("TGT", "Target Corporation", "Sales rose at retailer Target this week"),
]
NOT_NAMED = [
    ("NOW", "ServiceNow, Inc.", "Stocks to buy now as the Fed cuts rates"), ("NOW", "ServiceNow, Inc.", "BUY NOW: 5 STOCKS"),
    ("TGT", "Target Corporation", "Analyst lifts price target on Tesla"),
    ("TGT", "Target Corporation", "Morgan Stanley Raises Its Spotify Target to $750"),
    ("V", "Visa Inc.", "Trump announces new visa rules"), ("V", "Visa Inc.", "Trump Announces New Visa Rules"),
    ("GAP", "The Gap, Inc.", "Nvidia shares gap higher"), ("SNOW", "Snowflake Inc.", "Snow storm hits Northeast"),
    ("A", "Agilent Technologies, Inc.", "Is Tesla a buy?"), ("BAC", "Bank of America Corporation", "Bank stocks are losing"),
    ("ARM", "Arm Holdings plc", "PDD Holdings beats estimates"), ("AMAT", "Applied Materials, Inc.", "Applied Digital jumps"),
    ("USB", "U.S. Bancorp", "How U.S. Investors Can Buy"), ("XYZ", "Block, Inc.", "Judge moves to block merger"),
    ("AXP", "American Express Company", "Here's where Americans spent the most"),
    ("SO", "The Southern Company", "Norfolk Southern Has Paid Dividends Since 1982"),
    ("NVDA", "NVIDIA Corporation", ""), ("NVDA", None, "Tesla rises"),
]


@pytest.mark.parametrize("ticker, company, text", NAMED)
def test_real_mentions_link(ticker, company, text):
    assert find_company(ticker, company, text) is not None
    assert compute_ticker_relevance(ticker, company, text, None, [], False)[0] >= 0.7
    assert compute_ticker_relevance(ticker, company, "Market wrap", text, [], False) == (0.7, "SUMMARY")


@pytest.mark.parametrize("ticker, company, text", NOT_NAMED)
def test_ordinary_words_do_not_link(ticker, company, text):
    assert find_company(ticker, company, text) is None
    assert compute_ticker_relevance(ticker, company, text, None, [], False) == (0.0, "")
    # What the provider returned for the ticker keeps its low score.
    assert compute_ticker_relevance(ticker, company, text, None, [ticker], True) == (0.5, "API_RELATED")


@pytest.mark.parametrize("ticker, company, text, score", [
    ("MS", "Morgan Stanley", "Morgan Stanley Raises Its Spotify Target to $750", 0.6),
    ("UBS", "UBS Group AG", "UBS Adjusts Amgen Price Target to $550 From $530", 0.6),
    ("JPM", "JPMorgan Chase & Co.", "Airbnb Shares Rise After JPMorgan Upgrade", 0.6),
    ("MS", "Morgan Stanley", "Morgan Stanley Raises Dividend 10%", 1.0),
    ("JPM", "JPMorgan Chase & Co.", "Analyst raises price target on JPMorgan", 1.0),
])
def test_a_bank_that_only_rates_another_company_is_a_third_party(ticker, company, text, score):
    assert compute_ticker_relevance(ticker, company, text, None, [], False)[0] == score
