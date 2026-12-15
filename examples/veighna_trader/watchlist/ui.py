"""Display and refresh local A-share screening results."""

import csv
import sys
from math import isfinite
from pathlib import Path

from vnpy.event import EventEngine
from vnpy.trader.engine import MainEngine
from vnpy.trader.ui import QtCore, QtGui, QtWidgets, Qt

from . import APP_NAME, WatchlistEngine


CONFIRMED = "confirmed_at_latest_close_only"
COLUMNS = {
    "rank": "序号",
    "code": "股票代码",
    CONFIRMED: "收盘确认",
    "close": "收盘价",
    "gap_to_MA20_pct": "距 MA20\n(%)",
    "RSI14": "RSI14",
    "volume_vs_prior_5": "前5日均量\n倍数",
    "MA5": "MA5",
    "MA20": "MA20",
    "MA60": "MA60",
    "MA20_5d_change_pct": "MA20\n5日变化 (%)",
    "average_turnover_20d_CNY": "20日均额\n(亿元)",
    "shares_under_example_risk_and_limit": "模拟\n股数",
    "planned_loss_at_3pct_plus_estimated_cost_CNY": "计划亏损\n(元)",
}
CODE_COLUMN = list(COLUMNS).index("code")
STATUS_COLUMN = list(COLUMNS).index(CONFIRMED)
SORT_ROLE = Qt.ItemDataRole.UserRole
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCREEN_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "alpha_research" / "screen_short_hold.py"


def make_item(key: str, value: str) -> QtGui.QStandardItem:
    """Keep the numeric sort key separate from the formatted text."""
    if key == "code":
        item = QtGui.QStandardItem(value)
        item.setData(value, SORT_ROLE)
        return item
    if key == CONFIRMED:
        if value not in ("True", "False"):
            raise ValueError("收盘确认字段有误")
        confirmed = value == "True"
        item = QtGui.QStandardItem("已确认" if confirmed else "观察")
        item.setData(confirmed, SORT_ROLE)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        if confirmed:
            item.setBackground(QtGui.QColor("#14675d"))
            item.setForeground(QtGui.QColor("#ffffff"))
        return item

    try:
        number = float(value)
    except ValueError as exc:
        raise ValueError(f"{COLUMNS[key]} 缺少有效数值") from exc
    if not isfinite(number):
        raise ValueError(f"{COLUMNS[key]} 缺少有效数值")
    if key == "average_turnover_20d_CNY":
        value = f"{number / 1e8:.2f}"
    elif key in ("MA5", "MA20", "MA60"):
        value = f"{number:.3f}"
    elif key not in ("rank", "shares_under_example_risk_and_limit"):
        value = f"{number:.2f}"
    item = QtGui.QStandardItem(value)
    item.setData(number, SORT_ROLE)
    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return item


class WatchlistFilter(QtCore.QSortFilterProxyModel):
    confirmed_only = False

    def filterAcceptsRow(self, row: int, parent: QtCore.QModelIndex) -> bool:
        if self.confirmed_only:
            status = self.sourceModel().index(row, STATUS_COLUMN, parent)
            if not status.data(SORT_ROLE):
                return False
        return super().filterAcceptsRow(row, parent)


