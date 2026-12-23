import os
import sys
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.market_data_automation import MarketDataAutomation

LOGGER_NAME = "utils.market_data_automation"

ALL_JOBS = (
    "fetch_1m_data",
    "fetch_5m_data",
    "fetch_15m_data",
    "fetch_1h_data",
    "run_vix_job",
    "run_delta_job",
    "fetch_open_interest_data",
    "run_paper_trading_cycle",
    "run_sma_paper_trading_cycle",
    "run_nifty_paper_trading_cycle",
)

# 10:15 is a 5m, 15m and 1h boundary, so every job is due.
EVERY_JOB_DUE = datetime(2026, 11, 11, 10, 15)


def _build_automation():
    with patch("utils.market_data_automation.PaperTraderDonchian", return_value=Mock()), \
         patch("utils.market_data_automation.PaperTraderSMA", return_value=Mock()), \
         patch("utils.market_data_automation.EquityPaperTrader", return_value=Mock()), \
         patch("utils.market_data_automation.NiftyPaperBot", return_value=Mock()), \
         patch("utils.market_data_automation.OIExpiryPaperBot", return_value=Mock()):
        automation = MarketDataAutomation()
    automation.is_market_open = Mock(return_value=True)
    for name in ALL_JOBS:
        setattr(automation, name, Mock())
    automation.setup_schedule()
    return automation


class JobTimingTests(unittest.TestCase):
    def test_each_job_logs_name_start_duration_and_success(self):
        automation = _build_automation()

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            automation.run_tick(EVERY_JOB_DUE)

        job_lines = [line for line in logs.output if "JOB " in line]
        for name in ALL_JOBS:
            matching = [line for line in job_lines if f"name={name} " in line]
            self.assertEqual(len(matching), 1, f"expected one timing line for {name}")
            self.assertRegex(
                matching[0],
                r"start=\d{2}:\d{2}:\d{2} duration=\d+\.\d{3}s status=ok",
            )

    def test_failing_job_is_logged_as_failed_and_does_not_stop_later_jobs(self):
        automation = _build_automation()
        automation.fetch_5m_data.side_effect = RuntimeError("kite timeout")

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            automation.run_tick(EVERY_JOB_DUE)

        failed = [line for line in logs.output if "name=fetch_5m_data " in line]
        self.assertEqual(len(failed), 1)
        self.assertIn("status=failed", failed[0])
        self.assertIn("kite timeout", failed[0])
        # Same lane, after the failure; and the strategy stage.
        automation.fetch_15m_data.assert_called_once()
        automation.run_nifty_paper_trading_cycle.assert_called_once()

    def test_tick_logs_one_summary_with_lateness_and_job_count(self):
        automation = _build_automation()
        automation.fetch_5m_data.side_effect = RuntimeError("boom")

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            automation.run_tick(
                EVERY_JOB_DUE, started_at=datetime(2026, 11, 11, 10, 15, 3, 500000)
            )

        summaries = [line for line in logs.output if "CYCLE " in line]
        self.assertEqual(len(summaries), 1)
        self.assertRegex(
            summaries[0],
            r"minute=10:15 start=10:15:03 late=3\.5s fetch=\d+\.\d{3}s "
            r"duration=\d+\.\d{3}s jobs=10 failed=1",
        )


if __name__ == "__main__":
    unittest.main()
