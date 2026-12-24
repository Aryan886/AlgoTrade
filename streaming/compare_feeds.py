"""
Side-by-side measurement of KiteTicker streaming against REST polling (issue #16).

Run during market hours, with a fresh login (login_kite.py), for at least an hour:

    python -m streaming.compare_feeds --minutes 60

Read-only: it requests quotes and historical candles and opens one websocket.
It places no orders and writes nothing to the database. It can run next to the
live loop: it adds one quote and one historical request per minute, well inside
Kite's limits, and uses one of the three websocket connections an API key may
open.

Each minute, at the same offset as the live loop's tick, it records:
  - how long one batched REST quote and one REST 1m-candle request take,
  - how old the data is by its exchange timestamp, REST vs stream,
  - how many window contracts the stream could not answer fresh (REST fallback),
  - how long after the minute ended the stream candle closed, and how far its
    OHLC is from Kite's official 1m candle,
  - connection state and reconnect count.

Rows go to logs/kiteticker_compare_<date>.csv, and a summary is printed at the end.
"""

import argparse
import csv
import logging
import os
import statistics
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from kiteconnect import KiteTicker

from broker.zerodha_client import ACCESS_TOKEN_FILE, get_instruments, kite_from_saved_token
from config.config import CONFIG
from streaming.candles import Candle
from streaming.quotes import StreamQuoteSource
from streaming.session import TickerSession
from utils.live_quotes import NIFTY_SPOT_QUOTE_KEY
from utils.open_interest_fetcher import (
    NFO_EXCHANGE,
    build_oi_strike_window,
    filter_instruments_for_strikes,
    select_nearest_expiry_instruments,
)
from utils.utility import load_config

logger = logging.getLogger("compare_feeds")

FIELDS = [
    "minute", "connected", "reconnects",
    "rest_quote_ms", "rest_candle_ms",
    "rest_age_median_s", "stream_age_median_s", "stream_age_max_s",
    "window_size", "stream_missing",
    "candle_close_delay_s", "candle_max_abs_diff",
]


def spot_token(kite) -> int:
    for inst in get_instruments(kite, "NSE"):
        if inst.get("tradingsymbol") == "NIFTY 50":
            return int(inst["instrument_token"])
    raise RuntimeError("NIFTY 50 not found in the NSE instrument list")


def strike_window(kite, spot: float) -> Dict[int, str]:
    """The same contracts the OI job polls: nearest expiry, ATM +/- band."""
    nearest = select_nearest_expiry_instruments(get_instruments(kite, NFO_EXCHANGE))
    selected = filter_instruments_for_strikes(nearest, build_oi_strike_window(spot))
    return {int(inst["instrument_token"]): f"{NFO_EXCHANGE}:{inst['tradingsymbol']}" for inst in selected}


def _ages(quotes: Dict[str, dict], now: datetime) -> List[float]:
    return [(now - q["timestamp"]).total_seconds() for q in quotes.values() if q.get("timestamp")]


def _median(values: List[float]) -> Optional[float]:
    return round(statistics.median(values), 3) if values else None


