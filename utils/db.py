"""The one way live code opens the SQLite database."""
import sqlite3

from config.config import DB_PATH

BUSY_TIMEOUT_SECONDS = 30


def connect(db_path=DB_PATH) -> sqlite3.Connection:
    """Open the database with the standard settings every caller shares."""
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_SECONDS)
    # Per-connection setting; safe with the WAL journal prepare_database sets.
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn
