"""Build 1-minute OHLCV candles from KiteTicker ticks of one instrument."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class Candle:
    """One closed candle. `timestamp` is the start of its minute."""
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


class CandleBuilder:
    """Feed ticks in arrival order; closed candles come back out."""

    def __init__(self) -> None:
        self._minute: Optional[datetime] = None
        self._open = self._high = self._low = self._close = 0.0
        self._first_at = self._last_at = None
        self._volume = 0
        # Start of the newest closed minute; nothing at or before it reopens.
        self._closed_through: Optional[datetime] = None
        # Ticks dropped because their minute had already closed.
        self.late_ticks = 0
        # Ticks dropped because they carried no exchange timestamp.
        self.untimed_ticks = 0
        # Last cumulative day volume seen; None until the first tick that has one.
        self._day_volume: Optional[int] = None

    def add_tick(self, tick: Dict[str, Any]) -> List[Candle]:
        """Add one tick. Returns the candles this tick closed (usually none)."""
        at = tick.get("exchange_timestamp")
        if at is None:
            # Arrival time is not trade time; never guess the minute.
            self.untimed_ticks += 1
            return []
        price = float(tick["last_price"])
        minute = at.replace(second=0, microsecond=0)

        if self._closed_through is not None and minute <= self._closed_through:
            # That candle is closed and may already have been acted on.
            self.late_ticks += 1
            return []

        closed: List[Candle] = []
        if self._minute is not None and minute > self._minute:
            closed.append(self._close_current())

        if self._minute is None:
            self._minute = minute
            self._open = self._high = self._low = self._close = price
            self._first_at = self._last_at = at
            self._volume = 0
        self._high = max(self._high, price)
        self._low = min(self._low, price)
        if at < self._first_at:
            self._open, self._first_at = price, at
        if at >= self._last_at:
            self._close, self._last_at = price, at
        self._volume += self._volume_since_last_tick(tick.get("volume_traded"))
        return closed

    def _volume_since_last_tick(self, day_volume: Optional[int]) -> int:
        """
        The rise in the day's cumulative volume since the previous tick. The
        first value, and any value below the last (the counter restarted), only
        set a new baseline: volume we cannot attribute is never guessed.
        """
        if day_volume is None:
            return 0
        previous, self._day_volume = self._day_volume, day_volume
        if previous is None or day_volume < previous:
            return 0
        return day_volume - previous

    def close_due(self, now: datetime) -> List[Candle]:
        """Close the open candle if its minute has ended by `now`."""
        if self._minute is None or now < self._minute + timedelta(minutes=1):
            return []
        return [self._close_current()]

    def _close_current(self) -> Candle:
        candle = Candle(self._minute, self._open, self._high, self._low, self._close, self._volume)
        self._closed_through = self._minute
        self._minute = None
        return candle
