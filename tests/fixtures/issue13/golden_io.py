"""CSV and DB helpers shared by generate_golden.py and test_write_path_golden.py,
so goldens are written and compared with exactly the same encoding."""
import os
import sqlite3

import pandas as pd

FIXTURES_DIR = os.path.dirname(os.path.abspath(__file__))

# 17 significant digits round-trips any float64 exactly.
FLOAT_FORMAT = "%.17g"


def write_csv(df: pd.DataFrame, path: str) -> None:
    df.to_csv(path, float_format=FLOAT_FORMAT)


def read_csv(path: str, parse_index: bool = False) -> pd.DataFrame:
    return pd.read_csv(path, index_col=0, parse_dates=parse_index, float_precision="round_trip")


def fixture_path(name: str) -> str:
    return os.path.join(FIXTURES_DIR, name)


def dump_table(db_path: str, table: str) -> pd.DataFrame:
    """Every column of table except id, ordered by symbol, timestamp, rowid."""
    conn = sqlite3.connect(db_path)
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] != "id"]
        df = pd.read_sql_query(
            f"SELECT {', '.join(cols)} FROM {table} ORDER BY symbol, timestamp, rowid", conn
        )
    finally:
        conn.close()
    return df.set_index("timestamp")
