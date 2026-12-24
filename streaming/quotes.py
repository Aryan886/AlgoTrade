"""
Live quotes served from KiteTicker ticks, with REST as the fallback.

Same questions as utils.live_quotes (get_quotes, get_spot_price), answered from
the latest tick of each subscribed instrument when it is fresh. Anything not
streamed, or not heard from within `max_age_seconds`, is asked of REST.
"""

import copy
import logging
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from utils.live_quotes import NIFTY_SPOT_QUOTE_KEY

logger = logging.getLogger(__name__)

# Ticker field -> REST quote field. Only fields that mean the same thing in both.
# The ticker's "change" is a percentage while REST "net_change" is absolute, so
# it is deliberately left out.
_REST_FIELDS = {
    "instrument_token": "instrument_token",
    "exchange_timestamp": "timestamp",
    "last_trade_time": "last_trade_time",
    "last_price": "last_price",
    "last_traded_quantity": "last_quantity",
    "total_buy_quantity": "buy_quantity",
    "total_sell_quantity": "sell_quantity",
    "volume_traded": "volume",
    "average_traded_price": "average_price",
    "oi": "oi",
    "oi_day_high": "oi_day_high",
    "oi_day_low": "oi_day_low",
    "ohlc": "ohlc",
    "depth": "depth",
}


def tick_to_rest_quote(tick: Dict[str, Any]) -> Dict[str, Any]:
    """Rename a tick's fields to the ones a REST quote uses."""
    return {rest: tick[field] for field, rest in _REST_FIELDS.items() if field in tick}


class StreamQuoteSource:
    """
    `rest_quotes(keys)` is the fallback, e.g. partial(live_quotes.get_quotes, kite).
    `clock` returns seconds (monotonic); staleness is measured from when a tick
    was received here, so a stalled stream ages out even if the exchange clock
    is off.
    """

    def __init__(
        self,
        rest_quotes: Callable[[List[str]], Dict[str, Any]],
        max_age_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rest_quotes = rest_quotes
        self._max_age = max_age_seconds
        self._clock = clock
        self._lock = threading.Lock()  # ticks arrive on the ticker's thread
        self._key_by_token: Dict[int, str] = {}
        self._latest: Dict[str, tuple] = {}  # key -> (received_at, quote)

    def track(self, key_by_token: Dict[int, str]) -> None:
        """Set which instrument tokens are streamed, and their quote keys."""
        with self._lock:
            self._key_by_token = dict(key_by_token)

    def update(self, ticks: Iterable[Dict[str, Any]]) -> None:
        """Take a batch of ticks from the ticker."""
        received_at = self._clock()
        with self._lock:
            for tick in ticks:
                key = self._key_by_token.get(tick.get("instrument_token"))
                if key is not None:
                    self._latest[key] = (received_at, tick_to_rest_quote(tick))

    def get_quotes(self, quote_keys: Iterable[str]) -> Dict[str, Any]:
        """
        Quotes for the given keys: fresh ticks first, REST for the rest. Keys
        neither source can answer are absent, as with utils.live_quotes.
        """
        keys = list(dict.fromkeys(quote_keys))
        oldest_fresh = self._clock() - self._max_age
        with self._lock:
            found = {
                # A copy: callers may edit what they get without touching the store.
                key: copy.deepcopy(self._latest[key][1])
                for key in keys
                if key in self._latest and self._latest[key][0] >= oldest_fresh
            }

        missing = [key for key in keys if key not in found]
        if missing:
            # Outside the lock: a slow REST call must not hold up incoming ticks.
            try:
                fallback = self._rest_quotes(missing)
            except Exception as exc:
                logger.warning("REST fallback for %d quote(s) failed: %s", len(missing), exc)
                fallback = {}
            for key in missing:
                if fallback.get(key):
                    found[key] = fallback[key]

        return {key: found[key] for key in keys if key in found}

    def get_spot_price(self) -> Optional[float]:
        """NIFTY 50 spot price, or None when neither the stream nor REST has one."""
        quote = self.get_quotes([NIFTY_SPOT_QUOTE_KEY]).get(NIFTY_SPOT_QUOTE_KEY)
        if not isinstance(quote, dict) or quote.get("last_price") is None:
            return None
        return float(quote["last_price"])
