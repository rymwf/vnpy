"""Exercise the watchlist with temporary exports and an offscreen Qt window."""

import csv
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from examples.alpha_research.screen_short_hold import CSV_FIELDS
from examples.veighna_trader.watchlist import WatchlistEngine
from examples.veighna_trader.watchlist.ui import COLUMNS, CONFIRMED, WatchlistWidget
from vnpy.trader.ui import Qt, QtWidgets


class WatchlistTest(TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        main = Mock()
        self.engine = WatchlistEngine(main, Mock())
        self.engine.directory = Path(directory.name)
        main.get_engine.return_value = self.engine
        self.window = WatchlistWidget(main, Mock())
        self.addCleanup(self.window.close)

    def write_day(self, day: str, *stocks: tuple[str, float, bool]) -> Path:
        path = self.engine.directory / f"short_hold_watchlist_{day}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, CSV_FIELDS)
            writer.writeheader()
            for rank, (code, price, confirmed) in enumerate(stocks, start=1):
                row = dict.fromkeys(CSV_FIELDS, "1")
                row.update(date=day, code=code, rank=str(rank), close=str(price))
                row[CONFIRMED] = str(confirmed)
                writer.writerow(row)
        return path

    def test_numeric_sort_and_combined_filters(self) -> None:
        self.write_day("2026-12-11", ("600000.SSE", 10.38, True), ("000001.SZSE", 9.2, False))
        w = self.window
        w.show()
        self.assertEqual(w.proxy.rowCount(), 2)
        for key in ("code", "close"):
            w.table.sortByColumn(list(COLUMNS).index(key), Qt.SortOrder.AscendingOrder)
            self.assertEqual(w.proxy.index(0, 1).data(), "000001.SZSE")
        w.confirmed.click()
        self.assertEqual(w.proxy.rowCount(), 1)
        self.assertEqual(w.proxy.index(0, 1).data(), "600000.SSE")
        w.search.setText("szse")
        self.assertEqual(w.proxy.rowCount(), 0)
        w.confirmed.click()
        self.assertEqual(w.proxy.rowCount(), 1)
        self.assertEqual(w.proxy.index(0, 1).data(), "000001.SZSE")

    def test_refresh_dates_empty_and_invalid_exports(self) -> None:
        w = self.window
        w.show()
        self.assertIn("尚无", w.summary.text())
        self.write_day("2026-12-10")
        latest = self.write_day("2026-12-11", ("600000.SSE", 10.38, True))
        w.refresh_button.click()
        self.assertEqual(w.dates.currentText(), "2026-12-11")
        self.assertEqual(w.proxy.rowCount(), 1)
        w.dates.setCurrentText("2026-12-10")
        self.assertIn("没有符合", w.summary.text())
        self.assertEqual(w.proxy.rowCount(), 0)
        w.dates.setCurrentText("2026-12-11")
        self.assertEqual(w.proxy.rowCount(), 1)
        latest.write_text("rank,code\n1,600000.SSE\n", encoding="utf-8")
        w.refresh_button.click()
        self.assertIn("缺少字段", w.summary.text())
        self.assertEqual(w.proxy.rowCount(), 0)
        w.close()
        self.write_day("2026-12-14", ("000001.SZSE", 12.3, False))
        w.show()
        self.assertEqual(w.dates.currentText(), "2026-12-14")
        self.assertEqual(w.proxy.rowCount(), 1)
