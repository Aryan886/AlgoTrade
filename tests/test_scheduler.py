import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_job_timing import ALL_JOBS, EVERY_JOB_DUE, LOGGER_NAME, _build_automation
from utils.market_data_automation import FetchJob, next_tick

FETCH_JOBS = ALL_JOBS[:7]
STRATEGY_JOBS = ALL_JOBS[7:]


def _called(automation, names):
    return {name for name in names if getattr(automation, name).called}


class NextTickTests(unittest.TestCase):
    def test_waits_for_the_offset_after_the_minute_boundary(self):
        minute, fire_at = next_tick(datetime(2026, 11, 11, 10, 5, 1), None, 3)

        self.assertEqual(minute, datetime(2026, 11, 11, 10, 5))
        self.assertEqual(fire_at, datetime(2026, 11, 11, 10, 5, 3))

    def test_a_minute_that_missed_its_tick_fires_now(self):
        now = datetime(2026, 11, 11, 10, 5, 20)

        minute, fire_at = next_tick(now, datetime(2026, 11, 11, 10, 4), 3)

        self.assertEqual(minute, datetime(2026, 11, 11, 10, 5))
        self.assertEqual(fire_at, now)

    def test_a_minute_that_had_its_tick_is_not_run_again(self):
        minute, fire_at = next_tick(
            datetime(2026, 11, 11, 10, 5, 20), datetime(2026, 11, 11, 10, 5), 3
        )

        self.assertEqual(minute, datetime(2026, 11, 11, 10, 6))
        self.assertEqual(fire_at, datetime(2026, 11, 11, 10, 6, 3))

    def test_tick_times_do_not_drift(self):
        """Even when every tick takes 50 s, each one fires at :03 of its own minute."""
        now = datetime(2026, 11, 11, 10, 0, 0)
        last = None
        fired = []
        for _ in range(5):
            minute, fire_at = next_tick(now, last, 3)
            fired.append(fire_at)
            last = minute
            now = fire_at + timedelta(seconds=50)

        self.assertEqual([t.second for t in fired], [3] * 5)
        self.assertEqual([t.minute for t in fired], [0, 1, 2, 3, 4])


class FetchJobTests(unittest.TestCase):
    def test_jobs_follow_clock_boundaries(self):
        five = FetchJob("5m", Mock(), every_minutes=5)
        hourly = FetchJob("1h", Mock(), every_minutes=60, at_minute=15)

        self.assertTrue(five.is_scheduled(datetime(2026, 11, 11, 9, 15)))
        self.assertTrue(five.is_scheduled(datetime(2026, 11, 11, 10, 0)))
        self.assertFalse(five.is_scheduled(datetime(2026, 11, 11, 10, 6)))
        self.assertTrue(hourly.is_scheduled(datetime(2026, 11, 11, 11, 15)))
        self.assertFalse(hourly.is_scheduled(datetime(2026, 11, 11, 11, 0)))


class TickTests(unittest.TestCase):
    def test_off_boundary_minute_runs_only_the_per_minute_jobs(self):
        automation = _build_automation()

        automation.run_tick(datetime(2026, 11, 11, 10, 6))

        self.assertEqual(
            _called(automation, FETCH_JOBS),
            {"fetch_1m_data", "run_delta_job", "fetch_open_interest_data"},
        )
        self.assertEqual(_called(automation, STRATEGY_JOBS), set(STRATEGY_JOBS))

    def test_strategies_run_after_every_data_job_has_finished(self):
        automation = _build_automation()
        order = []
        for name in ALL_JOBS:
            getattr(automation, name).side_effect = (
                lambda name=name: (time.sleep(0.02), order.append(name))
            )

        automation.run_tick(EVERY_JOB_DUE)

        first_strategy = min(order.index(name) for name in STRATEGY_JOBS)
        last_fetch = max(order.index(name) for name in FETCH_JOBS)
        self.assertLess(last_fetch, first_strategy)
        self.assertEqual(order[first_strategy:], list(STRATEGY_JOBS))

    def test_option_chain_jobs_run_in_order_in_one_lane(self):
        automation = _build_automation()
        order = []
        for name in ("run_delta_job", "fetch_open_interest_data", "run_vix_job"):
            getattr(automation, name).side_effect = lambda name=name: order.append(name)

        automation.run_tick(EVERY_JOB_DUE)

        self.assertEqual(order, ["run_delta_job", "fetch_open_interest_data", "run_vix_job"])

    def test_lanes_run_concurrently(self):
        automation = _build_automation()
        # Passes only if the three lanes are inside their first job at the same time.
        barrier = threading.Barrier(3, timeout=5)
        for name in ("fetch_1m_data", "fetch_5m_data", "run_delta_job"):
            getattr(automation, name).side_effect = barrier.wait

        results = automation.run_tick(EVERY_JOB_DUE)

        self.assertTrue(all(ok for _, _, ok in results))

    def test_market_closed_skips_data_jobs_but_runs_strategies(self):
        automation = _build_automation()
        automation.is_market_open.return_value = False

        automation.run_tick(EVERY_JOB_DUE)

        self.assertEqual(_called(automation, FETCH_JOBS), set())
        self.assertEqual(_called(automation, STRATEGY_JOBS), set(STRATEGY_JOBS))

    def test_failed_fetch_logs_stale_and_strategies_still_run(self):
        automation = _build_automation()
        automation.fetch_1m_data.side_effect = RuntimeError("kite timeout")

        with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
            automation.run_tick(EVERY_JOB_DUE)

        stale = [line for line in logs.output if "STALE " in line]
        self.assertEqual(len(stale), 1)
        self.assertIn("fetch_1m_data", stale[0])
        self.assertEqual(_called(automation, STRATEGY_JOBS), set(STRATEGY_JOBS))


