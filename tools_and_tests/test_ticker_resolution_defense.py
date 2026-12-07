import pytest
import os
import sys
import asyncio

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from al_sangmoo.domain.quant.ticker_resolver import (
    resolve_ticker,
    search_ticker_suggestions,
    get_known_tickers,
    _get_cached_price
)
from al_sangmoo.interfaces.api.routers.charts import get_chart_data


def test_ter_resolution():
    """TER must resolve to TER, not AMAT (Applied Materials substring collision)."""
    assert resolve_ticker("TER") == "TER"


def test_other_candidate_ticker_resolutions():
    """Verify other candidate tickers with substring collisions resolve to themselves."""
    problematic = ["BA", "DE", "INTU", "PH", "SO", "T", "C", "EA", "GS", "MS", "ON", "PM", "ROST"]
    for sym in problematic:
        assert resolve_ticker(sym) == sym, f"Failed for {sym}: got {resolve_ticker(sym)}"


def test_alias_and_company_name_resolutions():
    """Verify company names and Korean aliases still resolve accurately."""
    assert resolve_ticker("애플") == "AAPL"
    assert resolve_ticker("Apple") == "AAPL"
    assert resolve_ticker("삼전") == "005930.KS"
    assert resolve_ticker("005930") == "005930.KS"
    assert resolve_ticker("Applied Materials") == "AMAT"
    assert resolve_ticker("Applied") == "AMAT"
    assert resolve_ticker("NVDA") == "NVDA"


def test_search_suggestions_prioritizes_real_company_over_fake_ticker():
    """Verify autocomplete prioritizes actual company matches over 1-5 letter synthetic tickers."""
    sugs_apple = search_ticker_suggestions("Apple")
    assert len(sugs_apple) > 0
    assert sugs_apple[0]["ticker"] == "AAPL", f"Expected AAPL, got {sugs_apple[0]['ticker']}"

    sugs_tesla = search_ticker_suggestions("Tesla")
    assert len(sugs_tesla) > 0
    assert sugs_tesla[0]["ticker"] == "TSLA", f"Expected TSLA, got {sugs_tesla[0]['ticker']}"

    sugs_intel = search_ticker_suggestions("Intel")
    assert len(sugs_intel) > 0
    assert sugs_intel[0]["ticker"] == "INTC", f"Expected INTC, got {sugs_intel[0]['ticker']}"

    sugs_ter = search_ticker_suggestions("TER")
    assert len(sugs_ter) > 0
    assert sugs_ter[0]["ticker"] == "TER", f"Expected TER, got {sugs_ter[0]['ticker']}"


def test_cached_price_lookup_and_known_tickers():
    """Verify that cached price reading uses SSOT CHARTS_DIR and populates known tickers."""
    known = get_known_tickers()
    assert "TER" in known
    assert "AAPL" in known
    assert "NVDA" in known

    price_ter = _get_cached_price("TER")
    assert price_ter > 0, f"Expected positive price for TER, got {price_ter}"

    price_aapl = _get_cached_price("AAPL")
    assert price_aapl > 0, f"Expected positive price for AAPL, got {price_aapl}"


def test_get_chart_data_ter():
    """Calling get_chart_data('TER') must return TER chart data, not AMAT."""
    res = asyncio.run(get_chart_data("TER"))
    assert res is not None
    assert res.get("ticker") == "TER"
    assert len(res.get("candles", [])) > 0
