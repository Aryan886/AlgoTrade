import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.db_setup import create_tables, prepare_database


class PrepareDatabaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "db", "trading_bot.db")
        create_tables(self.db_path)

    def _query(self, sql):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def _execute(self, sql):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(sql)
            conn.commit()
        finally:
            conn.close()

    def test_database_uses_wal_journal_after_prepare(self):
        prepare_database(self.db_path)

        self.assertEqual(self._query("PRAGMA journal_mode")[0][0].lower(), "wal")

    def _indexed_columns(self, table):
        """Column lists of every index on a table, e.g. [('symbol', 'timestamp')]."""
        result = []
        for row in self._query(f"PRAGMA index_list({table})"):
            cols = tuple(col[2] for col in self._query(f"PRAGMA index_info({row[1]})"))
            result.append(cols)
        return result

    def test_option_snapshot_tables_are_indexed_for_latest_lookup(self):
        prepare_database(self.db_path)

        self.assertIn(("symbol", "timestamp"), self._indexed_columns("option_data"))
        self.assertIn(("symbol", "timestamp"), self._indexed_columns("delta_cache"))

    def test_delta_cache_is_indexed_for_held_contract_price_lookup(self):
        prepare_database(self.db_path)

        self.assertIn(
            ("symbol", "tradingsymbol", "timestamp"),
            self._indexed_columns("delta_cache"),
        )

    def test_redundant_market_data_index_is_dropped_and_unique_index_kept(self):
        self._execute(
            "CREATE INDEX idx_market_data_1m_symbol_timestamp ON market_data_1m (symbol, timestamp)"
        )

        prepare_database(self.db_path)

        self.assertEqual(self._indexed_columns("market_data_1m"), [("symbol", "timestamp")])
        unique_flags = [row[2] for row in self._query("PRAGMA index_list(market_data_1m)")]
        self.assertEqual(unique_flags, [1])

    def _tables(self, db_path):
        conn = sqlite3.connect(db_path)
        try:
            return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            conn.close()

    def test_prepare_creates_every_table_the_live_loop_uses(self):
        empty_path = os.path.join(self._tmp.name, "fresh.db")

        prepare_database(empty_path)

        expected = {
            "market_data_1m", "market_data_5m", "market_data_15m", "market_data_1h",
            "market_sma_1m", "market_sma_5m", "market_sma_15m", "market_sma_1h",
            "equity_data_1m", "equity_data_5m", "equity_data_15m",
            "equity_sma_1m", "equity_sma_5m", "equity_sma_15m",
            "option_open_interest", "option_open_interest_5m",
            "option_data", "delta_cache", "vix_data", "signals", "trades",
        }
        self.assertLessEqual(expected, self._tables(empty_path))

    def _columns(self, table):
        return {row[1] for row in self._query(f"PRAGMA table_info({table})")}

    def test_prepare_adds_the_columns_the_delta_writer_needs(self):
        prepare_database(self.db_path)

        self.assertLessEqual({"ltp", "tradingsymbol"}, self._columns("delta_cache"))

    def test_prepare_adds_ao_color_to_older_equity_tables(self):
        self._execute("DROP TABLE equity_data_5m")
        self._execute(
            "CREATE TABLE equity_data_5m (timestamp TEXT NOT NULL, symbol TEXT NOT NULL, "
            "close REAL, PRIMARY KEY (timestamp, symbol))"
        )

        prepare_database(self.db_path)

        self.assertIn("ao_color", self._columns("equity_data_5m"))

    def test_prepare_adds_sma_high_low_columns_to_older_sma_tables(self):
        self._execute("DROP TABLE market_sma_1m")
        self._execute(
            "CREATE TABLE market_sma_1m (timestamp TEXT NOT NULL, symbol TEXT NOT NULL, "
            "sma_5 REAL, PRIMARY KEY (timestamp, symbol))"
        )

        prepare_database(self.db_path)

        self.assertLessEqual({"sma_5_high", "sma_5_low", "sma_200"}, self._columns("market_sma_1m"))

    def test_prepare_keeps_existing_vix_rows(self):
        self._execute("INSERT INTO vix_data (timestamp, symbol, vix_value) VALUES ('2026-12-23 09:15:00', 'NIFTY50', 13.2)")

        prepare_database(self.db_path)

        self.assertEqual(self._query("SELECT vix_value FROM vix_data"), [(13.2,)])

    def test_prepare_works_on_database_without_option_tables(self):
        empty_path = os.path.join(self._tmp.name, "empty.db")
        sqlite3.connect(empty_path).close()

        prepare_database(empty_path)  # must not raise


if __name__ == "__main__":
    unittest.main()