class RetryTests(unittest.TestCase):
    def test_failed_slow_job_is_retried_on_the_next_minute_until_it_succeeds(self):
        automation = _build_automation()
        automation.fetch_5m_data.side_effect = [RuntimeError("boom"), RuntimeError("boom"), None]

        for minute in range(5, 9):  # 10:05 (due), 10:06, 10:07, 10:08
            automation.run_tick(datetime(2026, 11, 11, 10, minute))

        # Failed at :05 and :06, succeeded at :07, not run at :08.
        self.assertEqual(automation.fetch_5m_data.call_count, 3)

    def test_no_retry_sleeps_inside_a_tick(self):
        automation = _build_automation()
        for name in FETCH_JOBS:
            getattr(automation, name).side_effect = RuntimeError("down")

        started = time.perf_counter()
        automation.run_tick(EVERY_JOB_DUE)

        self.assertLess(time.perf_counter() - started, 1.0)
        for name in FETCH_JOBS:
            self.assertEqual(getattr(automation, name).call_count, 1)


class SlowLaneTests(unittest.TestCase):
    def setUp(self):
        self.automation = _build_automation()
        self.automation.fetch_timeout_seconds = 0.2
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.automation.run_delta_job.side_effect = lambda: self.release.wait(5)

    def test_strategies_do_not_wait_past_the_fetch_timeout(self):
        with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
            self.automation.run_tick(datetime(2026, 11, 11, 10, 6))

        self.assertTrue(any("LANE option_chain did not finish" in line for line in logs.output))
        self.assertEqual(_called(self.automation, STRATEGY_JOBS), set(STRATEGY_JOBS))

    def test_a_lane_still_running_is_not_started_again(self):
        self.automation.run_tick(datetime(2026, 11, 11, 10, 6))

        with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
            self.automation.run_tick(datetime(2026, 11, 11, 10, 7))

        self.assertTrue(any("LANE option_chain is still running" in line for line in logs.output))
        self.assertEqual(self.automation.run_delta_job.call_count, 1)

        # Once it finishes, the skipped jobs run on the next tick.
        self.release.set()
        self.automation._lane_futures["option_chain"].result(timeout=5)
        self.automation.run_tick(datetime(2026, 11, 11, 10, 8))
        self.assertEqual(self.automation.run_delta_job.call_count, 2)


class OverrunTests(unittest.TestCase):
    def test_tick_finishing_after_the_next_tick_time_logs_overrun(self):
        automation = _build_automation()
        minute = datetime(2026, 11, 11, 10, 6)

        with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
            automation.run_tick(minute, started_at=minute + timedelta(seconds=64))

        self.assertTrue(any("OVERRUN minute=10:06" in line for line in logs.output))

    def test_tick_inside_its_minute_logs_no_overrun(self):
        automation = _build_automation()
        minute = datetime(2026, 11, 11, 10, 6)

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            automation.run_tick(minute, started_at=minute + timedelta(seconds=3))

        self.assertFalse(any("OVERRUN" in line for line in logs.output))


class SchedulerLoopTests(unittest.TestCase):
    def test_stop_wakes_the_loop_while_it_waits_for_the_next_tick(self):
        automation = _build_automation()
        automation.tick_offset_seconds = 59.999  # the next tick is (almost) always ahead
        automation.run_tick = Mock()
        thread = threading.Thread(target=automation.run_scheduler)
        thread.start()
        time.sleep(0.1)

        automation.is_running = False
        automation._stop_event.set()
        thread.join(timeout=2)

        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
