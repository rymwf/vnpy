"""Exercise the watchlist with temporary exports and an offscreen Qt window."""

import csv
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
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

    def wait_for_screening(self) -> None:
        deadline = monotonic() + 10
        while self.window.screening and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.01)
        self.app.processEvents()
        self.assertFalse(self.window.screening, self.window.screen_process.errorString())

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
        w.refresh()
        self.assertEqual(w.dates.currentText(), "2026-12-11")
        self.assertEqual(w.proxy.rowCount(), 1)
        w.dates.setCurrentText("2026-12-10")
        self.assertIn("没有符合", w.summary.text())
        self.assertEqual(w.proxy.rowCount(), 0)
        w.dates.setCurrentText("2026-12-11")
        self.assertEqual(w.proxy.rowCount(), 1)
        latest.write_text("rank,code\n1,600000.SSE\n", encoding="utf-8")
        w.refresh()
        self.assertIn("缺少字段", w.summary.text())
        self.assertEqual(w.proxy.rowCount(), 0)
        w.close()
        self.write_day("2026-12-14", ("000001.SZSE", 12.3, False))
        w.show()
        self.assertEqual(w.dates.currentText(), "2026-12-14")
        self.assertEqual(w.proxy.rowCount(), 1)

    def test_refresh_button_runs_screener_and_loads_new_export(self) -> None:
        w = self.window
        root = self.engine.directory
        self.engine.directory = root / "lab"
        script_path = root / "fake_screen.py"
        day = "2026-12-15"
        script_path.write_text(
            "import csv\n"
            "from pathlib import Path\n"
            f"fields = {CSV_FIELDS!r}\n"
            f"day = {day!r}\n"
            "row = dict.fromkeys(fields, '1')\n"
            "row.update(date=day, code='600000.SSE', rank='1', close='10.38')\n"
            "row['confirmed_at_latest_close_only'] = 'True'\n"
            "path = Path('lab') / f'short_hold_watchlist_{day}.csv'\n"
            "path.parent.mkdir(parents=True, exist_ok=True)\n"
            "with path.open('w', encoding='utf-8-sig', newline='') as stream:\n"
            "    writer = csv.DictWriter(stream, fieldnames=fields)\n"
            "    writer.writeheader()\n"
            "    writer.writerow(row)\n",
            encoding="utf-8",
        )

        with (
            patch("examples.veighna_trader.watchlist.ui.PROJECT_ROOT", root),
            patch("examples.veighna_trader.watchlist.ui.SCREEN_SCRIPT_PATH", script_path),
        ):
            w.refresh_button.click()
            self.assertFalse(w.refresh_button.isEnabled())
            self.wait_for_screening()

        self.assertTrue(w.refresh_button.isEnabled())
        self.assertEqual(w.dates.currentText(), day)
        self.assertEqual(w.proxy.rowCount(), 1)
        self.assertEqual(w.proxy.index(0, 1).data(), "600000.SSE")
        self.assertIn("选股完成", w.summary.text())

    def test_refresh_button_shows_screener_failure(self) -> None:
        w = self.window
        root = self.engine.directory
        script_path = root / "fake_screen.py"
        script_path.write_text(
            "import sys\nprint('screening failed', file=sys.stderr)\nsys.exit(2)\n",
            encoding="utf-8",
        )

        with (
            patch("examples.veighna_trader.watchlist.ui.PROJECT_ROOT", root),
            patch("examples.veighna_trader.watchlist.ui.SCREEN_SCRIPT_PATH", script_path),
        ):
            w.refresh_button.click()
            self.wait_for_screening()

        self.assertTrue(w.refresh_button.isEnabled())
        self.assertIn("重新选股失败", w.summary.text())
        self.assertIn("screening failed", w.summary.text())
