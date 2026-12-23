import re
import sqlite3
import os

from config.config import DB_PATH
from utils.db import connect

MARKET_DATA_COLUMNS = {
    "open": "REAL",
    "high": "REAL",
    "low": "REAL",
    "close": "REAL",
    "ao_value": "REAL",
    "donchian_upper": "REAL",
    "donchian_lower": "REAL",
    "donchian_mid": "REAL",
    "vix_value": "REAL",
    "SL": "REAL",
    "SH": "REAL",
}


def create_market_data_table(conn: sqlite3.Connection, interval: str) -> None:
    """Create or backfill the schema for a market_data_<interval> table."""
    table_name = f"market_data_{interval}"
    cursor = conn.cursor()

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {table_name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            ao_value REAL,
            donchian_upper REAL,
            donchian_lower REAL,
            donchian_mid REAL,
            vix_value REAL,
            SL REAL,
            SH REAL
        );
    """)
    cursor.execute(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_market_data_{interval}_symbol_timestamp
        ON {table_name} (symbol, timestamp);
    """)

    cursor.execute(f"PRAGMA table_info({table_name})")
    existing_columns = {column[1] for column in cursor.fetchall()}

    for column_name, column_type in MARKET_DATA_COLUMNS.items():
        if column_name not in existing_columns:
            cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")

    conn.commit()


def _create_open_interest_table(cursor: sqlite3.Cursor) -> None:
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS option_open_interest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL,
            tradingsymbol TEXT NOT NULL,
            instrument_token INTEGER,
            expiry_date TEXT NOT NULL,
            strike_price REAL NOT NULL,
            option_type TEXT NOT NULL,
            spot_price REAL,
            last_price REAL,
            open_interest INTEGER,
            oi_day_high INTEGER,
            oi_day_low INTEGER,
            vwap REAL,
            last_trade_time TEXT,
            volume INTEGER
        );
    """)


def create_open_interest_5m_table(conn: sqlite3.Connection) -> None:
    """Create or backfill the derived 5-minute option OI/VWAP table."""
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS option_open_interest_5m (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL,
            tradingsymbol TEXT NOT NULL,
            instrument_token INTEGER,
            expiry_date TEXT NOT NULL,
            strike_price REAL NOT NULL,
            option_type TEXT NOT NULL,
            spot_price REAL,
            last_price REAL,
            open_interest INTEGER,
            oi_day_high INTEGER,
            oi_day_low INTEGER,
            vwap REAL,
            bucket_volume INTEGER,
            is_carry_forward INTEGER NOT NULL DEFAULT 0,
            source_start_timestamp TEXT,
            source_end_timestamp TEXT,
            source_snapshot_count INTEGER,
            last_trade_time TEXT
        );
    """)

    required_columns = {
        "timestamp": "TEXT",
        "symbol": "TEXT",
        "exchange": "TEXT NOT NULL DEFAULT 'NFO'",
        "tradingsymbol": "TEXT",
        "instrument_token": "INTEGER",
        "expiry_date": "TEXT NOT NULL DEFAULT ''",
        "strike_price": "REAL NOT NULL DEFAULT 0",
        "option_type": "TEXT NOT NULL DEFAULT ''",
        "spot_price": "REAL",
        "last_price": "REAL",
        "open_interest": "INTEGER",
        "oi_day_high": "INTEGER",
        "oi_day_low": "INTEGER",
        "vwap": "REAL",
        "bucket_volume": "INTEGER",
        "is_carry_forward": "INTEGER NOT NULL DEFAULT 0",
        "source_start_timestamp": "TEXT",
        "source_end_timestamp": "TEXT",
        "source_snapshot_count": "INTEGER",
        "last_trade_time": "TEXT",
    }

    cursor.execute("PRAGMA table_info(option_open_interest_5m)")
    existing_columns = {column[1] for column in cursor.fetchall()}
    for column_name, column_type in required_columns.items():
        if column_name not in existing_columns:
            cursor.execute(f"ALTER TABLE option_open_interest_5m ADD COLUMN {column_name} {column_type}")

    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_option_oi_5m_timestamp_symbol_tradingsymbol
        ON option_open_interest_5m (timestamp, symbol, tradingsymbol);
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_option_oi_5m_symbol_timestamp
        ON option_open_interest_5m (symbol, timestamp);
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_option_oi_5m_contract_replay
        ON option_open_interest_5m (symbol, expiry_date, strike_price, option_type, timestamp);
    """)
    conn.commit()


def _rebuild_open_interest_without_quote_timestamp(
    cursor: sqlite3.Cursor,
    existing_columns: set[str],
) -> None:
    """Drop the removed quote_timestamp column while preserving existing rows."""
    cursor.execute("DROP INDEX IF EXISTS ux_option_oi_timestamp_symbol_tradingsymbol")
    cursor.execute("DROP INDEX IF EXISTS idx_option_oi_symbol_timestamp")
    cursor.execute("DROP INDEX IF EXISTS idx_option_oi_contract_replay")
    cursor.execute("ALTER TABLE option_open_interest RENAME TO option_open_interest_old")
    _create_open_interest_table(cursor)

    insert_columns = [
        "id",
        "timestamp",
        "symbol",
        "exchange",
        "tradingsymbol",
        "instrument_token",
        "expiry_date",
        "strike_price",
        "option_type",
        "spot_price",
        "last_price",
        "open_interest",
        "oi_day_high",
        "oi_day_low",
        "vwap",
        "last_trade_time",
        "volume",
    ]
    defaults = {
        "exchange": "'NFO'",
        "tradingsymbol": "''",
        "expiry_date": "''",
        "strike_price": "0",
        "option_type": "''",
    }
    select_columns = [
        column_name if column_name in existing_columns else defaults.get(column_name, "NULL")
        for column_name in insert_columns
    ]

    cursor.execute(f"""
        INSERT INTO option_open_interest ({", ".join(insert_columns)})
        SELECT {", ".join(select_columns)}
        FROM option_open_interest_old;
    """)
    cursor.execute("DROP TABLE option_open_interest_old")


def create_open_interest_table(conn: sqlite3.Connection) -> None:
    """Create or backfill the append-only NIFTY option OI snapshot table."""
    cursor = conn.cursor()
    _create_open_interest_table(cursor)

    required_columns = {
        "timestamp": "TEXT",
        "symbol": "TEXT",
        "exchange": "TEXT NOT NULL DEFAULT 'NFO'",
        "tradingsymbol": "TEXT",
        "instrument_token": "INTEGER",
        "expiry_date": "TEXT NOT NULL DEFAULT ''",
        "strike_price": "REAL NOT NULL DEFAULT 0",
        "option_type": "TEXT NOT NULL DEFAULT ''",
        "spot_price": "REAL",
        "last_price": "REAL",
        "open_interest": "INTEGER",
        "oi_day_high": "INTEGER",
        "oi_day_low": "INTEGER",
        "vwap": "REAL",
        "last_trade_time": "TEXT",
        "volume": "INTEGER",
    }

    cursor.execute("PRAGMA table_info(option_open_interest)")
    existing_columns = {column[1] for column in cursor.fetchall()}

    if "quote_timestamp" in existing_columns:
        _rebuild_open_interest_without_quote_timestamp(cursor, existing_columns)
        cursor.execute("PRAGMA table_info(option_open_interest)")
        existing_columns = {column[1] for column in cursor.fetchall()}

    for column_name, column_type in required_columns.items():
        if column_name not in existing_columns:
            cursor.execute(f"ALTER TABLE option_open_interest ADD COLUMN {column_name} {column_type}")

    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_option_oi_timestamp_symbol_tradingsymbol
        ON option_open_interest (timestamp, symbol, tradingsymbol);
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_option_oi_symbol_timestamp
        ON option_open_interest (symbol, timestamp);
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_option_oi_contract_replay
        ON option_open_interest (symbol, expiry_date, strike_price, option_type, timestamp);
    """)
    conn.commit()


