"""Exercise incremental downloads with the real SQLite driver and an offline TuShare stub."""

import sys
from contextlib import ExitStack, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import pandas as pd
from peewee import SqliteDatabase
from vnpy_sqlite import sqlite_database as driver

from examples.alpha_research import download_all_a_share as downloader


class TestIncrementalDownload(TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        path = Path(stack.enter_context(TemporaryDirectory())) / "database.db"
        stack.enter_context(patch.dict(downloader.SETTINGS, {
            "database.name": "sqlite", "database.database": str(path), "datafeed.password": "offline"
        }))
        db = SqliteDatabase(str(path))
        stack.enter_context(db.bind_ctx([
            driver.DbBarData, driver.DbBarOverview, driver.DbTickData, driver.DbTickOverview
        ]))
        stack.enter_context(patch.object(driver, "db", db))
        self.database = driver.SqliteDatabase()
        stack.callback(db.close)
        stack.enter_context(patch.object(downloader, "get_database", return_value=self.database))
        self.api = Mock()
        self.api.pro_api.return_value.daily.side_effect = self.daily
        stack.enter_context(patch.dict(sys.modules, {"tushare": self.api}))
        self.requests: list[str] = []
        self.empty: set[str] = set()

    def daily(self, trade_date: str, offset: int, limit: int, fields: str) -> pd.DataFrame:
        self.requests.append(trade_date)
        symbols = [] if trade_date in self.empty else ["600000.SH", "000001.SZ", "920001.BJ"]
        return pd.DataFrame(
            [(code, trade_date, 1, 2, 1, 2, 10, 20) for code in symbols[offset:offset + limit]],
            columns=fields.split(","),
        )

    def download(self, *options: str, start: str = "20261201", end: str = "20261203") -> list[str]:
        self.requests.clear()
        with redirect_stdout(StringIO()):
            downloader.main(["--start", start, "--end", end, "--request-interval", "0", *options])
        return self.requests.copy()

    def test_repeated_run_skips_client_and_force_refreshes_only_requested_range(self) -> None:
        self.assertEqual(self.download(), ["20261201", "20261202", "20261203"])
        self.api.pro_api.reset_mock()
        with patch.dict(downloader.SETTINGS, {"datafeed.password": ""}):
            self.assertEqual(self.download(), [])
        self.api.pro_api.assert_not_called()
        self.assertEqual(self.download("--force", start="20261202", end="20261202"), ["20261202"])
        self.assertEqual(driver.DbBarData.select().count(), 9)

    def test_missing_bars_and_whole_days_are_refetched(self) -> None:
        self.download()
        driver.DbBarData.delete().where(
            (driver.DbBarData.datetime == "2026-12-02 00:00:00") & (driver.DbBarData.symbol == "600000")
        ).execute()
        driver.DbBarData.delete().where(driver.DbBarData.datetime == "2026-12-01 00:00:00").execute()
        self.assertEqual(self.download("--newest-first", "--max-days", "1"), ["20261202"])
        self.assertEqual(self.download(), ["20261201"])
        self.assertEqual(driver.DbBarData.select().count(), 9)

    def test_failed_batch_rolls_back_and_retries_only_uncommitted_dates(self) -> None:
        save = self.database.save_bar_data

        def fail_second_symbol(bars: list[downloader.BarData]) -> bool:
            if bars[0].datetime.day == 3 and bars[0].symbol == "000001":
                return False
            return save(bars)

        with patch.object(self.database, "save_bar_data", side_effect=fail_second_symbol):
            with self.assertRaises(RuntimeError):
                self.download("--batch-days", "2", end="20261204")
        self.assertEqual(driver.DbBarData.select().count(), 6)
        self.assertEqual({row.count for row in driver.DbBarOverview.select()}, {2})
        actual, expected = downloader.read_sqlite_counts(date(2026, 12, 1), date(2026, 12, 4))
        self.assertEqual(actual, {date(2026, 12, 1): 3, date(2026, 12, 2): 3})
        self.assertEqual(actual, expected)
        self.assertEqual(self.download(end="20261204"), ["20261203", "20261204"])

    def test_dry_run_and_empty_dates_never_mark_completion(self) -> None:
        self.assertEqual(self.download("--dry-run", "--max-days", "1"), ["20261201"])
        self.assertNotIn("a_share_daily_counts", self.database.db.get_tables())
        self.assertEqual(driver.DbBarData.select().count(), 0)
        self.empty.add("20261202")
        self.assertEqual(self.download(), ["20261201", "20261202", "20261203"])
        self.empty.clear()
        self.assertEqual(self.download(), ["20261202"])
        self.assertEqual(self.download(), [])

    def test_legacy_counts_compare_against_days_outside_requested_range(self) -> None:
        self.download()
        self.database.db.execute_sql("DROP TABLE a_share_daily_counts")
        driver.DbBarData.delete().where(
            (driver.DbBarData.datetime == "2026-12-02 00:00:00") & (driver.DbBarData.symbol == "600000")
        ).execute()
        self.assertEqual(self.download(start="20261202", end="20261202"), ["20261202"])
        self.assertEqual(self.download(), [])

    def test_isolated_legacy_day_needs_one_verified_download(self) -> None:
        self.download(end="20261201")
        self.database.db.execute_sql("DROP TABLE a_share_daily_counts")
        self.assertEqual(self.download(end="20261201"), ["20261201"])
        self.assertEqual(self.download(end="20261201"), [])

    def test_unexpected_trade_date_is_not_saved(self) -> None:
        with patch.object(self.api.pro_api.return_value, "daily", return_value=self.daily(
            "20261202", 0, 3, downloader.FIELDS
        )):
            with self.assertRaises(ValueError):
                self.download(end="20261201")
        self.assertEqual(driver.DbBarData.select().count(), 0)
        self.assertNotIn("a_share_daily_counts", self.database.db.get_tables())

    def test_all_pages_are_included_in_committed_count(self) -> None:
        with patch.object(downloader, "MAX_ROWS_PER_REQUEST", 2):
            self.assertEqual(self.download(end="20261201"), ["20261201", "20261201"])
        day = date(2026, 12, 1)
        self.assertEqual(downloader.read_sqlite_counts(day, day), ({day: 3}, {day: 3}))
