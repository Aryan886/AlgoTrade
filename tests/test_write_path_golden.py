"""Write-path output must match the frozen loop-based output (issue 13).

Goldens and inputs live in tests/fixtures/issue13 and were produced by
generate_golden.py from the implementation before vectorisation.
"""
import os
import sqlite3
import sys
import tempfile
import unittest

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(ROOT)
sys.path.append(os.path.join(ROOT, "tests", "fixtures", "issue13"))

from core.indicators import nifty_skipping_high, nifty_skipping_low  # noqa: E402
from utils.db_func import (  # noqa: E402
    store_equity_data,
    store_equity_sma_from_df,
    store_market_data,
    store_sma_from_df,
    store_vix_data_bulk,
)
from utils.db_setup import create_tables  # noqa: E402
from golden_io import dump_table as _dump, fixture_path, read_csv, write_csv  # noqa: E402


def _read(name, parse_index=False):
    return read_csv(fixture_path(name), parse_index=parse_index)


def _roundtrip(df):
    """Pass output through the same CSV encoding the goldens use."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "out.csv")
        write_csv(df, path)
        return read_csv(path)


class _TempDbTestCase(unittest.TestCase):
    """Gives each test a fresh database with the full schema at self.db."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "test.db")
        create_tables(self.db)

    def tearDown(self):
        self._tmp.cleanup()


class WritePathGoldenTests(_TempDbTestCase):
    def setUp(self):
        super().setUp()
        self.nifty = _read("input_nifty_5m.csv", parse_index=True)
        self.infy = _read("input_infy_5m.csv", parse_index=True)

    def assertMatchesGolden(self, df, golden_name):
        pd.testing.assert_frame_equal(_roundtrip(df), _read(golden_name), check_exact=True)

    def test_skipping_levels_match_golden_without_seed(self):
        out = nifty_skipping_low(self.nifty[["high", "low", "close"]], filter_pct=0.0005)
        out = nifty_skipping_high(out, filter_pct=0.0005)
        self.assertMatchesGolden(out[["sma_5_high", "SL", "sma_5_low", "SH"]], "golden_skipping_plain.csv")

    def test_skipping_levels_match_golden_with_seed(self):
        out = nifty_skipping_low(self.nifty[["high", "low", "close"]], filter_pct=0.0, initial_sl=20000.0)
        out = nifty_skipping_high(out, filter_pct=0.0, initial_sh=30000.0)
        self.assertMatchesGolden(out[["sma_5_high", "SL", "sma_5_low", "SH"]], "golden_skipping_seeded.csv")

    def test_skipping_low_trigger_over_missing_lows_resets_level_to_missing(self):
        # Close beats the 5-bar high mean on every bar, so every bar triggers.
        # Bars 1-7 have no lows, so bar 7's 7-bar window is empty: SL goes missing
        # (it does not keep bar 6's value), then bar 8 recovers.
        index = pd.date_range("2026-03-10 09:15:00", periods=9, freq="5min")
        df = pd.DataFrame(
            {
                "high": [10.0] * 9,
                "low": [5.0] + [float("nan")] * 7 + [6.0],
                "close": [11.0] * 9,
            },
            index=index,
        )
        out = nifty_skipping_low(df, filter_pct=0.0, initial_sl=1.0)
        self.assertEqual(out["SL"].tolist()[:7], [5.0] * 7)
        self.assertTrue(pd.isna(out["SL"].iloc[7]))
        self.assertEqual(out["SL"].iloc[8], 6.0)

    def test_skipping_high_holds_missing_level_until_next_trigger(self):
        # Bar 0 triggers over a missing high, bars 1-2 do not trigger and hold it.
        index = pd.date_range("2026-03-10 09:15:00", periods=4, freq="5min")
        df = pd.DataFrame(
            {
                "high": [float("nan"), 12.0, 12.0, 13.0],
                "low": [10.0, 10.0, 10.0, 10.0],
                "close": [9.0, 11.0, 11.0, 9.0],
            },
            index=index,
        )
        out = nifty_skipping_high(df, filter_pct=0.0, initial_sh=50.0)
        self.assertTrue(out["SH"].iloc[:3].isna().all())
        self.assertEqual(out["SH"].iloc[3], 13.0)

    def test_store_market_data_matches_golden(self):
        mixed = self.nifty.rename(columns={"open": "Open", "ao_value": "AO_Value", "donchian_mid": "Donchian_Mid"})
        store_market_data(mixed.iloc[:200], symbol="NIFTY50", interval="5m", db_path=self.db)
        written = store_market_data(mixed.iloc[194:], symbol="NIFTY50", interval="5m", db_path=self.db,
                                    write_from=mixed.index[200])
        self.assertEqual(written, 100)

        other = self.nifty.iloc[:50].copy()
        other["sl"] = other["low"] - 10
        other["SH"] = other["high"] + 10
        store_market_data(other, symbol="BANKNIFTY", interval="5m", db_path=self.db)

        self.assertMatchesGolden(_dump(self.db, "market_data_5m"), "golden_market_data_5m.csv")

    def test_store_sma_from_df_matches_golden(self):
        store_sma_from_df(self.nifty.iloc[:150], symbol="NIFTY50", interval="5m", db_path=self.db)
        store_sma_from_df(self.nifty, symbol="NIFTY50", interval="5m", db_path=self.db,
                          write_from=self.nifty.index[150])
        self.assertMatchesGolden(_dump(self.db, "market_sma_5m"), "golden_market_sma_5m.csv")

    def test_store_equity_data_matches_golden(self):
        written = store_equity_data(self.infy, symbol="INFY", interval="5m", db_path=self.db)
        self.assertEqual(written, 300)
        self.assertMatchesGolden(_dump(self.db, "equity_data_5m"), "golden_equity_data_5m.csv")

    def test_store_equity_sma_from_df_matches_golden(self):
        written = store_equity_sma_from_df(self.infy, symbol="INFY", interval="5m", db_path=self.db)
        self.assertEqual(written, 300)
        self.assertMatchesGolden(_dump(self.db, "equity_sma_5m"), "golden_equity_sma_5m.csv")

    def test_store_vix_data_bulk_matches_golden(self):
        store_vix_data_bulk(pd.DataFrame({"vix_value": self.nifty["close"] / 1000.0}),
                            symbol="NIFTY50", db_path=self.db)
        self.assertMatchesGolden(_dump(self.db, "vix_data"), "golden_vix_data.csv")

    def test_store_vix_data_bulk_reads_vix_column_fallback(self):
        store_vix_data_bulk(pd.DataFrame({"vix": self.nifty["high"].iloc[:30] / 1000.0}),
                            symbol="INDIAVIX", db_path=self.db)
        self.assertMatchesGolden(_dump(self.db, "vix_data"), "golden_vix_data_alt.csv")