MARKET_DATA_INTERVALS = ("1m", "5m", "15m", "1h")
SMA_INTERVALS = ("1m", "5m", "15m", "1h")
EQUITY_INTERVALS = ("1m", "5m", "15m")


def _safe_interval(interval: str) -> str:
    return re.sub(r'[^0-9a-zA-Z]+', '_', str(interval))


def _add_missing_columns(cursor: sqlite3.Cursor, table: str, columns: dict) -> None:
    existing = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})")}
    for column_name, column_type in columns.items():
        if column_name not in existing:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column_name} {column_type}")


def create_sma_table(conn: sqlite3.Connection, interval: str) -> None:
    """Create or backfill a market_sma_<interval> table."""
    tbl = f"market_sma_{_safe_interval(interval)}"
    cursor = conn.cursor()
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {tbl}(
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            sma_5 REAL,
            sma_5_high REAL,
            sma_5_low REAL,
            sma_20 REAL,
            sma_50 REAL,
            sma_200 REAL,
            PRIMARY KEY (timestamp, symbol)
        );
    """)
    # Older tables predate the high/low and longer-period columns.
    _add_missing_columns(cursor, tbl, {
        "sma_20": "REAL",
        "sma_50": "REAL",
        "sma_200": "REAL",
        "sma_5_high": "REAL",
        "sma_5_low": "REAL",
    })
    conn.commit()


def create_equity_table(conn: sqlite3.Connection, interval: str) -> None:
    """Create or backfill an equity_data_<interval> table."""
    tbl = f"equity_data_{interval}"
    cursor = conn.cursor()
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {tbl} (
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            vwap REAL,
            ao_value REAL,
            ao_color INTEGER,
            donchian_upper REAL,
            donchian_lower REAL,
            donchian_mid REAL,
            PRIMARY KEY (timestamp, symbol)
        );
    """)
    _add_missing_columns(cursor, tbl, {"ao_color": "INTEGER"})
    conn.commit()


