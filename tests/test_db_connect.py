import os
import sys
import tempfile
import unittest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.db import connect


class ConnectTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "trading_bot.db")

    def _pragma(self, name):
        conn = connect(self.db_path)
        try:
            return conn.execute(f"PRAGMA {name}").fetchone()[0]
        finally:
            conn.close()

    def test_connection_waits_thirty_seconds_for_a_locked_database(self):
        self.assertEqual(self._pragma("busy_timeout"), 30000)

    def test_connection_uses_normal_synchronous_mode(self):
        # 1 = NORMAL: safe under WAL and cheaper than the FULL default on every commit.
        self.assertEqual(self._pragma("synchronous"), 1)


if __name__ == "__main__":
    unittest.main()
