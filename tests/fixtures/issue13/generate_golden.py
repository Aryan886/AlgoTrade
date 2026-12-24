"""Freeze the write-path outputs used by tests/test_write_path_golden.py.

Issue 13 replaces row-by-row pandas loops with vectorised code. The done
condition is "output is identical to the current implementation on a
historical sample", so this script captures that output once, from the
loop-based code, and the tests compare against it.

Inputs are real 5m candles (NIFTY50 and INFY, 2026-03-02 to 2026-03-06)
from db/trading_bot.db, with a few deliberate gaps (NaN) and mixed-case
column names so the edge cases are covered.

Run from the repo root:  venv/Scripts/python tests/fixtures/issue13/generate_golden.py
Only re-run it on purpose: the goldens are the spec.
"""
import os
import sqlite3
import sys
import tempfile

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, ROOT)

from core.indicators import nifty_skipping_high, nifty_skipping_low  # noqa: E402
from utils.db_func import (  # noqa: E402
    store_equity_data,
    store_equity_sma_from_df,
    store_market_data,
    store_sma_from_df,
    store_vix_data_bulk,
)
from utils.db_setup import create_tables  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE_DB = os.path.join(ROOT, "db", "trading_bot.db")
START, END = "2026-03-02", "2026-03-07"
FLOAT_FMT = "%.17g"


def _save(df, name):
    df.to_csv(os.path.join(HERE, name), float_format=FLOAT_FMT)


def _dump(db_path, table):
    conn = sqlite3.connect(db_path)
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] != "id"]
        df = pd.read_sql_query(
            f"SELECT {', '.join(cols)} FROM {table} ORDER BY symbol, timestamp, rowid", conn
        )
    finally:
        conn.close()
    return df.set_index("timestamp")


def build_inputs():
    conn = sqlite3.connect(SOURCE_DB)
    nifty = pd.read_sql_query(
        "SELECT timestamp, open, high, low, close, ao_value, donchian_upper, donchian_lower, donchian_mid "
        "FROM market_data_5m WHERE symbol='NIFTY50' AND timestamp >= ? AND timestamp < ? ORDER BY timestamp",
        conn, params=[START, END], parse_dates=["timestamp"],
    ).set_index("timestamp")
    infy = pd.read_sql_query(
        "SELECT timestamp, open, high, low, close, volume "
        "FROM equity_data_5m WHERE symbol='INFY' AND timestamp >= ? AND timestamp < ? ORDER BY timestamp",
        conn, params=[START, END], parse_dates=["timestamp"],
    ).set_index("timestamp")
    conn.close()

    # Deliberate gaps: a missing close, a missing low run, missing indicators.
    nifty.iloc[10, nifty.columns.get_loc("close")] = np.nan
    nifty.iloc[40:48, nifty.columns.get_loc("low")] = np.nan
    nifty.iloc[60:63, nifty.columns.get_loc("ao_value")] = np.nan
    infy.iloc[5, infy.columns.get_loc("volume")] = np.nan
    infy.iloc[20, infy.columns.get_loc("close")] = np.nan
    return nifty, infy


def main():
    nifty, infy = build_inputs()
    _save(nifty, "input_nifty_5m.csv")
    _save(infy, "input_infy_5m.csv")

    # Pure skipping functions: with and without a seed and a filter.
    for name, kwargs in {
        "plain": dict(filter_pct=0.0005),
        "seeded": dict(filter_pct=0.0, initial_sl=20000.0, initial_sh=30000.0),
    }.items():
        out = nifty_skipping_low(nifty[["high", "low", "close"]],
                                 filter_pct=kwargs["filter_pct"], initial_sl=kwargs.get("initial_sl"))
        out = nifty_skipping_high(out, filter_pct=kwargs["filter_pct"], initial_sh=kwargs.get("initial_sh"))
        _save(out[["sma_5_high", "SL", "sma_5_low", "SH"]], f"golden_skipping_{name}.csv")

    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "golden.db")
        create_tables(db)

        # NIFTY50: mixed-case columns, first batch then an overlapping incremental batch.
        mixed = nifty.rename(columns={"open": "Open", "ao_value": "AO_Value", "donchian_mid": "Donchian_Mid"})
        store_market_data(mixed.iloc[:200], symbol="NIFTY50", interval="5m", db_path=db)
        store_market_data(mixed.iloc[194:], symbol="NIFTY50", interval="5m", db_path=db,
                          write_from=mixed.index[200])
        # Another symbol skips SL/SH computation; carried sl/SH columns are stored as given.
        other = nifty.iloc[:50].copy()
        other["sl"] = other["low"] - 10
        other["SH"] = other["high"] + 10
        store_market_data(other, symbol="BANKNIFTY", interval="5m", db_path=db)
        _save(_dump(db, "market_data_5m"), "golden_market_data_5m.csv")

        store_sma_from_df(nifty.iloc[:150], symbol="NIFTY50", interval="5m", db_path=db)
        store_sma_from_df(nifty, symbol="NIFTY50", interval="5m", db_path=db, write_from=nifty.index[150])
        _save(_dump(db, "market_sma_5m"), "golden_market_sma_5m.csv")

        store_equity_data(infy, symbol="INFY", interval="5m", db_path=db)
        _save(_dump(db, "equity_data_5m"), "golden_equity_data_5m.csv")

        store_equity_sma_from_df(infy, symbol="INFY", interval="5m", db_path=db)
        _save(_dump(db, "equity_sma_5m"), "golden_equity_sma_5m.csv")

        vix = pd.DataFrame({"vix_value": nifty["close"] / 1000.0})
        store_vix_data_bulk(vix, symbol="NIFTY50", db_path=db)
        _save(_dump(db, "vix_data"), "golden_vix_data.csv")

        # vix_data.timestamp is the primary key, so the 'vix' fallback column gets its own DB.
        alt_db = os.path.join(tmp, "golden_alt.db")
        create_tables(alt_db)
        vix_alt = pd.DataFrame({"vix": nifty["high"].iloc[:30] / 1000.0})
        store_vix_data_bulk(vix_alt, symbol="INDIAVIX", db_path=alt_db)
        _save(_dump(alt_db, "vix_data"), "golden_vix_data_alt.csv")

    print("Goldens written to", HERE)


if __name__ == "__main__":
    main()
