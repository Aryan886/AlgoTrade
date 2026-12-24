import os
import sys
import unittest
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from streaming.candles import Candle
from streaming.quotes import StreamQuoteSource
from streaming.session import TickerSession

SPOT_KEY = "NSE:NIFTY 50"
SPOT_TOKEN = 256265
CE_KEY, CE_TOKEN = "NFO:NIFTY26DEC25000CE", 1001
PE_KEY, PE_TOKEN = "NFO:NIFTY26DEC25000PE", 1002
CE2_KEY, CE2_TOKEN = "NFO:NIFTY26DEC25050CE", 1003


class FakeTicker:
    """
    Stands in for kiteconnect.KiteTicker: same callback attributes and
    subscription calls. Tests fire the callbacks the way the real ticker does,
    passing itself as the first argument.
    """
    MODE_FULL = "full"

    def __init__(self):
        self.on_ticks = self.on_connect = self.on_close = self.on_error = None
        self.on_reconnect = self.on_noreconnect = None
        self.calls = []

    def connect(self, threaded=False):
        self.calls.append(("connect", threaded))

    def close(self, code=None, reason=None):
        self.calls.append(("close",))

    def subscribe(self, tokens):
        self.calls.append(("subscribe", sorted(tokens)))

    def unsubscribe(self, tokens):
        self.calls.append(("unsubscribe", sorted(tokens)))

    def set_mode(self, mode, tokens):
        self.calls.append(("set_mode", mode, sorted(tokens)))

    # What the network does
    def connected(self):
        self.on_connect(self, {})

    def dropped(self):
        self.on_close(self, 1006, "connection lost")

    def ticks(self, ticks):
        self.on_ticks(self, ticks)


def spot_tick(mm, ss, price):
    return {"tradable": False, "mode": "full", "instrument_token": SPOT_TOKEN,
            "last_price": price, "exchange_timestamp": datetime(2026, 12, 24, 10, mm, ss)}


class Harness:
    def __init__(self, on_candle=None):
        self.ticker = FakeTicker()
        self.rest_calls = []
        self.quotes = StreamQuoteSource(self._rest, clock=lambda: 0.0)
        self.candles = []
        self.session = TickerSession(
            self.ticker, self.quotes, spot_key=SPOT_KEY, spot_token=SPOT_TOKEN,
            on_candle=on_candle or self.candles.append,
        )

    def _rest(self, keys):
        self.rest_calls.append(list(keys))
        return {}


class TickerSessionTest(unittest.TestCase):
    def test_on_connect_subscribes_the_spot_and_the_window_in_full_mode(self):
        h = Harness()
        h.session.set_window({CE_TOKEN: CE_KEY, PE_TOKEN: PE_KEY})
        h.session.start()
        self.assertEqual(h.ticker.calls, [("connect", True)])

        h.ticker.connected()

        tokens = sorted([SPOT_TOKEN, CE_TOKEN, PE_TOKEN])
        self.assertEqual(h.ticker.calls[1:], [("subscribe", tokens), ("set_mode", "full", tokens)])
        self.assertTrue(h.session.is_connected)

    def test_ticks_update_quotes_and_closed_spot_candles_are_handed_on(self):
        h = Harness()   # no set_window: the spot alone is streamed
        h.ticker.connected()
        h.ticker.ticks([spot_tick(0, 5, 25000.0), spot_tick(0, 40, 25012.5)])
        h.ticker.ticks([spot_tick(1, 0, 25008.0)])

        self.assertEqual(h.quotes.get_spot_price(), 25008.0)
        self.assertEqual(h.rest_calls, [])
        self.assertEqual(h.candles, [Candle(datetime(2026, 12, 24, 10, 0), 25000.0, 25012.5, 25000.0, 25012.5, 0)])

        h.session.close_due(datetime(2026, 12, 24, 10, 2, 3))
        self.assertEqual([c.timestamp for c in h.candles],
                         [datetime(2026, 12, 24, 10, 0), datetime(2026, 12, 24, 10, 1)])

    def test_a_failing_candle_handler_does_not_break_the_tick_callback(self):
        def broken(candle):
            raise RuntimeError("database is locked")

        h = Harness(on_candle=broken)
        h.ticker.connected()
        h.ticker.ticks([spot_tick(0, 5, 25000.0)])
        h.ticker.ticks([spot_tick(1, 0, 25008.0)])   # closes 10:00; handler raises

        self.assertEqual(h.quotes.get_spot_price(), 25008.0)
        self.assertEqual(h.session.candle_errors, 1)

    def test_moving_the_window_while_connected_sends_only_the_difference(self):
        h = Harness()
        h.session.set_window({CE_TOKEN: CE_KEY, PE_TOKEN: PE_KEY})
        h.ticker.connected()
        h.ticker.calls.clear()

        h.session.set_window({PE_TOKEN: PE_KEY, CE2_TOKEN: CE2_KEY})

        self.assertEqual(h.ticker.calls, [
            ("subscribe", [CE2_TOKEN]),
            ("set_mode", "full", [CE2_TOKEN]),
            ("unsubscribe", [CE_TOKEN]),
        ])

    def test_an_unchanged_window_sends_nothing(self):
        h = Harness()
        h.session.set_window({CE_TOKEN: CE_KEY})
        h.ticker.connected()
        h.ticker.calls.clear()

        h.session.set_window({CE_TOKEN: CE_KEY})

        self.assertEqual(h.ticker.calls, [])

    def test_a_window_moved_while_disconnected_is_applied_on_reconnect(self):
        h = Harness()
        h.session.set_window({CE_TOKEN: CE_KEY})
        h.ticker.connected()
        h.ticker.dropped()
        self.assertFalse(h.session.is_connected)
        h.ticker.calls.clear()

        h.session.set_window({PE_TOKEN: PE_KEY})
        self.assertEqual(h.ticker.calls, [])   # a closed socket is never written to

        h.ticker.on_reconnect(h.ticker, 1)
        h.ticker.connected()
        tokens = sorted([SPOT_TOKEN, PE_TOKEN])
        self.assertEqual(h.ticker.calls, [("subscribe", tokens), ("set_mode", "full", tokens)])
        self.assertEqual(h.session.reconnects, 1)

    def test_a_subscribe_that_fails_mid_send_is_retried_by_the_next_connect(self):
        h = Harness()
        h.ticker.connected()

        def socket_gone(tokens):
            raise ConnectionError("socket closed")
        h.ticker.subscribe = socket_gone
        h.session.set_window({CE_TOKEN: CE_KEY})   # must not raise into the caller
        self.assertFalse(h.session.is_connected)

        del h.ticker.subscribe   # back to the recording fake
        h.ticker.calls.clear()
        h.ticker.connected()
        tokens = sorted([SPOT_TOKEN, CE_TOKEN])
        self.assertEqual(h.ticker.calls, [("subscribe", tokens), ("set_mode", "full", tokens)])

    def test_running_out_of_reconnect_attempts_is_reported(self):
        h = Harness()
        h.ticker.connected()
        h.ticker.dropped()
        h.ticker.on_noreconnect(h.ticker)

        self.assertTrue(h.session.gave_up)
        self.assertFalse(h.session.is_connected)

    def test_stop_closes_the_connection(self):
        h = Harness()
        h.ticker.connected()
        h.session.stop()
        self.assertEqual(h.ticker.calls[-1], ("close",))


if __name__ == "__main__":
    unittest.main()
