# KiteTicker streaming vs REST polling (issue #16)

**Status:** provisional decision. The latency and reliability numbers in the
table below get filled in from `streaming/compare_feeds.py` runs during market
hours. The decision is final once those are in.

**Provisional decision: NO-GO on replacing polling.** Keep REST for candles
permanently. Revisit streaming for **quotes only** (LTP/OI) when one of the
triggers at the end is met.

## What was compared

**Polling (after #7–#13).** Each minute the loop ticks at :03. Three data lanes
run in parallel, then the strategies run once on the stored data. Steady-state
REST traffic is about 3 calls a minute: one 1m `historical_data`, one shared
spot quote and one batched option-chain quote (`utils/live_quotes.py`). On 5m,
15m and 1h boundaries it rises to about 6.

**Streaming prototype (`streaming/`, not wired into the live loop):**

| Module | Does |
|---|---|
| `candles.CandleBuilder` | Builds 1m OHLCV from spot ticks. Volume comes from the rise in cumulative `volume_traded`. Late ticks and ticks with no timestamp are dropped and counted. `close_due(now)` closes a minute that no tick closed. |
| `quotes.StreamQuoteSource` | Has the same interface as `live_quotes` (`get_quotes`, `get_spot_price`). It translates ticks into REST-quote fields. A key with no tick in the last 5s goes to REST. It returns copies. |
| `session.TickerSession` | Owns the subscription: spot plus the strike window. While connected it sends only window changes, and re-applies the whole window on every connect. Errors from the ticker thread and from the candle handler are contained. |

These have 23 tests that use a fake ticker and no network
(`tests/test_stream_*.py`).

## Latency

| Measure | Polling | Streaming |
|---|---|---|
| Quote age when strategies read it | _measure_ (`rest_age_median_s`) | _measure_ (`stream_age_median_s`) |
| Batched chain quote round trip | _measure_ (`rest_quote_ms`) | 0, served from memory |
| 1m candle available after minute end | about 3s offset + `rest_candle_ms` | _measure_ (`candle_close_delay_s`) |

What we can say before measuring: strategies run **once a minute**, after the
data stage. Streaming makes data fresher *inside* the minute, but no current
strategy reads data inside the minute. For 1m-candle strategies the gain is
capped at about the 3s tick offset plus the fetch time, a few seconds.

## Complexity

Streaming adds, beyond the prototype itself:

- **A second thread with its own failure modes.** Ticks arrive on the Twisted
  reactor thread, so shared state needs locks and every callback must contain
  its own errors (the prototype does both).
- **Two sources for the same data.** REST stays for fallback and backfill, so
  every consumer reads data that may come from either source. Their fields
  differ (`volume_traded` vs `volume`, `average_traded_price` vs
  `average_price`). The ticker's `change` is a percentage while REST
  `net_change` is absolute, so the prototype drops it.
- **The daily login.** The token changes each morning. kiteconnect starts the
  Twisted reactor once per process, and a stopped reactor cannot be restarted.
  A new token therefore means restarting the process, not just the ticker.
- **Window following.** Subscriptions must track the ATM window as the spot
  moves. The session handles this, but it is one more piece of live state.

## Reliability and correctness

- **Candles from ticks are not Kite's candles.** Full-mode ticks are snapshots
  (the index ticks about once a second), so a high or low between ticks can be
  missed. Also, the first candle after a connect lacks the volume traded before
  it. The strategies are backtested on `historical_data` candles. Trading live
  on candles built a different way splits backtest from live, which is not
  acceptable with real money. `candle_max_abs_diff` measures how far apart they
  are.
- **Silent stalls.** A socket can stay open while sending nothing. The 5s
  staleness rule turns that into REST fallback rather than stale prices.
  `stream_missing` counts how often it happens.
- **Reconnects.** Handled with a full resubscribe. Running out of retries sets
  `gave_up`, after which only REST is left. Measured by `reconnects` and minutes
  disconnected.
- **Polling's failure model is simpler.** Each minute stands alone: a failed job
  is retried next tick and logged as STALE.

## How to measure

You need an active Kite Connect API subscription, which includes the
websocket, and a login on the day of the run. Run on a trading day, 09:15–15:30
IST. The machine's clock must be set to IST, because candle times are compared
in local time.

```
python login_kite.py
python -m streaming.compare_feeds --minutes 60
```

Do at least three runs: one at the open (09:15), one mid-day and one around
expiry-day volatility. Paste each printed summary below.

## Decision criteria

Move streaming **quotes** to GO only when **both** hold:

1. **It is reliable.** Across 3 or more sessions, `stream_missing` is 0 outside
   reconnects, every reconnect recovers within one minute, and `gave_up` never
   fires.
2. **There is a consumer that needs it.** That means one of: a strategy or
   stop-loss that must react within the minute (with real money, checking stops
   once a minute is the strongest case for streaming), or a measured REST quote
   stage whose p95 threatens the 40s fetch budget (OVERRUN or STALE in the
   logs).

**Candles stay on REST** unless `candle_max_abs_diff` is 0 in at least 99% of
measured minutes. Given how ticks are sampled, that is not expected.

## Results

_Pending: paste `compare_feeds` summaries here._