def create_equity_sma_table(conn: sqlite3.Connection, interval: str) -> None:
    """Create an equity_sma_<interval> table if it doesn't exist."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS equity_sma_{interval} (
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            sma_5 REAL,
            sma_20 REAL,
            sma_5_high REAL,
            sma_5_low REAL,
            sma_20_high REAL,
            sma_20_low REAL,
            PRIMARY KEY (timestamp, symbol)
        );
    """)
    conn.commit()


def create_schema(conn: sqlite3.Connection) -> None:
    """Create and migrate every table the live code uses. Never drops data."""
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS vix_data (
            timestamp TEXT PRIMARY KEY,
            symbol TEXT,
            vix_value REAL,
            vix_ao_value REAL,
            vix_donchian_upper REAL,
            vix_donchian_lower REAL,
            vix_donchian_mid REAL
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            signal TEXT,
            reason TEXT,
            confidence_score REAL
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            action TEXT,
            price REAL,
            qty INTEGER,
            status TEXT
        );
    """)

    for interval in MARKET_DATA_INTERVALS:
        create_market_data_table(conn, interval)
    for interval in SMA_INTERVALS:
        create_sma_table(conn, interval)

    # PE/CE storage
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS options_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            option_type TEXT NOT NULL,  -- 'CE' or 'PE'
            strike_price REAL NOT NULL,
            expiry_date TEXT NOT NULL,
            tradingsymbol TEXT NOT NULL,
            last_price REAL,
            open_interest INTEGER,
            implied_volatility REAL,
            delta REAL,
            spot_price REAL,
            atm_strike REAL
        );
    """)

    # High-accuracy option snapshots (Black-Scholes inputs)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS option_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            symbol TEXT NOT NULL,
            strike_price INTEGER NOT NULL,
            option_type TEXT NOT NULL,  -- 'CE' or 'PE'
            ltp REAL,
            iv REAL,
            expiry_date TEXT NOT NULL,
            spot_price REAL,
            tradingsymbol TEXT NOT NULL,
            open_interest INTEGER
        );
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS ix_option_data_symbol_timestamp
        ON option_data (symbol, timestamp);
    """)

    create_open_interest_table(conn)
    create_open_interest_5m_table(conn)

    # Historical delta tracking
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS delta_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            strike_price INTEGER NOT NULL,
            option_type TEXT NOT NULL,  -- 'CE' or 'PE'
            delta REAL,
            expiry_date TEXT NOT NULL,
            spot_price REAL,
            symbol TEXT NOT NULL
        );
    """)
    # The delta writer also records each contract's price and tradingsymbol.
    _add_missing_columns(cursor, "delta_cache", {"ltp": "REAL", "tradingsymbol": "TEXT"})

    for interval in EQUITY_INTERVALS:
        create_equity_table(conn, interval)
        create_equity_sma_table(conn, interval)

    conn.commit()


def _ensure_parent_dir(db_path) -> None:
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def prepare_database(db_path=DB_PATH) -> None:
    """
    The one startup step for the live database: journal mode, every table and
    column migration, and lookup indexes. Safe to call repeatedly. Nothing in
    the per-minute loop creates or alters schema, so run this first.
    """
    _ensure_parent_dir(db_path)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        create_schema(conn)

        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        for table in ("option_data", "delta_cache"):
            if table in tables:
                conn.execute(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_symbol_timestamp "
                    f"ON {table} (symbol, timestamp)"
                )

        # Held-leg price lookups filter delta_cache by tradingsymbol.
        if "delta_cache" in tables:
            delta_columns = {row[1] for row in conn.execute("PRAGMA table_info(delta_cache)")}
            if "tradingsymbol" in delta_columns:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ix_delta_cache_symbol_tradingsymbol_timestamp "
                    "ON delta_cache (symbol, tradingsymbol, timestamp)"
                )

        # Older databases carry a plain index duplicating the unique candle index;
        # it doubles the write cost for no read benefit.
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        for interval in MARKET_DATA_INTERVALS:
            unique_name = f"ux_market_data_{interval}_symbol_timestamp"
            redundant_name = f"idx_market_data_{interval}_symbol_timestamp"
            if unique_name in indexes and redundant_name in indexes:
                conn.execute(f"DROP INDEX {redundant_name}")
        conn.commit()
    finally:
        conn.close()


def create_tables(db_path=DB_PATH):
    """Build a fresh schema. Destructive: vix_data is dropped and recreated."""
    _ensure_parent_dir(db_path)
    conn = connect(db_path)
    try:
        conn.execute("DROP TABLE IF EXISTS vix_data;")
        create_schema(conn)
        conn.commit()
    finally:
        conn.close()
    print("Database schema created successfully.")


if __name__ == "__main__":
    create_tables()