def _p95(values: List[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 3)


def _candle_diff(stream: Candle, rest: dict) -> float:
    return max(abs(stream.open - rest["open"]), abs(stream.high - rest["high"]),
               abs(stream.low - rest["low"]), abs(stream.close - rest["close"]))


def run(minutes: int, out_path: str) -> None:
    kite = kite_from_saved_token()
    if kite is None:
        raise SystemExit("No Kite session: run login_kite.py first")
    with open(ACCESS_TOKEN_FILE) as f:
        access_token = f.read().strip()

    token = spot_token(kite)
    spot = kite.quote(NIFTY_SPOT_QUOTE_KEY)[NIFTY_SPOT_QUOTE_KEY]["last_price"]

    # Stream only: no REST fallback here, so a miss is counted, not hidden.
    stream = StreamQuoteSource(lambda keys: {}, max_age_seconds=5.0)
    closed: Dict[datetime, tuple] = {}   # minute -> (candle, closed_at)
    ticker = KiteTicker(load_config()["api_key"], access_token)
    session = TickerSession(
        ticker, stream, spot_key=NIFTY_SPOT_QUOTE_KEY, spot_token=token,
        on_candle=lambda c: closed.__setitem__(c.timestamp, (c, datetime.now())),
    )
    window = strike_window(kite, spot)
    session.set_window(window)
    session.start()

    offset = CONFIG.get("SCHEDULER_TICK_OFFSET_SECONDS", 3)
    rows = []
    with open(out_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for _ in range(minutes):
            now = datetime.now()
            minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            time.sleep(max(0.0, (minute + timedelta(seconds=offset) - now).total_seconds()))
            row = measure(kite, session, stream, window, token, minute, closed)
            writer.writerow(row)
            f.flush()
            rows.append(row)
            logger.info("%s", row)

            # Follow the spot as the OI job does, exercising window moves.
            if row["minute"].endswith(("0", "5")):
                latest = stream.get_spot_price()
                if latest is not None:
                    window = strike_window(kite, latest)
                    session.set_window(window)

    session.stop()
    summarise(rows)


def measure(kite, session, stream, window, token, minute, closed) -> dict:
    keys = list(window.values())
    previous = minute - timedelta(minutes=1)
    session.close_due(minute)

    started = time.perf_counter()
    rest_quotes = kite.quote(keys)
    rest_quote_ms = (time.perf_counter() - started) * 1000
    now = datetime.now()

    started = time.perf_counter()
    rest_candles = kite.historical_data(token, previous, minute - timedelta(seconds=1), "minute")
    rest_candle_ms = (time.perf_counter() - started) * 1000

    streamed = stream.get_quotes(keys)
    stream_ages = _ages(streamed, now)

    delay = diff = None
    if previous in closed:
        candle, closed_at = closed[previous]
        delay = round((closed_at - minute).total_seconds(), 3)
        official = next((c for c in rest_candles if c["date"].replace(tzinfo=None) == previous), None)
        if official is not None:
            diff = round(_candle_diff(candle, official), 2)

    return {
        "minute": f"{previous:%H:%M}",
        "connected": session.is_connected,
        "reconnects": session.reconnects,
        "rest_quote_ms": round(rest_quote_ms, 1),
        "rest_candle_ms": round(rest_candle_ms, 1),
        "rest_age_median_s": _median(_ages(rest_quotes, now)),
        "stream_age_median_s": _median(stream_ages),
        "stream_age_max_s": round(max(stream_ages), 3) if stream_ages else None,
        "window_size": len(keys),
        "stream_missing": len(keys) - len(streamed),
        "candle_close_delay_s": delay,
        "candle_max_abs_diff": diff,
    }


def summarise(rows: List[dict]) -> None:
    def column(name):
        return [r[name] for r in rows if r[name] is not None]

    print(f"\nMinutes measured: {len(rows)}")
    for name in ("rest_quote_ms", "rest_candle_ms", "rest_age_median_s",
                 "stream_age_median_s", "stream_age_max_s", "candle_close_delay_s",
                 "candle_max_abs_diff", "stream_missing"):
        values = column(name)
        print(f"  {name:24s} median={_median(values)}  p95={_p95(values)}")
    print(f"  minutes disconnected     {sum(1 for r in rows if not r['connected'])}")
    print(f"  reconnects               {rows[-1]['reconnects'] if rows else 0}")
    print(f"  minutes with no stream candle {sum(1 for r in rows if r['candle_close_delay_s'] is None)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--minutes", type=int, default=60)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.makedirs("logs", exist_ok=True)
    out_path = os.path.join("logs", f"kiteticker_compare_{datetime.now():%Y%m%d_%H%M}.csv")
    run(args.minutes, out_path)
    print(f"Rows written to {out_path}")


if __name__ == "__main__":
    main()
