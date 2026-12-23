import time
import threading
import logging
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, List, Tuple
from config.config import CONFIG
from utils.data_fetcher import fetch_and_save_data, fetch_and_save_equity 
from utils.vix_fetcher import calculate_and_store_vix
from utils.open_interest_fetcher import fetch_and_store_open_interest
from utils.db_func import store_market_data, store_signal
from utils.db_setup import prepare_database
from utils.db_func import  calculate_and_store_high_accuracy_delta
from core.indicators import compute_indicators, generate_signals
import os
from typing import Optional, Dict
from broker.zerodha_client import kite_from_saved_token
from core.strat_donchian import donchian_ao_strategy
from core.paper_trades import PaperTraderDonchian
from core.paper_trder_sma import PaperTraderSMA
from core.equity_trader import EquityPaperTrader
from core.bot_nifty import NiftyPaperBot
from core.bot_oi import OIExpiryPaperBot
import argparse
import json

#Generate signal function at line 220s generate_pdf is currently stopped


# Set up logging with rotation
from logging.handlers import RotatingFileHandler

# Create logs directory if it doesn't exist
os.makedirs('logs', exist_ok=True)

# Set up logging with rotation (max 10MB per file, keep 5 files)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        RotatingFileHandler('logs/market_data_automation.log', maxBytes=10*1024*1024, backupCount=5),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Set up logging for trades
logging.basicConfig(filename='logs/trade_actions.log',
                    level=logging.INFO,
                    format='%(asctime)s %(levelname)s %(message)s')


def log_trade_action(first_leg, second_leg):
    if first_leg and second_leg:
        delta_diff = abs(abs(first_leg['delta']) - abs(second_leg['delta']))
        msg = (f"TRADE TAKEN: {first_leg['tradingsymbol']} (Delta: {first_leg['delta']}) & "
               f"{second_leg['tradingsymbol']} (Delta: {second_leg['delta']}) | "
               f"Delta Difference: {delta_diff}")
        print(msg)
        logging.info(msg)
    else:
        msg = "NO TRADE: No suitable option pair found."
        print(msg)
        logging.info(msg)

def calculate_vix_separately():
    """Calculate VIX independently of market data fetching"""
    try:
        logger.info("Starting separate VIX calculation...")
        vix_value = calculate_and_store_vix("NIFTY50")
        if vix_value:
            logger.info(f"VIX calculated separately: {vix_value:.2f}")
        else:
            logger.warning("Separate VIX calculation failed")
    except Exception as e:
        logger.error(f"Error in separate VIX calculation: {e}")

"""

def generate_and_store_signals(df, symbol="NIFTY50"):
    # Generate trading signals and store them in the database
    try:
        logger.info("Generating trading signals...")
        signals = generate_signals(df, symbol)
        
        for signal in signals:
            try:
                store_signal(
                    timestamp=signal['timestamp'],
                    symbol=signal['symbol'],
                    signal=signal['signal'],
                    reason=signal['reason'],
                    confidence_score=signal['confidence_score']
                )
                #logger.info(f"Signal stored: {signal['signal']} for {signal['symbol']} - {signal['reason']}")
            except Exception as e:
                logger.error(f"Failed to store signal: {e}")
        
        if signals:
            logger.info(f"Generated {len(signals)} trading signals")
        else:
            logger.info("No trading signals generated")
            
    except Exception as e:
        logger.error(f"Error in signal generation: {e}")
"""

def run_trading_strategy():
    """Execute the main trading strategy and log the outcome."""
    try:
        logger.info("Running Donchian AO trading strategy...")
        result = donchian_ao_strategy(symbol="NIFTY50")
        if isinstance(result, tuple) and len(result) == 2:
            first_leg, second_leg = result
            log_trade_action(first_leg, second_leg)
        else:
            log_trade_action(None, None) # Log that no trade was taken
    except Exception as e:
        logger.error(f"Error running trading strategy: {e}")


@dataclass(frozen=True)
class FetchJob:
    """
    A data job that runs on clock boundaries: every `every_minutes` minutes,
    shifted by `at_minute` (minutes past midnight). 5m data runs at :00, :05...;
    1h data (every 60, at 15) runs at :15 past each hour.
    """
    name: str
    func: Callable[[], object]
    every_minutes: int = 1
    at_minute: int = 0

    def is_scheduled(self, minute: datetime) -> bool:
        minutes_since_midnight = minute.hour * 60 + minute.minute
        return (minutes_since_midnight - self.at_minute) % self.every_minutes == 0


def next_tick(now: datetime, last_minute: Optional[datetime], offset_seconds: float) -> Tuple[datetime, datetime]:
    """
    Return (minute, fire_at) for the next tick.

    Each minute gets exactly one tick, fired `offset_seconds` after the minute
    starts. If that moment has already passed and the minute has not had its
    tick (startup, or the previous tick overran), it fires now, late. A minute
    that already had its tick is never run again.
    """
    minute = now.replace(second=0, microsecond=0)
    fire_at = minute + timedelta(seconds=offset_seconds)
    if now < fire_at:
        return minute, fire_at
    if last_minute is None or minute > last_minute:
        return minute, now
    minute += timedelta(minutes=1)
    return minute, minute + timedelta(seconds=offset_seconds)


