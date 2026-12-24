import os
import sys
import unittest
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from streaming.quotes import StreamQuoteSource

SPOT_KEY = "NSE:NIFTY 50"
SPOT_TOKEN = 256265
CE_KEY = "NFO:NIFTY26DEC25000CE"
CE_TOKEN = 1001
PE_KEY = "NFO:NIFTY26DEC25000PE"
PE_TOKEN = 1002


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeRest:
    """Stands in for live_quotes.get_quotes(kite, keys); records each request."""

    def __init__(self, quotes=None, error=None):
        self.quotes = quotes or {}
        self.error = error
        self.calls = []

    def __call__(self, keys):
        self.calls.append(list(keys))
        if self.error:
            raise self.error
        return {key: self.quotes[key] for key in keys if key in self.quotes}


def option_tick(token, price, oi=None):
    """A KiteTicker full-mode option tick."""
    return {
        "tradable": True, "mode": "full", "instrument_token": token,
        "last_price": price, "last_traded_quantity": 75, "average_traded_price": 151.25,
        "volume_traded": 120000, "total_buy_quantity": 9000, "total_sell_quantity": 8000,
        "ohlc": {"open": 140.0, "high": 160.0, "low": 135.0, "close": 145.0},
        "change": 4.1, "last_trade_time": datetime(2026, 12, 24, 10, 0, 1),
        "oi": oi, "oi_day_high": 2100000, "oi_day_low": 1500000,
        "exchange_timestamp": datetime(2026, 12, 24, 10, 0, 2),
        "depth": {"buy": [{"quantity": 75, "price": 150.9, "orders": 1}],
                  "sell": [{"quantity": 150, "price": 151.1, "orders": 2}]},
    }


def source(rest=None, clock=None):
    quotes = StreamQuoteSource(rest or FakeRest(), clock=clock or FakeClock())
    quotes.track({SPOT_TOKEN: SPOT_KEY, CE_TOKEN: CE_KEY, PE_TOKEN: PE_KEY})
    return quotes


class StreamQuoteSourceTest(unittest.TestCase):
    def test_a_fresh_tick_is_served_in_the_shape_of_a_rest_quote_without_calling_rest(self):
        rest = FakeRest()
        quotes = source(rest)
        quotes.update([option_tick(CE_TOKEN, 151.0, oi=1800000)])

        got = quotes.get_quotes([CE_KEY])

        self.assertEqual(rest.calls, [])
        self.assertEqual(got, {CE_KEY: {
            "instrument_token": CE_TOKEN,
            "timestamp": datetime(2026, 12, 24, 10, 0, 2),
            "last_trade_time": datetime(2026, 12, 24, 10, 0, 1),
            "last_price": 151.0,
            "last_quantity": 75,
            "buy_quantity": 9000,
            "sell_quantity": 8000,
            "volume": 120000,
            "average_price": 151.25,
            "oi": 1800000,
            "oi_day_high": 2100000,
            "oi_day_low": 1500000,
            "ohlc": {"open": 140.0, "high": 160.0, "low": 135.0, "close": 145.0},
            "depth": {"buy": [{"quantity": 75, "price": 150.9, "orders": 1}],
                      "sell": [{"quantity": 150, "price": 151.1, "orders": 2}]},
        }})

    def test_missing_and_stale_keys_are_asked_of_rest_and_fresh_ones_are_not(self):
        clock = FakeClock()
        rest = FakeRest({PE_KEY: {"last_price": 88.0}, CE_KEY: {"last_price": 150.0}})
        quotes = source(rest, clock)
        quotes.update([option_tick(CE_TOKEN, 151.0)])

        clock.now += 5.0   # exactly the limit: still fresh
        got = quotes.get_quotes([CE_KEY, PE_KEY])
        self.assertEqual(rest.calls, [[PE_KEY]])
        self.assertEqual(got[CE_KEY]["last_price"], 151.0)
        self.assertEqual(got[PE_KEY], {"last_price": 88.0})

        clock.now += 0.1   # now older than 5s
        got = quotes.get_quotes([CE_KEY])
        self.assertEqual(rest.calls[-1], [CE_KEY])
        self.assertEqual(got, {CE_KEY: {"last_price": 150.0}})

    def test_a_key_neither_streamed_nor_returned_by_rest_is_absent(self):
        quotes = source(FakeRest())
        self.assertEqual(quotes.get_quotes([CE_KEY]), {})

    def test_a_failing_rest_fallback_still_returns_the_fresh_stream_quotes(self):
        rest = FakeRest(error=RuntimeError("Too many requests"))
        quotes = source(rest)
        quotes.update([option_tick(CE_TOKEN, 151.0)])

        got = quotes.get_quotes([CE_KEY, PE_KEY])

        self.assertEqual(list(got), [CE_KEY])
        self.assertEqual(rest.calls, [[PE_KEY]])

    def test_spot_price_comes_from_the_stream_then_rest_then_none(self):
        clock = FakeClock()
        rest = FakeRest({SPOT_KEY: {"last_price": 25005.5}})
        quotes = source(rest, clock)
        quotes.update([{"tradable": False, "mode": "full", "instrument_token": SPOT_TOKEN,
                        "last_price": 25010.25, "exchange_timestamp": datetime(2026, 12, 24, 10, 0)}])

        self.assertEqual(quotes.get_spot_price(), 25010.25)
        self.assertEqual(rest.calls, [])

        clock.now += 6
        self.assertEqual(quotes.get_spot_price(), 25005.5)

        rest.quotes = {}
        self.assertIsNone(quotes.get_spot_price())
        rest.quotes = {SPOT_KEY: {"last_price": None}}
        self.assertIsNone(quotes.get_spot_price())

    def test_changing_a_returned_quote_does_not_change_the_next_answer(self):
        quotes = source()
        quotes.update([option_tick(CE_TOKEN, 151.0)])

        first = quotes.get_quotes([CE_KEY])[CE_KEY]
        first["last_price"] = 0.0
        first["depth"]["buy"].clear()

        again = quotes.get_quotes([CE_KEY])[CE_KEY]
        self.assertEqual(again["last_price"], 151.0)
        self.assertEqual(len(again["depth"]["buy"]), 1)

    def test_ticks_for_untracked_instruments_are_ignored(self):
        rest = FakeRest()
        quotes = source(rest)
        quotes.update([option_tick(9999, 10.0)])
        quotes.track({9999: "NFO:OTHER"})

        self.assertEqual(quotes.get_quotes(["NFO:OTHER"]), {})
        self.assertEqual(rest.calls, [["NFO:OTHER"]])


if __name__ == "__main__":
    unittest.main()
