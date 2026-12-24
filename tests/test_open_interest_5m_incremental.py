import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.db_func import (
    rebuild_open_interest_5m_for_day,
    rebuild_open_interest_5m_for_rows,
    store_open_interest_snapshot,
)
from utils.db_setup import prepare_database

DAY = date(2026, 4, 12)

_CONTRACTS = {
    "NIFTY16APR22500CE": {"instrument_token": 12345, "option_type": "CE"},
    "NIFTY16APR22500PE": {"instrument_token": 22345, "option_type": "PE"},
}


def _oi_row(tradingsymbol, minute_ts, last_price, volume, open_interest=100):
    contract = _CONTRACTS[tradingsymbol]
    return {
        "timestamp": minute_ts,
        "symbol": "NIFTY50",
        "exchange": "NFO",
        "tradingsymbol": tradingsymbol,
        "instrument_token": contract["instrument_token"],
        "expiry_date": "2026-04-16",
        "strike_price": 22500,
        "option_type": contract["option_type"],
        "spot_price": 22580.0,
        "last_price": last_price,
        "open_interest": open_interest,
        "oi_day_high": open_interest + 20,
        "oi_day_low": open_interest - 20,
        "vwap": None,
        "last_trade_time": minute_ts,
        "volume": volume,
    }


_DERIVED_COLUMNS = (
    "timestamp, tradingsymbol, exchange, instrument_token, expiry_date, strike_price, "
    "option_type, spot_price, last_price, open_interest, oi_day_high, oi_day_low, vwap, "
    "bucket_volume, is_carry_forward, source_start_timestamp, source_end_timestamp, "
    "source_snapshot_count, last_trade_time"
)


def _derived_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            f"SELECT {_DERIVED_COLUMNS} FROM option_open_interest_5m "
            "ORDER BY tradingsymbol, timestamp"
        ).fetchall()
    finally:
        conn.close()


def _derived_ids(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return dict(
            ((ts, sym), row_id)
            for row_id, ts, sym in conn.execute(
                "SELECT id, timestamp, tradingsymbol FROM option_open_interest_5m"
            )
        )
    finally:
        conn.close()


class IncrementalOpenInterest5mTests(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._temp_dir.name, "oi_5m_incremental.db")
        prepare_database(self.db_path)

    def tearDown(self):
        self._temp_dir.cleanup()

    def _run_minute(self, rows):
        store_open_interest_snapshot(rows, db_path=self.db_path)
        rebuild_open_interest_5m_for_rows(rows, db_path=self.db_path)

    def test_minute_job_leaves_earlier_buckets_untouched(self):
        ce = "NIFTY16APR22500CE"
        self._run_minute([_oi_row(ce, datetime(2026, 4, 12, 9, 16), 100.0, 100)])
        self._run_minute([_oi_row(ce, datetime(2026, 4, 12, 9, 21), 105.0, 150)])
        ids_before = _derived_ids(self.db_path)

        self._run_minute([_oi_row(ce, datetime(2026, 4, 12, 9, 31), 110.0, 200)])

        ids_after = _derived_ids(self.db_path)
        for key in [("2026-04-12 09:15:00", ce), ("2026-04-12 09:20:00", ce)]:
            self.assertEqual(ids_after[key], ids_before[key], key)
        self.assertIn(("2026-04-12 09:25:00", ce), ids_after)
        self.assertIn(("2026-04-12 09:30:00", ce), ids_after)

    def test_minute_by_minute_replay_matches_full_day_rebuild(self):
        ce, pe = "NIFTY16APR22500CE", "NIFTY16APR22500PE"
        minutes = [
            # (minute, CE (price, volume) or None, PE (price, volume) or None)
            ((9, 15), (100.0, 100), (200.0, 50)),
            ((9, 16), (102.0, 130), (201.0, 50)),
            ((9, 18), (104.0, 160), (199.0, 80)),
            ((9, 21), (103.0, 160), None),  # CE zero-volume bucket -> carry forward
            ((9, 23), None, (198.0, 20)),  # PE volume drop -> baseline reset
            ((9, 37), (108.0, 220), (197.0, None)),  # skipped buckets; PE null volume
            ((9, 38), (109.0, 260), (196.0, 45)),
            ((9, 41), (110.0, 300), (195.0, 70)),
        ]
        first_bucket_ids = None
        for (hour, minute), ce_quote, pe_quote in minutes:
            ts = datetime(2026, 4, 12, hour, minute)
            snapshot = []
            if ce_quote:
                snapshot.append(_oi_row(ce, ts, *ce_quote, open_interest=100 + minute))
            if pe_quote:
                snapshot.append(_oi_row(pe, ts, *pe_quote, open_interest=300 - minute))
            self._run_minute(snapshot)
            if first_bucket_ids is None:
                first_bucket_ids = _derived_ids(self.db_path)

        incremental = _derived_rows(self.db_path)
        ids_after_replay = _derived_ids(self.db_path)

        rebuild_open_interest_5m_for_day("NIFTY50", DAY, db_path=self.db_path)
        full = _derived_rows(self.db_path)

        self.assertEqual(incremental, full)
        self.assertEqual(len(full), 12)  # 09:15..09:40 for both contracts
        for key, row_id in first_bucket_ids.items():
            self.assertEqual(ids_after_replay[key], row_id, key)


    def test_next_minute_job_repairs_snapshots_stored_without_derived_rows(self):
        ce = "NIFTY16APR22500CE"
        self._run_minute([_oi_row(ce, datetime(2026, 4, 12, 9, 15), 100.0, 100)])
        # Crash between store and derive: these snapshots never reach the 5m table,
        # including one inside a bucket that already has a derived row.
        store_open_interest_snapshot([_oi_row(ce, datetime(2026, 4, 12, 9, 17), 101.0, 140)], db_path=self.db_path)
        store_open_interest_snapshot([_oi_row(ce, datetime(2026, 4, 12, 9, 22), 103.0, 190)], db_path=self.db_path)

        self._run_minute([_oi_row(ce, datetime(2026, 4, 12, 9, 26), 105.0, 230)])
        after_recovery = _derived_rows(self.db_path)

        rebuild_open_interest_5m_for_day("NIFTY50", DAY, db_path=self.db_path)
        self.assertEqual(after_recovery, _derived_rows(self.db_path))
        self.assertEqual(
            [(row[0], row[13]) for row in after_recovery],  # timestamp, bucket_volume
            [("2026-04-12 09:15:00", 40), ("2026-04-12 09:20:00", 50), ("2026-04-12 09:25:00", 40)],
        )


if __name__ == "__main__":
    unittest.main()