class MarketDataAutomation:
    def __init__(self):
        self.is_running = False
        self.scheduler_thread = None
        self.market_hours = {
            'start': '09:15',
            'end': '15:30'
        }

        self.paper_trader = PaperTraderDonchian("NIFTY50")
        self.sma_trader = PaperTraderSMA("NIFTY50")
        self.equity_trader = EquityPaperTrader("INFY")
        self.nifty_trader = NiftyPaperBot("NIFTY50")
        self.oi_nifty_trader = OIExpiryPaperBot("NIFTY50")
        logger.info("Paper traders (Donchian, SMA, Equity & Nifty Options) successfully initialised....")
        
        # Market holidays for 2025 (you can update this list)
        self.market_holidays_2025 = [
            '2025-01-26',  # Republic Day
            '2025-03-07',  # Holi
            '2025-04-02',  # Ram Navami
            '2025-04-14',  # Dr Ambedkar Jayanti
            '2025-05-01',  # Maharashtra Day
            '2025-08-15',  # Independence Day
            '2025-10-02',  # Mahatma Gandhi Jayanti
            '2025-11-14',  # Diwali
            '2025-12-25',  # Christmas
        ]
        
        # Last successful fetch per stream (shown in the status report)
        self.last_fetch_times: Dict[str, Optional[datetime]] = {
            '1m': None,
            '5m': None,
            '15m': None,
            '1h': None,
            'oi': None
        }

        # Scheduler settings: one tick per minute, a few seconds after the boundary.
        self.tick_offset_seconds = CONFIG.get("SCHEDULER_TICK_OFFSET_SECONDS", 3)
        self.fetch_timeout_seconds = CONFIG.get("SCHEDULER_FETCH_TIMEOUT_SECONDS", 40)

        # Filled in by setup_schedule():
        # fetch lanes run concurrently; the jobs inside one lane run in order.
        self._fetch_lanes: List[Tuple[str, List[FetchJob]]] = []
        self._strategy_jobs: List[Tuple[str, Callable[[], object]]] = []

        # Data jobs that failed and are retried on the next tick.
        self._retry_next_tick = set()
        self._retry_lock = threading.Lock()
        # Lane still working from an earlier tick, by lane name.
        self._lane_futures = {}
        self._executor: Optional[ThreadPoolExecutor] = None
        self._stop_event = threading.Event()
    
    def is_market_holiday(self, date=None):
        """Check if the given date is a market holiday"""
        if date is None:
            date = datetime.now()
        
        date_str = date.strftime('%Y-%m-%d')
        return date_str in self.market_holidays_2025
    
    def is_market_open(self):
        """Check if market is currently open"""
        now = datetime.now()
        
        if now.weekday() >= 5:  # Saturday = 5, Sunday = 6
            return False
            
        if self.is_market_holiday(now):
            return False
            
        current_time = now.time()
        market_start = datetime.strptime(self.market_hours['start'], '%H:%M').time()
        market_end = datetime.strptime(self.market_hours['end'], '%H:%M').time()
        
        return market_start <= current_time <= market_end
    
    def fetch_candles(self, interval):
        """
        Fetch and store one interval's NIFTY candles, in a single attempt.
        Raises on failure; the scheduler retries the job on the next tick
        instead of sleeping here and holding up every other job.
        """
        _, df = fetch_and_save_data(intervals=[interval], return_interval=interval)
        if df is None or df.empty:
            raise RuntimeError(f"no {interval} candles returned")
        self.last_fetch_times[interval] = datetime.now()
        logger.info(f"Stored {len(df)} rows of {interval} data")
        return df

    def fetch_equity_with_retry(self, interval, max_retries=3):
        """Fetch equity data with retry logic"""
        if not self.is_market_open():
            logger.info(f"Market is closed, skipping {interval} equity data fetch")
            return None
            
        for attempt in range(max_retries):
            try:
                logger.info(f"Fetching {interval} equity data (attempt {attempt + 1}/{max_retries})...")
                _, df = fetch_and_save_equity("INFY", intervals=[interval], return_interval=interval) 
                
                if df is not None and not df.empty:
                    logger.info(f"Successfully fetched {len(df)} rows of {interval} equity data")
                    return df
                else:
                    logger.warning(f"Failed to fetch {interval} equity data - empty result")
                    
            except Exception as e:
                logger.error(f"Error fetching {interval} equity data (attempt {attempt + 1}): {e}")
                if attempt < max_retries - 1:
                    time.sleep(5 * (attempt + 1))  # Exponential backoff
                    
        logger.error(f"Failed to fetch {interval} equity data after {max_retries} attempts")
        return None

    def fetch_1m_data(self):
        """Fetch 1-minute data"""
        return self.fetch_candles('1m')

    def fetch_5m_data(self):
        """Fetch 5-minute data"""
        return self.fetch_candles('5m')

    def fetch_15m_data(self):
        """Fetch 15-minute data"""
        return self.fetch_candles('15m')

    def fetch_1h_data(self):
        """Fetch 1-hour data"""
        return self.fetch_candles('1h')

    def fetch_1m_equity_data(self):
        """Fetch 1minute equity data"""
        return self.fetch_equity_with_retry('1m')
    
    def fetch_5m_equity_data(self):
        """Fetch 5minute equity data"""
        return self.fetch_equity_with_retry('5m')
    
    def fetch_15m_equity_data(self):
        """Fetch 15minute equity data"""
        return self.fetch_equity_with_retry('15m')

    def run_vix_job(self):
        """VIX calculation from the shared option-chain quotes. Raises on failure."""
        vix_value = calculate_and_store_vix("NIFTY50")
        if not vix_value:
            raise RuntimeError("VIX calculation returned no value")
        logger.info(f"VIX calculated: {vix_value:.2f}")
        return vix_value

    def run_delta_job(self):
        """High-accuracy (Black-Scholes) delta snapshot. Raises on failure."""
        delta_data = calculate_and_store_high_accuracy_delta("NIFTY50")
        if not delta_data:
            raise RuntimeError("delta calculation returned no data")
        return delta_data

    def fetch_open_interest_data(self):
        """Fetch and store one NIFTY option open-interest snapshot. Raises on failure."""
        stored = fetch_and_store_open_interest("NIFTY50")
        if not stored:
            raise RuntimeError("OI fetch stored no rows")
        self.last_fetch_times['oi'] = datetime.now()
        logger.info(f"Stored {stored} NIFTY OI rows")
        return stored

    def use_oi_nifty_strategy(self, current_time=None):
        current_time = current_time or datetime.now()
        return current_time.weekday() == 1

    def get_active_nifty_strategy_name(self, current_time=None):
        return "oi_expiry" if self.use_oi_nifty_strategy(current_time=current_time) else "standard_nifty"
    
    def run_paper_trading_cycle(self):
        """Run one cycle of paper trading logic"""
        if not self.is_market_open():
            return
            
        try:
            logger.info("Running paper trading cycle...")
            
            # Check for new signals if no active position
            if not self.paper_trader.has_active_position():
                signal = donchian_ao_strategy(self.paper_trader.symbol)
                if signal:
                    logger.info("New trading signal received, executing paper trade")
                    # Add proper error handling and check return value
                    try:
                        success = self.paper_trader.execute_paper_trade(signal)
                        if success:
                            logger.info(" Paper trade executed successfully")
                        else:
                            logger.error(" Paper trade execution failed")
                    except Exception as trade_error:
                        logger.error(f" Exception during paper trade execution: {trade_error}")
                else:
                    logger.debug("No new trading signals")

            # Manage existing position
            if self.paper_trader.has_active_position():
                logger.info(" Managing existing positions")  # Changed from DEBUG to INFO
                try:
                    self.paper_trader.manage_existing_positions()
                    
                    # Log current position status
                    status = self.paper_trader.get_position_status()
                    if isinstance(status, dict):
                        logger.info(f" Position Status - P&L: Rs{status.get('current_profit', 0):.2f}, "
                                f"Adjustments: {status.get('adjustments_count', 0)}")
                except Exception as manage_error:
                    logger.error(f" Error managing positions: {manage_error}")
            else:
                logger.debug("No active position to manage")
                
        except Exception as e:
            logger.error(f" Error in paper trading cycle: {e}")

    def run_sma_paper_trading_cycle(self):
        """Run one cycle of SMA paper trading logic"""
        if not self.is_market_open():
            return
            
        try:
            logger.info("Running SMA paper trading cycle...")
            
            # Check for new signals if no active position
            if not self.sma_trader.has_active_position():
                signal = self.sma_trader.sma_strategy(self.sma_trader.symbol) if hasattr(self.sma_trader, 'sma_strategy') else None
                if not signal:
                    # Import and call the SMA strategy directly
                    from core.sma_stra import sma_strategy
                    signal = sma_strategy(self.sma_trader.symbol)
                
                if signal:
                    logger.info("New SMA trading signal received, executing paper trade")
                    try:
                        success = self.sma_trader.execute_paper_trade(signal)
                        if success:
                            logger.info("SMA paper trade executed successfully")
                        else:
                            logger.error("SMA paper trade execution failed")
                    except Exception as trade_error:
                        logger.error(f"Exception during SMA paper trade execution: {trade_error}")
                else:
                    logger.debug("No new SMA trading signals")
            else:
                logger.debug("SMA trader has active position, skipping signal check")

            # Manage existing position
            if self.sma_trader.has_active_position():
                logger.info("Managing existing SMA positions")
                try:
                    self.sma_trader.manage_existing_positions()
                    
                    # Log current position status
                    status = self.sma_trader.get_position_status()
                    if isinstance(status, dict):
                        logger.info(f"SMA Position Status - P&L: Rs{status.get('current_pnl', 0):.2f}")
                except Exception as manage_error:
                    logger.error(f"Error managing SMA positions: {manage_error}")
            else:
                logger.debug("No active SMA position to manage")
                
        except Exception as e:
            logger.error(f"Error in SMA paper trading cycle: {e}")

    def run_equity_paper_trading_cycle(self):
        """Run one cycle of Equity paper trading logic"""
        if not self.is_market_open():
            return
            
        try:
            logger.info("Running Equity paper trading cycle...")
            
            # Check for new signals if no active position
            if not self.equity_trader.has_active_position():
                signal = self.equity_trader.equity_strategy(self.equity_trader.symbol) if hasattr(self.equity_trader, 'equity_strategy') else None
                if not signal:
                    # Import and call the Equity strategy directly
                    from core.equity_strat import equity_strategy
                    signal = equity_strategy(self.equity_trader.symbol)
                
                if signal:
                    logger.info("New Equity trading signal received, executing paper trade")
                    try:
                        success = self.equity_trader.execute_paper_trade(signal)
                        if success:
                            logger.info("Equity paper trade executed successfully")
                        else:
                            logger.error("Equity paper trade execution failed")
                    except Exception as trade_error:
                        logger.error(f"Exception during Equity paper trade execution: {trade_error}")
                else:
                    logger.debug("No new Equity trading signals")
            else:
                logger.debug("Equity trader has active position, skipping signal check")

            # Manage existing position
            if self.equity_trader.has_active_position():
                logger.info("Managing existing Equity positions")
                try:
                    self.equity_trader.manage_existing_position()
                    
                    # Log current position status
                    status = self.equity_trader.get_position_status()
                    if isinstance(status, dict):
                        logger.info(f"Equity Position Status - P&L: Rs{status.get('current_pnl', 0):.2f}")
                except Exception as manage_error:
                    logger.error(f"Error managing Equity positions: {manage_error}")
            else:
                logger.debug("No active Equity position to manage")
                
        except Exception as e:
            logger.error(f"Error in Equity paper trading cycle: {e}")

    def run_nifty_paper_trading_cycle(self):
        """Run one cycle of Nifty Options paper trading logic"""
        now = datetime.now()
        market_open = self.is_market_open()

        if self.use_oi_nifty_strategy(current_time=now) and not market_open:
            self.oi_nifty_trader.maybe_run_tuesday_safety_cleanup(now=now)

        if not market_open:
            return

        try:
            strategy_name = self.get_active_nifty_strategy_name(current_time=now)
            logger.info(f"Running Nifty Options paper trading cycle via {strategy_name} strategy...")

            if strategy_name == "oi_expiry":
                self.oi_nifty_trader.run_once()
                oi_summary = self.oi_nifty_trader.get_status_summary()
                if (
                    oi_summary.get("type_a", {}).get("position_1_status") == "OPEN"
                    or oi_summary.get("type_a", {}).get("position_2_status") == "OPEN"
                    or oi_summary.get("type_b", {}).get("position_status") == "OPEN"
                ):
                    aggregate_open_pnl = oi_summary.get("aggregate_open_pnl", 0.0)
                    logger.info(
                        "OI Nifty Status - "
                        f"A1: {oi_summary.get('type_a', {}).get('position_1_status')} "
                        f"A2: {oi_summary.get('type_a', {}).get('position_2_status')} "
                        f"B: {oi_summary.get('type_b', {}).get('position_status')} "
                        f"OpenPnL: {aggregate_open_pnl:.2f}"
                    )
                else:
                    logger.debug("OI Nifty trader: No active position, waiting for signals")
            else:
                self.nifty_trader.run_once()

                if not self.nifty_trader.all_lots_flat():
                    lots = self.nifty_trader.position.get("lots", {})
                    lot1_status = lots.get("lot1", {}).get("status", "N/A")
                    lot2_status = lots.get("lot2", {}).get("status", "N/A")
                    logger.info(f"Nifty Position Status - Lot1: {lot1_status}, Lot2: {lot2_status}")
                else:
                    logger.debug("Nifty trader: No active position, waiting for signals")

        except Exception as e:
            logger.error(f"Error in Nifty Options paper trading cycle: {e}")

    def get_paper_trading_summary(self):
        """Get detailed paper trading summary for Donchian, SMA, and Nifty traders"""
        try:
            donchian_status = self.paper_trader.get_position_status()
            sma_status = self.sma_trader.get_position_status()

            summary = {
                'donchian': {
                    'active_position': False,
                    'message': 'No active position'
                },
                'sma': {
                    'active_position': False,
                    'message': 'No active position'
                },
                'nifty': {
                    'selected_strategy': self.get_active_nifty_strategy_name(),
                    'active_position': False,
                    'message': 'No active position'
                }
            }
            
            # Donchian trader status
            if isinstance(donchian_status, dict) and donchian_status.get('position_active'):
                summary['donchian'] = {
                    'active_position': True,
                    'entry_time': donchian_status['entry_time'].strftime('%Y-%m-%d %H:%M:%S') if donchian_status['entry_time'] else None,
                    'current_profit': round(donchian_status['current_profit'], 2),
                    'adjustment_costs': round(donchian_status['adjustment_costs'], 2),
                    'adjustments_count': donchian_status['adjustments_count'],
                    'ce_price': donchian_status['ce_price'],
                    'pe_price': donchian_status['pe_price'],
                    'total_adjustments': len(self.paper_trader.adjustment_history),
                    'position_duration': str(datetime.now() - donchian_status['entry_time']) if donchian_status['entry_time'] else None
                }
            
            # SMA trader status
            if isinstance(sma_status, dict) and sma_status.get('position_active'):
                summary['sma'] = {
                    'active_position': True,
                    'entry_time': sma_status['entry_time'].strftime('%Y-%m-%d %H:%M:%S') if sma_status['entry_time'] else None,
                    'current_pnl': round(sma_status['current_pnl'], 2),
                    'buy_ce_price': sma_status['buy_ce_price'],
                    'sell_ce_price': sma_status['sell_ce_price'],
                    'strategy_type': sma_status.get('strategy_type', 'sma_spread'),
                    'position_duration': str(datetime.now() - sma_status['entry_time']) if sma_status['entry_time'] else None
                }

            # Nifty Options trader status
            if self.get_active_nifty_strategy_name() == 'oi_expiry':
                oi_summary = self.oi_nifty_trader.get_status_summary()
                type_a = oi_summary.get('type_a', {})
                type_b = oi_summary.get('type_b', {})
                active_position = (
                    type_a.get('position_1_status') == 'OPEN'
                    or type_a.get('position_2_status') == 'OPEN'
                    or type_b.get('position_status') == 'OPEN'
                )
                summary['nifty'] = {
                    'selected_strategy': 'oi_expiry',
                    'active_position': active_position,
                    'message': 'No active OI position' if not active_position else 'OI expiry strategy active',
                    'aggregate_open_pnl': oi_summary.get('aggregate_open_pnl'),
                    'type_a_position_1_status': type_a.get('position_1_status', 'FLAT'),
                    'type_a_position_2_status': type_a.get('position_2_status', 'FLAT'),
                    'type_a_position_1_entry_diff': type_a.get('position_1_entry_diff'),
                    'type_a_position_2_entry_diff': type_a.get('position_2_entry_diff'),
                    'type_a_entry_flag_on': type_a.get('entry_flag_on', False),
                    'type_b_position_status': type_b.get('position_status', 'FLAT'),
                    'type_b_trigger_1_seen': type_b.get('trigger_1_seen', False),
                    'type_b_trigger_2_seen': type_b.get('trigger_2_seen', False),
                    'type_b_sell_pe_entry_ltp': type_b.get('sell_pe_entry_ltp'),
                }
            elif not self.nifty_trader.all_lots_flat():
                lots = self.nifty_trader.position.get("lots", {})
                lot1 = lots.get("lot1", {})
                lot2 = lots.get("lot2", {})
                summary['nifty'] = {
                    'selected_strategy': 'standard_nifty',
                    'active_position': True,
                    'lot1_status': lot1.get("status", "N/A"),
                    'lot2_status': lot2.get("status", "N/A"),
                    'lot1_sl': lot1.get("sl_current_level"),
                    'lot2_sl': lot2.get("sl_current_level"),
                    'opened_at': lot1.get("opened_at") or lot2.get("opened_at"),
                    'position_type': lot1.get("meta", {}).get("position_type"),
                    'num_legs': len(lot1.get("legs", [])),
                }

            return summary
            
        except Exception as e:
            return {'error': f'Error getting paper trading status: {e}'}
        
    def _run_job(self, name, job, results):
        """Run one job, log its name, start, duration and outcome, and return whether it succeeded."""
        started_at = datetime.now()
        started = time.perf_counter()
        error = None
        try:
            job()
        except Exception as e:
            # A failing job must not abort the rest of the tick.
            error = e
        duration = time.perf_counter() - started
        results.append((name, duration, error is None))
        line = f"JOB name={name} start={started_at:%H:%M:%S} duration={duration:.3f}s"
        if error is None:
            logger.info(f"{line} status=ok")
        else:
            logger.error(f"{line} status=failed error={error}")
        return error is None

    def _run_lane(self, jobs, results):
        """Run a lane's due jobs in order. Failed jobs are marked for the next tick."""
        failed = []
        for job in jobs:
            ok = self._run_job(job.name, job.func, results)
            with self._retry_lock:
                if ok:
                    self._retry_next_tick.discard(job.name)
                else:
                    self._retry_next_tick.add(job.name)
                    failed.append(job.name)
        return failed

    def _due_jobs(self, jobs, minute):
        with self._retry_lock:
            retry = set(self._retry_next_tick)
        return [job for job in jobs if job.is_scheduled(minute) or job.name in retry]

    def _run_fetch_stage(self, minute, results):
        """
        Stage 1: run every due data job, the lanes concurrently.
        Returns the names of jobs whose data was not stored this minute.
        """
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max(1, len(self._fetch_lanes)), thread_name_prefix="fetch"
            )

        missing = []
        submitted = {}
        for lane_name, jobs in self._fetch_lanes:
            due = self._due_jobs(jobs, minute)
            if not due:
                continue
            names = [job.name for job in due]
            running = self._lane_futures.get(lane_name)
            if running is not None and not running.done():
                # Never start a lane twice; its jobs are tried again next tick.
                logger.warning(
                    f"LANE {lane_name} is still running from an earlier tick; "
                    f"skipping {', '.join(names)} this minute"
                )
                with self._retry_lock:
                    self._retry_next_tick.update(names)
                missing.extend(names)
                continue
            future = self._executor.submit(self._run_lane, due, results)
            self._lane_futures[lane_name] = future
            submitted[future] = (lane_name, names)

        if not submitted:
            return missing

        done, not_done = wait(submitted, timeout=self.fetch_timeout_seconds)
        for future in done:
            missing.extend(future.result())
        for future in not_done:
            lane_name, names = submitted[future]
            # The lane keeps running in the background; strategies won't wait for it.
            logger.warning(
                f"LANE {lane_name} did not finish within {self.fetch_timeout_seconds}s "
                f"({', '.join(names)}); continuing without it"
            )
            missing.extend(names)
        return missing

    def _run_strategy_stage(self, results):
        """Stage 2: strategies and paper-trading cycles, once, on the data just stored."""
        for name, job in self._strategy_jobs:
            self._run_job(name, job, results)

    def run_tick(self, minute, started_at=None):
        """
        Run one minute's work: data jobs first, then strategies on that data.
        Strategies always run, even if some data is missing, so open positions
        keep being managed; a STALE warning names what was not stored.
        """
        started_at = started_at or datetime.now()
        started = time.perf_counter()
        results = []

        missing = []
        if self.is_market_open():
            missing = self._run_fetch_stage(minute, results)
        fetch_duration = time.perf_counter() - started

        if missing:
            logger.warning(
                f"STALE minute={minute:%H:%M} not stored: {', '.join(sorted(set(missing)))}; "
                f"strategies run on the last stored data"
            )

        self._run_strategy_stage(results)

        duration = time.perf_counter() - started
        late = (started_at - minute).total_seconds()
        failed = sum(1 for _, _, ok in results if not ok)
        logger.info(
            f"CYCLE minute={minute:%H:%M} start={started_at:%H:%M:%S} late={late:.1f}s "
            f"fetch={fetch_duration:.3f}s duration={duration:.3f}s "
            f"jobs={len(results)} failed={failed}"
        )

        next_tick_at = minute + timedelta(minutes=1, seconds=self.tick_offset_seconds)
        finished_at = started_at + timedelta(seconds=duration)
        if finished_at > next_tick_at:
            logger.warning(
                f"OVERRUN minute={minute:%H:%M} finished at {finished_at:%H:%M:%S}, "
                f"{(finished_at - next_tick_at).total_seconds():.1f}s past the next tick"
            )
        return results

    def setup_schedule(self):
        """Define the per-minute data lanes and strategy jobs."""
        # Lanes run concurrently. Two candle lanes keep at most two historical-data
        # requests in flight (Kite allows about three per second); the option-chain
        # jobs stay in one lane, in order, so they share one quote set per minute.
        self._fetch_lanes = [
            ("candles_1m", [
                FetchJob("fetch_1m_data", self.fetch_1m_data),
            ]),
            ("candles_slow", [
                FetchJob("fetch_5m_data", self.fetch_5m_data, every_minutes=5),
                FetchJob("fetch_15m_data", self.fetch_15m_data, every_minutes=15),
                FetchJob("fetch_1h_data", self.fetch_1h_data, every_minutes=60, at_minute=15),
            ]),
            ("option_chain", [
                FetchJob("run_delta_job", self.run_delta_job),
                FetchJob("fetch_open_interest_data", self.fetch_open_interest_data),
                FetchJob("run_vix_job", self.run_vix_job, every_minutes=5),
            ]),
        ]

        # Equity data jobs (fetch_*_equity_data) are disabled.
        # The Donchian strategy runs inside run_paper_trading_cycle only; a second
        # log-only run doubled the work and could trip the signal cooldown first.
        self._strategy_jobs = [
            ("run_paper_trading_cycle", self.run_paper_trading_cycle),
            ("run_sma_paper_trading_cycle", self.run_sma_paper_trading_cycle),
            ("run_nifty_paper_trading_cycle", self.run_nifty_paper_trading_cycle),
        ]
        with self._retry_lock:
            self._retry_next_tick.clear()

        logger.info(
            f"Schedule setup completed: one tick per minute at :{self.tick_offset_seconds:02.0f}s"
        )
        logger.info("- Stage 1 (concurrent, market hours only):")
        logger.info("    candles_1m:   1m candles every minute")
        logger.info("    candles_slow: 5m every 5 min, 15m every 15 min, 1h at :15")
        logger.info("    option_chain: delta + OI every minute, VIX every 5 min")
        logger.info("- Stage 2 (after stage 1): Donchian, SMA and Nifty paper trading")
        logger.info("- A failed data job is retried on the next tick")

    def run_scheduler(self):
        """Run one tick per minute, aligned to the wall clock, until stopped."""
        logger.info("Starting market data automation...")
        self.is_running = True
        last_minute = None

        while self.is_running:
            minute, fire_at = next_tick(datetime.now(), last_minute, self.tick_offset_seconds)
            delay = (fire_at - datetime.now()).total_seconds()
            if delay > 0 and self._stop_event.wait(delay):
                break
            try:
                self.run_tick(minute)
            except KeyboardInterrupt:
                logger.info("Received interrupt signal")
                break
            except Exception as e:
                logger.error(f"Error in scheduler tick for {minute:%H:%M}: {e}")
            last_minute = minute

        logger.info("Market data automation stopped")

    def start(self):
        """Start the market data automation"""
        if self.is_running:
            logger.warning("Market data automation is already running")
            return
        
        # Test connection first
        if not self.test_connection():
            logger.error("Connection test failed. Please check your Kite API credentials.")
            return
        
        # The one schema step: tables, column migrations, WAL journal, lookup
        # indexes. The per-minute writers never create or alter schema. A failure
        # here (say, the database is briefly locked) must not stop trading: an
        # existing database already has its tables.
        try:
            prepare_database()
        except Exception as e:
            logger.error(f"Database preparation failed, continuing without it: {e}")

        # Setup schedule
        self.setup_schedule()
        
        # Start scheduler in a separate thread
        self._stop_event.clear()
        self.scheduler_thread = threading.Thread(target=self.run_scheduler)
        self.scheduler_thread.daemon = False
        self.scheduler_thread.start()
        
        logger.info("Market data automation started successfully")
        logger.info("Press Ctrl+C to stop the automation")
    
    def stop(self):
        """Stop the market data automation"""
        logger.info("Stopping market data automation...")
        self.is_running = False
        self._stop_event.set()

        # Let the tick in progress finish before closing positions under it.
        if self.scheduler_thread and self.scheduler_thread.is_alive():
            logger.info("Waiting for the current tick to finish...")
            self.scheduler_thread.join(timeout=self.fetch_timeout_seconds + 20)
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None

        if self.paper_trader.has_active_position():
            logger.info("Closing Donchian paper trading position due to system shutdown")
            self.paper_trader.close_position("all")
            
        if self.sma_trader.has_active_position():
            logger.info("Closing SMA paper trading position due to system shutdown")
            self.sma_trader.close_position("all")

        logger.info("Market data automation stopped")
    
    def get_status(self):
        """Get the current status of the automation"""
        donchian_status = self.paper_trader.get_position_status()
        sma_status = self.sma_trader.get_position_status()
        nifty_has_position = not self.nifty_trader.all_lots_flat()
        oi_summary = self.oi_nifty_trader.get_status_summary()
        oi_active = (
            oi_summary.get("type_a", {}).get("position_1_status") == "OPEN"
            or oi_summary.get("type_a", {}).get("position_2_status") == "OPEN"
            or oi_summary.get("type_b", {}).get("position_status") == "OPEN"
        )
        return {
            'is_running': self.is_running,
            'market_open': self.is_market_open(),
            'last_fetch_times': self.last_fetch_times,
            'donchian_trading_status': donchian_status,
            'sma_trading_status': sma_status,
            'nifty_trading_active': oi_active if self.get_active_nifty_strategy_name() == 'oi_expiry' else nifty_has_position,
            'nifty_selected_strategy': self.get_active_nifty_strategy_name(),
        }
    
    def test_connection(self):
        """Test the Kite API connection"""
        try:
            logger.info("Testing Kite API connection...")
            kite = kite_from_saved_token()
            if kite:
                # Test instruments fetch
                instruments = kite.instruments("NSE")
                logger.info(f"Connection test successful! Kite API is accessible. Got {len(instruments)} instruments.")
                return True
            else:
                logger.error("Failed to connect to Kite API")
                return False
        except Exception as e:
            logger.error(f"Connection test failed: {e}")
            return False


    def print_status_report(automation):
        """Print a formatted status report"""
        print("\n" + "="*60)
        print(" MARKET DATA & PAPER TRADING STATUS")
        print("="*60)
        
        # General Status
        general_status = automation.get_status()
        print(f"System Running: {' YES' if general_status['is_running'] else ' NO'}")
        print(f"Market Open: {' YES' if general_status['market_open'] else ' NO'}")
        print(f"Current Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        
        # Data Fetch Status
        print(f"\n LAST DATA FETCH TIMES:")
        for interval, last_time in general_status['last_fetch_times'].items():
            if last_time:
                time_str = last_time.strftime('%H:%M:%S')
                time_ago = (datetime.now() - last_time).total_seconds() / 60
                print(f"   {interval}: {time_str} ({time_ago:.1f} min ago)")
            else:
                print(f"   {interval}: Never")
        
        # Paper Trading Status
        print(f"\n💼 PAPER TRADING STATUS:")
        paper_status = automation.get_paper_trading_summary()
        
        # Donchian Trader Status
        print(f"\n📈 DONCHIAN TRADER:")
        donchian = paper_status.get('donchian', {})
        if donchian.get('active_position'):
            print(f" Position:  ACTIVE")
            print(f" Current P&L: Rs{donchian['current_profit']}")
            print(f"   Entry Time: {donchian['entry_time']}")
            print(f" Duration: {donchian['position_duration']}")
            print(f" Adjustments: {donchian['adjustments_count']}")
            print(f" Adjustment Costs: Rs{donchian['adjustment_costs']}")
            if donchian.get('ce_price'):
                print(f" CE Price: Rs{donchian['ce_price']}")
            if donchian.get('pe_price'):
                print(f" PE Price: Rs{donchian['pe_price']}")
        else:
            print(f" Position:  NO ACTIVE POSITION")
            print(f" Status: Waiting for trading signals...")
        
        # SMA Trader Status
        print(f"\n📊 SMA TRADER:")
        sma = paper_status.get('sma', {})
        if sma.get('active_position'):
            print(f" Position:  ACTIVE")
            print(f" Current P&L: Rs{sma['current_pnl']}")
            print(f"   Entry Time: {sma['entry_time']}")
            print(f" Duration: {sma['position_duration']}")
            print(f" Strategy: {sma.get('strategy_type', 'sma_spread')}")
            if sma.get('buy_ce_price'):
                print(f" BUY CE Price: Rs{sma['buy_ce_price']}")
            if sma.get('sell_ce_price'):
                print(f" SELL CE Price: Rs{sma['sell_ce_price']}")
        else:
            print(f" Position:  NO ACTIVE POSITION")
            print(f" Status: Waiting for trading signals...")

        # Nifty Options Trader Status
        print(f"\n📉 NIFTY OPTIONS TRADER:")
        nifty = paper_status.get('nifty', {})
        print(f" Strategy: {nifty.get('selected_strategy', 'standard_nifty')}")
        if nifty.get('active_position'):
            print(f" Position:  ACTIVE")
            if nifty.get('selected_strategy') == 'oi_expiry':
                print(f" Type A Position 1: {nifty.get('type_a_position_1_status', 'N/A')}")
                print(f" Type A Position 2: {nifty.get('type_a_position_2_status', 'N/A')}")
                print(f" Type A Entry Flag: {nifty.get('type_a_entry_flag_on', False)}")
                print(f" Type A Entry Diff 1: {nifty.get('type_a_position_1_entry_diff', 'N/A')}")
                print(f" Type A Entry Diff 2: {nifty.get('type_a_position_2_entry_diff', 'N/A')}")
                print(f" Type B Position: {nifty.get('type_b_position_status', 'N/A')}")
                print(f" Type B Trigger 1: {nifty.get('type_b_trigger_1_seen', False)}")
                print(f" Type B Trigger 2: {nifty.get('type_b_trigger_2_seen', False)}")
                print(f" Type B Sell PE Entry LTP: {nifty.get('type_b_sell_pe_entry_ltp', 'N/A')}")
            else:
                print(f" Lot1 Status: {nifty.get('lot1_status', 'N/A')}")
                print(f" Lot2 Status: {nifty.get('lot2_status', 'N/A')}")
                print(f" Lot1 SL Level: {nifty.get('lot1_sl', 'N/A')}")
                print(f" Lot2 SL Level: {nifty.get('lot2_sl', 'N/A')}")
                print(f" Opened At: {nifty.get('opened_at', 'N/A')}")
                print(f" Position Type: {nifty.get('position_type', 'N/A')}")
                print(f" Num Legs: {nifty.get('num_legs', 0)}")
        else:
            print(f" Position:  NO ACTIVE POSITION")
            print(f" Status: Waiting for trading signals...")
        
        if paper_status.get('error'):
            print(f"     Error: {paper_status['error']}")
        
        print("="*60)
        print()

def main():
    """Main function to run the market data automation + command line support"""
    parser = argparse.ArgumentParser(description='Market Data Automation with Paper Trading')
    parser.add_argument('--status', '-s', action='store_true', 
                       help='Show current status and exit')
    parser.add_argument('--json', '-j', action='store_true',
                       help='Output status in JSON format (use with --status)')
    
    args = parser.parse_args()
    
    
    automation = MarketDataAutomation()

    if args.status:
        try:
            if args.json:
                #JSON output for clearer understanding
                status_data = {
                    'general': automation.get_status(),
                    'paper_trading': automation.get_paper_trading_summary(),
                    'timestamp': datetime.now().isoformat()
                }
                print(json.dumps(status_data, indent=2, default=str))

            else:
                #Easy readable understanding
                automation.print_status_report()

        except Exception as e:
            print(f"Error getting status : {e}")
        return
    
    try:
        automation.start()

        logger.info("==== INTEGRATED AUTOMATION STARTED===")
        logger.info("Runnign : Market Data gathering and Paper Trading")
        logger.info("Press Ctrl+C to stop")
        
        # Keep the main thread alive
        while automation.is_running:
            time.sleep(1)
            
    except KeyboardInterrupt:
        logger.info("Received interrupt signal....")
    finally:
        automation.stop()

if __name__ == "__main__":
    main() 