class WritePathEdgeCaseTests(_TempDbTestCase):
    """Edge cases outside the golden sample; expected results were taken
    from the loop implementation on main (6dd7256)."""

    def setUp(self):
        super().setUp()
        self.index = pd.DatetimeIndex(
            pd.date_range("2026-03-10 09:15", periods=2, freq="5min"), name="timestamp"
        )

    def _candles(self, index=None):
        return pd.DataFrame(
            {"open": [1.0, 1.0], "high": [2.0, 2.0], "low": [1.0, 1.0], "close": [1.5, 1.5]},
            index=self.index if index is None else index,
        )

    def _stored(self, table, columns):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(f"SELECT {columns} FROM {table} ORDER BY timestamp").fetchall()
        finally:
            conn.close()

    def test_store_market_data_case_variant_duplicate_columns_store_nothing_for_that_field(self):
        # 'open' and 'OPEN' both become 'open', which is ambiguous.
        df = self._candles()
        df["OPEN"] = [9.0, 9.0]
        store_market_data(df, symbol="BANKNIFTY", interval="5m", db_path=self.db)
        self.assertEqual(self._stored("market_data_5m", "open, high"), [(None, 2.0), (None, 2.0)])

    def test_store_market_data_stores_nothing_for_a_non_numeric_value(self):
        df = self._candles()
        df["open"] = ["x", "1.0"]
        store_market_data(df, symbol="BANKNIFTY", interval="5m", db_path=self.db)
        self.assertEqual(self._stored("market_data_5m", "open"), [(None,), (1.0,)])

    def test_store_equity_data_rejects_a_non_numeric_value(self):
        df = self._candles()
        df["open"] = ["x", "1.0"]
        df["volume"] = [1, 1]
        with self.assertRaises(ValueError):
            store_equity_data(df, symbol="INFY", interval="5m", db_path=self.db)
        self.assertEqual(self._stored("equity_data_5m", "open"), [])

    def test_store_vix_data_bulk_rejects_a_non_numeric_value(self):
        with self.assertRaises(ValueError):
            store_vix_data_bulk(pd.DataFrame({"vix_value": ["x", 1.0]}, index=self.index),
                                symbol="INDIAVIX", db_path=self.db)
        self.assertEqual(self._stored("vix_data", "vix_value"), [])

    def test_store_market_data_rejects_a_missing_timestamp(self):
        df = self._candles(pd.DatetimeIndex([self.index[0], pd.NaT], name="timestamp"))
        with self.assertRaises(ValueError):
            store_market_data(df, symbol="BANKNIFTY", interval="5m", db_path=self.db)
        self.assertEqual(self._stored("market_data_5m", "open"), [])

    def test_store_vix_data_bulk_rejects_a_missing_timestamp(self):
        with self.assertRaises(ValueError):
            store_vix_data_bulk(pd.DataFrame({"vix_value": [1.0, 2.0]},
                                             index=pd.DatetimeIndex([self.index[0], pd.NaT])),
                                symbol="INDIAVIX", db_path=self.db)
        self.assertEqual(self._stored("vix_data", "vix_value"), [])


if __name__ == "__main__":
    unittest.main()
