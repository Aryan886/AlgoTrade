"""
One KiteTicker connection feeding the stream quote source and the spot candles.

The session owns what is subscribed (the NIFTY spot plus the active strike
window) and re-applies it on every connect, so a reconnect never leaves the
stream silently subscribed to an old or empty window.
"""

import logging
import threading
from datetime import datetime
from typing import Callable, Dict, List

from streaming.candles import Candle, CandleBuilder
from streaming.quotes import StreamQuoteSource

logger = logging.getLogger(__name__)


class TickerSession:
    def __init__(
        self,
        ticker,
        quotes: StreamQuoteSource,
        spot_key: str,
        spot_token: int,
        on_candle: Callable[[Candle], None],
    ) -> None:
        self._ticker = ticker
        self._quotes = quotes
        self._spot = {spot_token: spot_key}
        self._on_candle = on_candle
        self._candles = CandleBuilder()
        self._lock = threading.Lock()  # callbacks run on the ticker's thread
        self._window: Dict[int, str] = dict(self._spot)
        quotes.track(self._window)
        # Candles are built and handed on under one lock, so ticks (ticker
        # thread) and close_due (scheduler thread) never emit out of order.
        self._candle_lock = threading.Lock()
        self.is_connected = False
        self.gave_up = False      # the ticker stopped reconnecting; only REST is left
        self.reconnects = 0
        self.candle_errors = 0

        ticker.on_connect = self._handle_connect
        ticker.on_ticks = self._handle_ticks
        ticker.on_close = self._handle_close
        ticker.on_error = self._handle_error
        ticker.on_reconnect = self._handle_reconnect
        ticker.on_noreconnect = self._handle_noreconnect

    def set_window(self, key_by_token: Dict[int, str]) -> None:
        """
        The option contracts to stream, by instrument token. The spot is always
        kept. While connected only the difference is sent; while disconnected
        nothing is, and the next connect subscribes the whole window.
        """
        with self._lock:
            old, self._window = self._window, {**key_by_token, **self._spot}
            self._quotes.track(self._window)
            if not self.is_connected:
                return
            added = [token for token in self._window if token not in old]
            removed = [token for token in old if token not in self._window]
            # Sent under the lock so a connect running at the same time cannot
            # interleave with the change and leave the old window subscribed.
            self._send(added, removed)

    def start(self) -> None:
        """Connect in the background; callbacks then arrive on the ticker's thread."""
        self._ticker.connect(threaded=True)

    def stop(self) -> None:
        self._ticker.close()

    def _send(self, subscribe: List[int], unsubscribe: List[int]) -> None:
        """Caller holds self._lock. A failed send marks the session disconnected."""
        try:
            if subscribe:
                self._ticker.subscribe(subscribe)
                self._ticker.set_mode(self._ticker.MODE_FULL, subscribe)
            if unsubscribe:
                self._ticker.unsubscribe(unsubscribe)
        except Exception:
            # kiteconnect closes the socket on a failed send; the reconnect
            # that follows subscribes the whole window again.
            self.is_connected = False
            logger.exception("Subscription change failed; it is re-sent on reconnect")

    def _handle_connect(self, ws, response) -> None:
        with self._lock:
            self.is_connected = True
            self._send(list(self._window), [])

    def _handle_close(self, ws, code, reason) -> None:
        with self._lock:
            self.is_connected = False
        logger.warning("Ticker closed: %s %s", code, reason)

    def _handle_error(self, ws, code, reason) -> None:
        logger.warning("Ticker error: %s %s", code, reason)

    def _handle_reconnect(self, ws, attempts) -> None:
        self.reconnects += 1
        logger.warning("Ticker reconnecting, attempt %s", attempts)

    def _handle_noreconnect(self, ws) -> None:
        with self._lock:
            self.is_connected = False
            self.gave_up = True
        logger.error("Ticker gave up reconnecting; quotes now come from REST only")

    def close_due(self, now: datetime) -> None:
        """Hand on the spot candle whose minute has ended, if no tick has closed it yet."""
        with self._candle_lock:
            self._emit(self._candles.close_due(now))

    def _handle_ticks(self, ws, ticks) -> None:
        # Runs on the ticker's thread: nothing may escape from here.
        self._quotes.update(ticks)
        spot_token = next(iter(self._spot))
        with self._candle_lock:
            for tick in ticks:
                if tick.get("instrument_token") == spot_token:
                    self._emit(self._candles.add_tick(tick))

    def _emit(self, candles: List[Candle]) -> None:
        for candle in candles:
            try:
                self._on_candle(candle)
            except Exception:
                self.candle_errors += 1
                logger.exception("Candle handler failed for %s", candle.timestamp)
