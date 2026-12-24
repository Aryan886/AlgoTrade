import os
import sys
import unittest
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from streaming.candles import Candle, CandleBuilder


def tick(hh, mm, ss, price, volume_traded=None):
    """A KiteTicker full-mode tick, reduced to the fields candles use."""
    t = {"instrument_token": 256265, "last_price": price,
         "exchange_timestamp": datetime(2026, 12, 24, hh, mm, ss)}
    if volume_traded is not None:
        t["volume_traded"] = volume_traded
    return t


class CandleBuilderTest(unittest.TestCase):
    def test_first_tick_of_next_minute_closes_the_candle(self):
        builder = CandleBuilder()

        self.assertEqual(builder.add_tick(tick(9, 15, 1, 100.0)), [])
        self.assertEqual(builder.add_tick(tick(9, 15, 20, 103.5)), [])
        self.assertEqual(builder.add_tick(tick(9, 15, 40, 99.0)), [])
        self.assertEqual(builder.add_tick(tick(9, 15, 59, 101.0)), [])
        closed = builder.add_tick(tick(9, 16, 2, 102.0))

        self.assertEqual(closed, [Candle(datetime(2026, 12, 24, 9, 15), 100.0, 103.5, 99.0, 101.0, 0)])

    def test_volume_is_the_rise_in_cumulative_day_volume_within_the_minute(self):
        # volume_traded is the day total so far. The first tick only sets the
        # baseline: what traded before we connected belongs to no candle.
        builder = CandleBuilder()
        builder.add_tick(tick(9, 15, 1, 100.0, volume_traded=1000))
        builder.add_tick(tick(9, 15, 30, 100.5, volume_traded=1200))
        builder.add_tick(tick(9, 15, 59, 101.0, volume_traded=1500))
        first = builder.add_tick(tick(9, 16, 5, 101.5, volume_traded=1600))
        builder.add_tick(tick(9, 16, 50, 101.0, volume_traded=1750))
        second = builder.add_tick(tick(9, 17, 0, 101.0, volume_traded=1750))

        self.assertEqual([c.volume for c in first], [500])
        self.assertEqual([c.volume for c in second], [250])

    def test_a_drop_in_cumulative_volume_resets_the_baseline_instead_of_going_negative(self):
        builder = CandleBuilder()
        builder.add_tick(tick(9, 15, 1, 100.0, volume_traded=5000))
        builder.add_tick(tick(9, 15, 10, 100.0, volume_traded=5100))
        builder.add_tick(tick(9, 15, 20, 100.0, volume_traded=40))   # counter restarted
        builder.add_tick(tick(9, 15, 30, 100.0, volume_traded=90))
        closed = builder.add_tick(tick(9, 16, 0, 100.0, volume_traded=90))

        self.assertEqual([c.volume for c in closed], [150])

    def test_a_tick_for_an_already_closed_minute_is_dropped_and_counted(self):
        builder = CandleBuilder()
        builder.add_tick(tick(9, 15, 10, 100.0, volume_traded=100))
        builder.add_tick(tick(9, 16, 0, 101.0, volume_traded=110))
        late = builder.add_tick(tick(9, 15, 58, 500.0, volume_traded=105))
        closed = builder.add_tick(tick(9, 17, 0, 102.0, volume_traded=130))

        self.assertEqual(late, [])
        self.assertEqual(builder.late_ticks, 1)
        self.assertEqual(closed, [Candle(datetime(2026, 12, 24, 9, 16), 101.0, 101.0, 101.0, 101.0, 10)])

    def test_out_of_order_ticks_within_a_minute_open_and_close_by_timestamp(self):
        builder = CandleBuilder()
        builder.add_tick(tick(9, 15, 5, 100.0))
        builder.add_tick(tick(9, 15, 50, 104.0))
        builder.add_tick(tick(9, 15, 30, 98.0))   # arrives after the :50 tick
        builder.add_tick(tick(9, 15, 2, 99.0))    # earliest, arrives last
        closed = builder.add_tick(tick(9, 16, 0, 101.0))

        self.assertEqual(closed, [Candle(datetime(2026, 12, 24, 9, 15), 99.0, 104.0, 98.0, 104.0, 0)])

    def test_close_due_closes_a_finished_minute_that_no_later_tick_has_closed(self):
        builder = CandleBuilder()
        builder.add_tick(tick(9, 15, 10, 100.0))

        self.assertEqual(builder.close_due(datetime(2026, 12, 24, 9, 15, 59)), [])
        closed = builder.close_due(datetime(2026, 12, 24, 9, 16, 3))
        self.assertEqual(closed, [Candle(datetime(2026, 12, 24, 9, 15), 100.0, 100.0, 100.0, 100.0, 0)])
        self.assertEqual(builder.close_due(datetime(2026, 12, 24, 9, 17, 3)), [])

        # The minute is closed for good: a straggler cannot reopen it.
        self.assertEqual(builder.add_tick(tick(9, 15, 59, 90.0)), [])
        self.assertEqual(builder.late_ticks, 1)
        self.assertEqual(builder.close_due(datetime(2026, 12, 24, 9, 18, 0)), [])

    def test_a_tick_without_an_exchange_timestamp_is_dropped_and_counted(self):
        builder = CandleBuilder()
        untimed = {"instrument_token": 256265, "last_price": 100.0, "exchange_timestamp": None}

        self.assertEqual(builder.add_tick(untimed), [])
        self.assertEqual(builder.add_tick({"instrument_token": 256265, "last_price": 100.0}), [])
        self.assertEqual(builder.untimed_ticks, 2)
        self.assertEqual(builder.close_due(datetime(2026, 12, 24, 9, 20)), [])


if __name__ == "__main__":
    unittest.main()