class WatchlistWidget(QtWidgets.QWidget):
    def __init__(self, main_engine: MainEngine, event_engine: EventEngine) -> None:
        super().__init__()
        self.engine: WatchlistEngine = main_engine.get_engine(APP_NAME)
        self.confirmed_count = 0
        self.message = ""
        self.setWindowTitle("选股结果")
        screen = self.screen().availableGeometry()
        self.resize(min(1560, screen.width() - 40), min(710, screen.height() - 80))

        self.dates = QtWidgets.QComboBox()
        self.dates.setMinimumWidth(150)
        self.search = QtWidgets.QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索股票代码或交易所")
        self.search.setMaximumWidth(320)
        self.confirmed = QtWidgets.QCheckBox("只看收盘确认")
        self.refresh_button = QtWidgets.QPushButton("刷新并重新选股")
        self.refresh_button.setToolTip("根据本地日线重新选股，完成后载入最新名单")
        self.summary = QtWidgets.QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setToolTip(str(self.engine.directory))
        self.screen_process = QtCore.QProcess(self)
        self.screen_process.readyReadStandardOutput.connect(self._read_screen_output)
        self.screen_process.readyReadStandardError.connect(self._read_screen_output)
        self.screen_process.finished.connect(self._screen_finished)
        self.screen_process.errorOccurred.connect(self._screen_error)
        self.screen_output = ""
        self.screening = False

        controls = QtWidgets.QHBoxLayout()
        controls.setSpacing(12)
        controls.addWidget(QtWidgets.QLabel("筛选日期"))
        controls.addWidget(self.dates)
        controls.addWidget(self.search, 1)
        controls.addWidget(self.confirmed)
        controls.addStretch()
        controls.addWidget(self.refresh_button)

        self.model = QtGui.QStandardItemModel(self)
        self.model.setHorizontalHeaderLabels(list(COLUMNS.values()))
        self.proxy = WatchlistFilter(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setSortRole(SORT_ROLE)
        self.proxy.setFilterKeyColumn(CODE_COLUMN)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.table = QtWidgets.QTableView()
        self.table.setModel(self.proxy)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.horizontalHeader().setMinimumSectionSize(64)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.setHorizontalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(12)
        layout.addLayout(controls)
        layout.addWidget(self.summary)
        layout.addWidget(self.table, 1)
        layout.addWidget(QtWidgets.QLabel("历史收盘数据   ·   序号沿用选股脚本的排序   ·   股数与亏损为模拟值"))

        self.dates.currentTextChanged.connect(self.load_day)
        self.refresh_button.clicked.connect(self.start_screening)
        self.search.textChanged.connect(self.apply_filter)
        self.confirmed.toggled.connect(self.apply_filter)

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        if not event.spontaneous():
            self.refresh()

    def refresh(self) -> None:
        with QtCore.QSignalBlocker(self.dates):
            self.dates.clear()
            self.dates.addItems(self.engine.dates())
        self.load_day(self.dates.currentText())

    def start_screening(self) -> None:
        """Run the local screener without blocking the trader window."""
        if self.screening:
            return

        self.screening = True
        self.screen_output = ""
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText("正在重新选股…")
        self.message = "正在根据本地日线重新选股，请稍候。"
        self.apply_filter()
        self.screen_process.setWorkingDirectory(str(PROJECT_ROOT))
        self.screen_process.start(sys.executable, ["-X", "utf8", str(SCREEN_SCRIPT_PATH)])

    def _read_screen_output(self) -> None:
        output = bytes(self.screen_process.readAllStandardOutput()).decode("utf-8", errors="replace")
        errors = bytes(self.screen_process.readAllStandardError()).decode("utf-8", errors="replace")
        self.screen_output += output + errors

    def _screen_finished(self, exit_code: int, exit_status: QtCore.QProcess.ExitStatus) -> None:
        if not self.screening:
            return

        self._read_screen_output()
        self._finish_screening()
        if exit_code != 0 or exit_status != QtCore.QProcess.ExitStatus.NormalExit:
            detail = self.screen_output.strip()[-1000:]
            self.message = "重新选股失败，请检查本地日线和数据库配置。"
            if detail:
                self.message += f"\n{detail}"
            self.apply_filter()
            return

        self.refresh()
        if self.dates.currentText() and self.message in ("", "本次筛选没有符合条件的股票。"):
            self.message = (
                f"选股完成，已载入 {self.dates.currentText()} 名单。"
                f"候选 {self.model.rowCount()} 只，收盘确认 {self.confirmed_count} 只。"
            )
            self.apply_filter()

    def _screen_error(self, error: QtCore.QProcess.ProcessError) -> None:
        if error != QtCore.QProcess.ProcessError.FailedToStart or not self.screening:
            return

        self._finish_screening()
        self.message = f"无法启动选股程序。{self.screen_process.errorString()}"
        self.apply_filter()

    def _finish_screening(self) -> None:
        self.screening = False
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText("刷新并重新选股")

    def load_day(self, day: str) -> None:
        self.model.removeRows(0, self.model.rowCount())
        self.confirmed_count = 0
        self.message = ""
        if not day:
            self.message = "尚无选股名单。点击“刷新并重新选股”即可生成名单。"
        else:
            try:
                rows = self.engine.read(day, list(COLUMNS))
                items = [[make_item(key, row[key]) for key in COLUMNS] for row in rows]
            except (OSError, csv.Error, ValueError) as exc:
                self.message = f"无法读取 {day} 名单，请检查 CSV 后重试。{exc}"
            else:
                for cells in items:
                    self.model.appendRow(cells)
                self.confirmed_count = sum(row[CONFIRMED] == "True" for row in rows)
                if not rows:
                    self.message = "本次筛选没有符合条件的股票。"
        self.apply_filter()
        self.table.resizeColumnsToContents()
        self.table.scrollToTop()

    def apply_filter(self) -> None:
        self.proxy.confirmed_only = self.confirmed.isChecked()
        self.proxy.setFilterFixedString(self.search.text().strip())
        self.proxy.invalidateRowsFilter()
        total, shown = self.model.rowCount(), self.proxy.rowCount()
        counts = f"候选 {total} 只   ·   收盘确认 {self.confirmed_count} 只   ·   当前显示 {shown} 只"
        self.summary.setText(self.message or counts)
