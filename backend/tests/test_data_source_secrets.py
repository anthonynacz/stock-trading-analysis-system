"""No provider key may reach a log record, an exception message or a stored error text.

Every request goes through a fake httpx transport that records what was sent and fails the way real requests
fail. The keys below are test values.
"""
from __future__ import annotations

import logging

import httpx
import pytest

from config import settings
from utils.data_sources import DataSourceClient, DataSourceError, mask_secrets

FMP_KEY = "fmpTESTkey0123456789"
FINNHUB_KEY = "finnhubTESTkey9876543210"
NEWSAPI_KEY = "newsapiTESTkey5555555555"
KEYS = (FMP_KEY, FINNHUB_KEY, NEWSAPI_KEY)


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setattr(settings, "FMP_API_KEY", FMP_KEY)
    monkeypatch.setattr(settings, "FINNHUB_API_KEY", FINNHUB_KEY)
    monkeypatch.setattr(settings, "NEWSAPI_KEY", NEWSAPI_KEY)
    monkeypatch.setattr(DataSourceClient, "_fmp_query_only", set())


def make_client(handler) -> tuple[DataSourceClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = DataSourceClient()
    client._http.close()
    client._http = httpx.Client(transport=httpx.MockTransport(record))
    client._wait_for_rate_limit = lambda source: None
    return client, seen


def everything_logged(caplog) -> str:
    """Each record as a handler would print it: message, arguments and the formatted traceback."""
    fmt = logging.Formatter("%(name)s %(levelname)s %(message)s")
    return "\n".join(fmt.format(r) + " " + repr(r.args) for r in caplog.records)


def assert_no_key(text: str) -> None:
    for key in KEYS:
        assert key not in text


def status(code: int):
    return lambda request: httpx.Response(code, json={"Error Message": "nope"})


def connect_error(request: httpx.Request):
    # What httpx raises on a network failure; some errors quote the URL they were sent to.
    raise httpx.ConnectError(f"All connection attempts failed for url '{request.url}'", request=request)


# ---------------------------------------------------------------- where the key travels

def test_fmp_key_is_sent_in_the_header_not_the_url(keys):
    client, seen = make_client(lambda r: httpx.Response(200, json=[{"symbol": "AAPL"}]))
    paths = [
        ("/api/v3/income-statement/AAPL", {"period": "quarter", "limit": 5}),
        ("/api/v3/grade/AAPL", None),
        ("/api/v3/stock_news", {"tickers": "AAPL", "limit": 20}),
        ("/api/v3/historical/earning_calendar/AAPL", None),
        ("/api/v4/insider-trading", {"symbol": "AAPL", "limit": 50}),
        ("/api/v3/stock/actives", None),
        ("/api/v3/stock/gainers", None),
        ("/api/v3/stock/losers", None),
    ]
    for path, params in paths:
        assert client._fmp_get(path, params) == [{"symbol": "AAPL"}]
    assert len(seen) == len(paths)
    for request in seen:
        assert request.headers["apikey"] == FMP_KEY
        assert FMP_KEY not in str(request.url) and "apikey" not in str(request.url)


def test_fmp_get_does_not_change_the_callers_params(keys):
    client, _ = make_client(lambda r: httpx.Response(200, json=[]))
    params = {"tickers": "AAPL"}
    client._fmp_get("/api/v3/stock_news", params)
    assert params == {"tickers": "AAPL"}


def test_finnhub_and_newsapi_keys_are_sent_in_headers(keys):
    client, seen = make_client(lambda r: httpx.Response(200, json={"articles": []}))
    client._finnhub_get("/api/v1/company-news", {"symbol": "AAPL", "from": "2026-12-15", "to": "2026-12-18"})
    client._newsapi_get("/v2/everything", {"q": "AAPL"})
    finnhub, newsapi = seen
    assert finnhub.headers["X-Finnhub-Token"] == FINNHUB_KEY and "token" not in str(finnhub.url)
    assert newsapi.headers["X-Api-Key"] == NEWSAPI_KEY and "apiKey" not in str(newsapi.url)
    for request in seen:
        assert_no_key(str(request.url))


def test_fmp_falls_back_to_the_query_parameter_when_the_header_is_refused(keys, caplog):
    """An endpoint that only reads the query parameter still works, once per API version, and stays masked."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("apikey") == FMP_KEY:
            return httpx.Response(200, json=[{"ok": True}])
        return httpx.Response(401, json={"Error Message": "Invalid API KEY."})

    client, seen = make_client(handler)
    with caplog.at_level(logging.DEBUG):
        assert client._fmp_get("/api/v4/insider-trading", {"symbol": "AAPL"}) == [{"ok": True}]
        assert client._fmp_get("/api/v4/insider-trading", {"symbol": "MSFT"}) == [{"ok": True}]
    assert len(seen) == 3                       # header, query, then query directly
    assert "/api/v4" in DataSourceClient._fmp_query_only
    assert "did not accept the key in a header" in caplog.text
    assert_no_key(everything_logged(caplog))

    # ... and a failure on the query-parameter path is still key-free.
    client2, _ = make_client(status(500))
    with caplog.at_level(logging.DEBUG), pytest.raises(DataSourceError) as err:
        client2._fmp_get("/api/v4/insider-trading", {"symbol": "AAPL"})
    assert_no_key(str(err.value))
    assert_no_key(everything_logged(caplog))


def test_an_invalid_fmp_key_fails_without_switching_to_the_query_parameter(keys):
    client, seen = make_client(status(401))
    with pytest.raises(DataSourceError) as err:
        client._fmp_get("/api/v3/grade/AAPL")
    assert str(err.value) == "FMP /api/v3/grade/AAPL: HTTP 401"
    assert len(seen) == 2 and DataSourceClient._fmp_query_only == set()


# ---------------------------------------------------------------- errors: exception text

@pytest.mark.parametrize("handler", [status(401), status(403), status(429), status(500), connect_error])
def test_helper_errors_never_carry_a_key(keys, handler):
    client, _ = make_client(handler)
    calls = [
        lambda: client._fmp_get("/api/v3/stock_news", {"tickers": "AAPL"}),
        lambda: client._finnhub_get("/api/v1/news", {"category": "general"}),
        lambda: client._newsapi_get("/v2/everything", {"q": "AAPL"}),
    ]
    for call in calls:
        with pytest.raises(DataSourceError) as err:
            call()
        exc = err.value
        assert_no_key(str(exc))
        # An httpx error (whose text can hold the URL) is never chained into the traceback.
        assert exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__)


def test_query_fallback_network_error_is_masked(keys):
    """The one request whose URL holds the key: httpx's error text would quote it."""
    DataSourceClient._fmp_query_only.add("/api/v3")
    client, seen = make_client(connect_error)
    with pytest.raises(DataSourceError) as err:
        client._fmp_get("/api/v3/stock_news", {"tickers": "AAPL"})
    assert FMP_KEY in str(seen[0].url)          # the fake really saw the key in the URL
    assert_no_key(str(err.value))
    assert "apikey=***" in str(err.value)


# ---------------------------------------------------------------- errors: log records and returned values

@pytest.mark.parametrize("handler", [status(401), status(500), connect_error])
@pytest.mark.parametrize("query_only", [False, True])
def test_public_methods_log_and_return_no_key(keys, caplog, handler, query_only):
    if query_only:
        DataSourceClient._fmp_query_only.update({"/api/v3", "/api/v4"})
    client, seen = make_client(handler)
    with caplog.at_level(logging.DEBUG):
        returned = [
            client._get_ratings_fmp("AAPL"),
            client._get_ratings_finnhub("AAPL"),
            client._get_news_finnhub("AAPL", 5),
            client._get_news_finnhub(None, 5),
            client._get_news_fmp("AAPL", 5),
            client._get_news_newsapi("AAPL", 5),
            client._get_earnings_fmp(["AAPL"]),
            client._get_insider_trades_fmp("AAPL"),
            client._get_insider_trades_finnhub("AAPL"),
            client._get_fmp_market_list("/api/v3/stock/actives"),
            client.get_income_statement_quarterly("AAPL"),
        ]
    assert seen, "the fake transport was never reached"
    assert all(r == [] for r in returned)
    assert any(r.exc_info for r in caplog.records), "expected logger.exception records"
    assert_no_key(everything_logged(caplog))
    assert_no_key(caplog.text)
    assert_no_key(repr(returned))


def test_httpx_request_lines_stay_out_of_the_log(keys, caplog):
    """httpx logs 'HTTP Request: GET <full url>' at INFO; main.py's root logger is at INFO."""
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING
    DataSourceClient._fmp_query_only.add("/api/v3")
    client, _ = make_client(lambda r: httpx.Response(200, json=[]))
    with caplog.at_level(logging.INFO):
        client._fmp_get("/api/v3/stock_news", {"tickers": "AAPL"})
    assert_no_key(everything_logged(caplog))


# ---------------------------------------------------------------- stored error text

def test_mask_secrets(keys):
    text = (f"Client error '401 Unauthorized' for url 'https://financialmodelingprep.com/api/v3/grade/AAPL"
            f"?apikey={FMP_KEY}' and https://finnhub.io/api/v1/news?category=general&token={FINNHUB_KEY}"
            f" and bare {NEWSAPI_KEY} and apiKey=someOtherValue123&q=1")
    masked = mask_secrets(text)
    assert_no_key(masked)
    assert "someOtherValue123" not in masked
    assert "category=general" in masked and "q=1" in masked and "/api/v3/grade/AAPL" in masked
    assert mask_secrets(ValueError("plain")) == "plain"


@pytest.mark.asyncio
async def test_pipeline_run_log_error_is_masked(keys, monkeypatch):
    """A phase that dies with a key-bearing exception stores a masked error_message in pipeline_run_log."""
    from unittest.mock import AsyncMock, MagicMock

    from services import run_log, scheduler

    finished: dict = {}

    async def record_run_finish(run_id, *, status, error_message=None, **_):
        finished.update(status=status, error_message=error_message)

    session = MagicMock()
    session.execute = AsyncMock(side_effect=httpx.HTTPStatusError(
        f"Client error '401 Unauthorized' for url 'https://financialmodelingprep.com/api/v3/grade/AAPL?apikey={FMP_KEY}'",
        request=httpx.Request("GET", "https://financialmodelingprep.com/"), response=httpx.Response(401)))
    session.rollback = AsyncMock()
    session.close = AsyncMock()
    monkeypatch.setattr(scheduler, "async_session", lambda: session)
    monkeypatch.setattr(run_log, "record_run_start", AsyncMock(return_value=1))
    monkeypatch.setattr(run_log, "record_run_finish", record_run_finish)
    monkeypatch.setattr(scheduler, "DataSourceClient", MagicMock())

    await scheduler.run_pipeline_phase("ratings")

    assert finished["status"] == run_log.STATUS_FAILED
    assert "HTTPStatusError" in finished["error_message"] and "apikey=***" in finished["error_message"]
    assert_no_key(finished["error_message"])
