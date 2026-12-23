"""
The per-minute loop's writers and readers leave schema to prepare_database:
on a database that was never prepared they create no tables.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime

import pandas as pd

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.db_func import (
    fetch_latest_open_interest_5m_snapshot,
    fetch_latest_open_interest_snapshot,
    rebuild_open_interest_5m_for_day,
    store_equity_data,
    store_equity_sma_from_df,
    store_market_data,
    store_open_interest_snapshot,
    store_sma_from_df,
)
from utils.db_setup import prepare_database


def _candles(rows=30):
    index = pd.date_range("2026-12-23 09:15:00", periods=rows, freq="1min")
    close = pd.Series(range(rows), index=index, dtype=float) + 25000.0
    return pd.DataFrame(
        {"open": close, "high": close + 5, "low": close - 5, "close": close, "volume": 1000.0},
        index=index,
    )


OI_ROW = {
    "timestamp": datetime(2026, 12, 23, 9, 16, 0),
    "symbol": "NIFTY50",
    "exchange": "NFO",
    "tradingsymbol": "NIFTY24DEC25000CE",
    "instrument_token": 12345,
    "expiry_date": "2026-12-24",
    "strike_price": 25000,
    "option_type": "CE",
    "spot_price": 25010.0,
    "last_price": 101.0,
    "open_interest": 100,
    "oi_day_high": 120,
    "oi_day_low": 80,
    "vwap": 99.5,
    "last_trade_time": datetime(2026, 12, 23, 9, 16, 0),
    "volume": 50,
}

LOOP_CALLS = {
    "store_market_data": lambda db: store_market_data(_candles(), interval="1m", db_path=db),
    "store_sma_from_df": lambda db: store_sma_from_df(_candles(), "NIFTY50", "1m", db_path=db),
    "store_equity_data": lambda db: store_equity_data(_candles(), "INFY", interval="5m", db_path=db),
    "store_equity_sma_from_df": lambda db: store_equity_sma_from_df(_candles(), "INFY", "5m", db_path=db),
    "store_open_interest_snapshot": lambda db: store_open_interest_snapshot([OI_ROW], db_path=db),
    "rebuild_open_interest_5m_for_day": lambda db: rebuild_open_interest_5m_for_day(
        "NIFTY50", trading_day="2026-12-23", db_path=db
    ),
    "fetch_latest_open_interest_snapshot": lambda db: fetch_latest_open_interest_snapshot("NIFTY50", db_path=db),
    "fetch_latest_open_interest_5m_snapshot": lambda db: fetch_latest_open_interest_5m_snapshot(
        "NIFTY50", db_path=db
    ),
}


class LoopWritersSchemaTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)

    def _tables(self, db_path):
        conn = sqlite3.connect(db_path)
        try:
            return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            conn.close()

    def test_loop_calls_do_not_create_tables_on_an_unprepared_database(self):
        for name, call in LOOP_CALLS.items():
            with self.subTest(name):
                db_path = os.path.join(self._tmp.name, f"unprepared_{name}.db")
                sqlite3.connect(db_path).close()

                try:
                    call(db_path)
                except Exception:
                    pass  # failing (or returning nothing) is fine; creating schema is not

                self.assertEqual(self._tables(db_path), set())

    def test_loop_calls_work_on_a_prepared_database(self):
        for name, call in LOOP_CALLS.items():
            with self.subTest(name):
                db_path = os.path.join(self._tmp.name, f"prepared_{name}.db")
                prepare_database(db_path)

                call(db_path)  # must not raise


if __name__ == "__main__":
    unittest.main()
