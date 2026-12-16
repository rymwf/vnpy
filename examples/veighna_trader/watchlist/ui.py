"""Display local and DSA stock-screening results in VeighNa Trader."""

import csv
import os
import sys
import uuid
from math import isfinite
from pathlib import Path
from threading import Event

from vnpy.event import EventEngine
from vnpy.trader.engine import MainEngine
from vnpy.trader.ui import QtCore, QtGui, QtWidgets, Qt

from . import APP_NAME, WatchlistEngine
from .dsa_client import DsaApiClient, DsaApiError, DsaAuthenticationRequired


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
DSA_COLUMNS = {
    "rank": "序号",
    "code": "股票代码",
    "name": "名称",
    "score": "最终分",
    "screen_score": "因子分",
    "price": "现价",
    "change_pct": "涨跌幅 (%)",
    "industry": "行业",
    "risk_level": "风险等级",
    "risk_summary": "风险摘要",
    "risk_flags": "风险标记",
    "factor_scores": "因子明细",
    "reason": "筛选理由",
}
CODE_COLUMN = list(COLUMNS).index("code")
STATUS_COLUMN = list(COLUMNS).index(CONFIRMED)
SORT_ROLE = Qt.ItemDataRole.UserRole
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCREEN_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "alpha_research" / "screen_short_hold.py"
DEFAULT_DSA_URL = "http://127.0.0.1:8000"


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


def make_dsa_item(key: str, value: object) -> QtGui.QStandardItem:
    """Format one DSA candidate field while preserving sortable numbers."""
    item = QtGui.QStandardItem()
    if value is None:
        item.setText("—")
        item.setData(None, SORT_ROLE)
        return item

    if key == "factor_scores" and isinstance(value, dict):
        parts = []
        for factor, score in sorted(value.items()):
            try:
                parts.append(f"{factor} {float(score):.0f}")
            except (TypeError, ValueError, OverflowError):
                continue
        text = " · ".join(parts) or "—"
        item.setText(text)
        item.setToolTip(text)
        item.setData(text, SORT_ROLE)
        return item
    if isinstance(value, (list, tuple)):
        text = "、".join(str(part) for part in value if part not in (None, "")) or "—"
        item.setText(text)
        item.setToolTip(text)
        item.setData(text, SORT_ROLE)
        return item

    if key in {"rank", "score", "screen_score", "price", "change_pct"}:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            item.setText("—")
            item.setData(None, SORT_ROLE)
            return item
        if not isfinite(number):
            item.setText("—")
            item.setData(None, SORT_ROLE)
            return item
        if key == "price":
            text = f"{number:.3f}"
        elif key == "change_pct":
            text = f"{number:.2f}%"
        elif key == "rank":
            text = str(int(number))
        else:
            text = f"{number:.2f}"
        item.setText(text)
        item.setData(number, SORT_ROLE)
        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return item

    text = str(value).strip() or "—"
    item.setText(text)
    item.setToolTip(text)
    item.setData(text, SORT_ROLE)
    return item


class DsaScreeningWorker(QtCore.QThread):
    """Run DSA API work away from the trader's GUI thread."""

    succeeded: QtCore.Signal = QtCore.Signal(str, object)
    failed: QtCore.Signal = QtCore.Signal(str)
    authentication_required: QtCore.Signal = QtCore.Signal()
    progress: QtCore.Signal = QtCore.Signal(str)

    def __init__(
        self,
        action: str,
        base_url: str,
        *,
        strategy_id: str = "",
        max_results: int = 20,
        variant_seed: str = "",
        password: str = "",
        parent: QtCore.QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.action = action
        self.base_url = base_url
        self.strategy_id = strategy_id
        self.max_results = max_results
        self.variant_seed = variant_seed
        self.password = password
        self.cancel_event = Event()

    def cancel(self) -> None:
        """Stop after the current HTTP request returns."""
        self.cancel_event.set()
        self.requestInterruption()

    def run(self) -> None:
        try:
            client = DsaApiClient(
                self.base_url,
                password=self.password,
                cancel_event=self.cancel_event,
            )
            if self.action == "strategies":
                payload: object = client.fetch_strategies()
            elif self.action == "screen":
                payload = client.run_screening(
                    self.strategy_id,
                    max_results=self.max_results,
                    variant_seed=self.variant_seed,
                    progress_callback=self.progress.emit,
                )
            else:
                raise DsaApiError(f"未知的 DSA 请求类型 {self.action}")
            if self.cancel_event.is_set():
                raise DsaApiError("DSA 请求已取消。")
        except DsaAuthenticationRequired:
            self.authentication_required.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.succeeded.emit(self.action, payload)


class WatchlistFilter(QtCore.QSortFilterProxyModel):
    confirmed_only = False
    search_columns = (CODE_COLUMN,)

    def filterAcceptsRow(self, row: int, parent: QtCore.QModelIndex) -> bool:
        if self.confirmed_only:
            status = self.sourceModel().index(row, STATUS_COLUMN, parent)
            if not status.data(SORT_ROLE):
                return False

        expression = self.filterRegularExpression()
        if not expression.pattern():
            return True
        model = self.sourceModel()
        return any(
            expression.match(str(model.index(row, column, parent).data() or "")).hasMatch()
            for column in self.search_columns
        )


class WatchlistWidget(QtWidgets.QWidget):
    def __init__(self, main_engine: MainEngine, event_engine: EventEngine) -> None:
        super().__init__()
        self.engine: WatchlistEngine = main_engine.get_engine(APP_NAME)
        self.confirmed_count = 0
        self.message = ""
        self.screening = False
        self.dsa_worker: DsaScreeningWorker | None = None
        self.dsa_password = ""
        self.close_after_dsa_worker = False
        self.dsa_strategy_items: list[dict[str, object]] = []
        self.dsa_loaded_url = ""
        self.dsa_auth_request: tuple[str, str, str, int] | None = None
        self.setWindowTitle("选股结果")
        screen = self.screen().availableGeometry()
        self.resize(min(1560, screen.width() - 40), min(710, screen.height() - 80))

        self.mode = QtWidgets.QComboBox()
        self.mode.addItem("本地短线筛选", "local")
        self.mode.addItem("DSA 选股", "dsa")
        self.date_label = QtWidgets.QLabel("筛选日期")
        self.dates = QtWidgets.QComboBox()
        self.dates.setMinimumWidth(150)
        self.dsa_runs_label = QtWidgets.QLabel("运行记录")
        self.dsa_runs = QtWidgets.QComboBox()
        self.dsa_runs.setMinimumWidth(220)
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

        settings = QtCore.QSettings("VeighNa", APP_NAME)
        self.dsa_variant_seed = uuid.uuid4().hex
        configured_url = str(os.getenv("DSA_API_BASE_URL") or settings.value("dsa_api_base_url", DEFAULT_DSA_URL))
        self.dsa_url = QtWidgets.QLineEdit(configured_url)
        self.dsa_url.setMinimumWidth(220)
        self.dsa_url.setPlaceholderText(DEFAULT_DSA_URL)
        self.dsa_strategies = QtWidgets.QComboBox()
        self.dsa_strategies.setMinimumWidth(210)
        self.dsa_max_results = QtWidgets.QSpinBox()
        self.dsa_max_results.setRange(1, 100)
        self.dsa_max_results.setValue(20)
        self.dsa_url_label = QtWidgets.QLabel("DSA 地址")
        self.dsa_strategy_label = QtWidgets.QLabel("策略")
        self.dsa_max_results_label = QtWidgets.QLabel("返回数量")

        dsa_controls = QtWidgets.QHBoxLayout()
        dsa_controls.setSpacing(10)
        dsa_controls.addWidget(self.dsa_url_label)
        dsa_controls.addWidget(self.dsa_url, 1)
        dsa_controls.addWidget(self.dsa_strategy_label)
        dsa_controls.addWidget(self.dsa_strategies)
        dsa_controls.addWidget(self.dsa_max_results_label)
        dsa_controls.addWidget(self.dsa_max_results)
        self.dsa_controls_widget = QtWidgets.QWidget()
        self.dsa_controls_widget.setLayout(dsa_controls)

        controls = QtWidgets.QHBoxLayout()
        controls.setSpacing(12)
        controls.addWidget(QtWidgets.QLabel("数据源"))
        controls.addWidget(self.mode)
        controls.addWidget(self.date_label)
        controls.addWidget(self.dates)
        controls.addWidget(self.dsa_runs_label)
        controls.addWidget(self.dsa_runs)
        controls.addWidget(self.search, 1)
        controls.addWidget(self.confirmed)
        controls.addWidget(self.refresh_button)

        self.screen_process = QtCore.QProcess(self)
        self.screen_process.readyReadStandardOutput.connect(self._read_screen_output)
        self.screen_process.readyReadStandardError.connect(self._read_screen_output)
        self.screen_process.finished.connect(self._screen_finished)
        self.screen_process.errorOccurred.connect(self._screen_error)
        self.screen_output = ""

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
        self.footer = QtWidgets.QLabel()

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(10)
        layout.addLayout(controls)
        layout.addWidget(self.dsa_controls_widget)
        layout.addWidget(self.summary)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.footer)

        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.dates.currentTextChanged.connect(self.load_day)
        self.dsa_runs.currentIndexChanged.connect(self._dsa_run_changed)
        self.refresh_button.clicked.connect(self.start_screening)
        self.search.textChanged.connect(self.apply_filter)
        self.confirmed.toggled.connect(self.apply_filter)
        self.dsa_url.editingFinished.connect(self._dsa_url_changed)
        self._update_mode_controls()
        self.refresh()

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        if not event.spontaneous():
            self.refresh()

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        worker = self.dsa_worker
        if worker is not None and worker.isRunning():
            self.close_after_dsa_worker = True
            worker.cancel()
            self.message = "正在停止本地等待，DSA 已接收的任务可能继续运行。完成后关闭窗口。"
            self.apply_filter()
            event.ignore()
            return
        event.accept()

    def refresh(self) -> None:
        self._refresh_local_dates()
        self._refresh_dsa_runs()
        if self._is_dsa_mode():
            self.load_dsa_run(self.dsa_runs.currentData())
        else:
            self.load_day(self.dates.currentText())

    def _refresh_local_dates(self) -> None:
        with QtCore.QSignalBlocker(self.dates):
            self.dates.clear()
            self.dates.addItems(self.engine.dates())

    def _refresh_dsa_runs(self, preferred_key: str = "") -> None:
        current_key = preferred_key or str(self.dsa_runs.currentData() or "")
        runs = self.engine.dsa_runs()
        with QtCore.QSignalBlocker(self.dsa_runs):
            self.dsa_runs.clear()
            for run in runs:
                self.dsa_runs.addItem(run["label"], run["key"])
            index = self.dsa_runs.findData(current_key) if current_key else -1
            self.dsa_runs.setCurrentIndex(index if index >= 0 else (0 if runs else -1))

    def _is_dsa_mode(self) -> bool:
        return self.mode.currentData() == "dsa"

    def _mode_changed(self, _index: int) -> None:
        self._update_mode_controls()
        if self._is_dsa_mode():
            self.load_dsa_run(self.dsa_runs.currentData())
            if not self.dsa_strategies.count() or self.dsa_loaded_url != self._current_dsa_url():
                self._load_dsa_strategies()
        else:
            self.load_day(self.dates.currentText())

    def _update_mode_controls(self) -> None:
        is_dsa = self._is_dsa_mode()
        self.date_label.setVisible(not is_dsa)
        self.dates.setVisible(not is_dsa)
        self.dsa_runs_label.setVisible(is_dsa)
        self.dsa_runs.setVisible(is_dsa)
        self.confirmed.setVisible(not is_dsa)
        self.dsa_controls_widget.setVisible(is_dsa)
        self.refresh_button.setText("运行 DSA 选股" if is_dsa else "刷新并重新选股")
        self.refresh_button.setToolTip(
            "调用 DSA 选股 API 并保存本次运行结果" if is_dsa
            else "根据本地日线重新选股，完成后载入最新名单"
        )
        self.search.setPlaceholderText("搜索股票代码或名称" if is_dsa else "搜索股票代码或交易所")
        self.footer.setText(
            "DSA 排名和风险信息来自服务端，候选名单不包含下单操作。"
            if is_dsa
            else "历史收盘数据   ·   序号沿用选股脚本的排序   ·   股数与亏损为模拟值"
        )

    def _current_dsa_url(self) -> str:
        return self.dsa_url.text().strip().rstrip("/")

    def _dsa_url_changed(self) -> None:
        url = self._current_dsa_url()
        QtCore.QSettings("VeighNa", APP_NAME).setValue("dsa_api_base_url", url)
        if url != self.dsa_loaded_url:
            self.dsa_password = ""
            self.dsa_strategies.clear()
            self.dsa_strategy_items = []
            self.dsa_loaded_url = ""
            if self._is_dsa_mode():
                self._load_dsa_strategies()

    def _load_dsa_strategies(self) -> None:
        if not self._current_dsa_url():
            self.message = "请填写 DSA API 地址。"
            self.apply_filter()
            return
        self._start_dsa_worker("strategies")

    def _start_dsa_worker(
        self,
        action: str,
        *,
        password: str | None = None,
    ) -> None:
        if self.screening:
            return
        strategy_id = str(self.dsa_strategies.currentData() or "") if action == "screen" else ""
        worker = DsaScreeningWorker(
            action,
            self._current_dsa_url(),
            strategy_id=strategy_id,
            max_results=self.dsa_max_results.value(),
            variant_seed=self.dsa_variant_seed,
            password=self.dsa_password if password is None else password,
            parent=self,
        )
        self.dsa_worker = worker
        worker.succeeded.connect(self._dsa_succeeded)
        worker.failed.connect(self._dsa_failed)
        worker.authentication_required.connect(self._dsa_authentication_required)
        worker.progress.connect(self._dsa_progress)
        worker.finished.connect(self._dsa_worker_finished)
        self.screening = True
        self.refresh_button.setEnabled(False)
        self.mode.setEnabled(False)
        self.dsa_url.setEnabled(False)
        self.dsa_strategies.setEnabled(False)
        self.dsa_max_results.setEnabled(False)
        self.refresh_button.setText("正在连接 DSA…" if action == "strategies" else "正在运行 DSA…")
        self.message = "正在连接 DSA 并读取策略目录…" if action == "strategies" else "正在提交 DSA 选股任务…"
        self.apply_filter()
        worker.start()

    def _dsa_authentication_required(self) -> None:
        worker = self.dsa_worker
        if worker is None:
            return
        self.dsa_auth_request = (
            worker.action,
            worker.base_url,
            worker.strategy_id,
            worker.max_results,
        )

    def _prompt_dsa_authentication(self, request: tuple[str, str, str, int]) -> None:
        action, base_url, strategy_id, max_results = request
        password, accepted = QtWidgets.QInputDialog.getText(
            self,
            "DSA 管理员登录",
            "DSA 已启用管理员认证，请输入登录密码。密码只保留在当前程序内存中。",
            QtWidgets.QLineEdit.EchoMode.Password,
        )
        if accepted and password.strip():
            self.dsa_password = password
            self.dsa_url.setText(base_url)
            if strategy_id and self.dsa_strategies.count():
                index = self.dsa_strategies.findData(strategy_id)
                if index >= 0:
                    self.dsa_strategies.setCurrentIndex(index)
            self.dsa_max_results.setValue(max_results)
            self._start_dsa_worker(action, password=password)
        else:
            self.message = "DSA 需要管理员登录，已取消本次请求。"
            self.apply_filter()

    def _dsa_worker_finished(self) -> None:
        worker = self.dsa_worker
        self.dsa_worker = None
        if worker is not None:
            worker.deleteLater()

        if self.close_after_dsa_worker:
            self.close_after_dsa_worker = False
            self.dsa_auth_request = None
            self.close()
            return

        auth_request = self.dsa_auth_request
        self.dsa_auth_request = None

        self.screening = False
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText("运行 DSA 选股")
        self.mode.setEnabled(True)
        self.dsa_url.setEnabled(True)
        self.dsa_strategies.setEnabled(self.dsa_strategies.count() > 0)
        self.dsa_max_results.setEnabled(True)
        if auth_request is not None:
            self._prompt_dsa_authentication(auth_request)

    def _dsa_succeeded(self, action: str, payload: object) -> None:
        if self.close_after_dsa_worker:
            return
        if action == "strategies":
            if not isinstance(payload, list):
                self._dsa_failed("DSA 策略目录格式无效。")
                return
            previous_id = str(self.dsa_strategies.currentData() or "")
            self.dsa_strategy_items = [item for item in payload if isinstance(item, dict)]
            self.dsa_loaded_url = self._current_dsa_url()
            with QtCore.QSignalBlocker(self.dsa_strategies):
                self.dsa_strategies.clear()
                for strategy in self.dsa_strategy_items:
                    strategy_id = str(strategy.get("id") or "")
                    strategy_name = str(strategy.get("name") or strategy.get("title") or strategy_id)
                    self.dsa_strategies.addItem(f"{strategy_name} ({strategy_id})", strategy_id)
                selected_index = self.dsa_strategies.findData(previous_id) if previous_id else -1
                if selected_index < 0:
                    selected_index = self.dsa_strategies.findData("dual_low")
                self.dsa_strategies.setCurrentIndex(selected_index if selected_index >= 0 else 0)
            self.message = f"已连接 DSA，加载 {len(self.dsa_strategy_items)} 个选股策略。"
            self.apply_filter()
            return

        if action != "screen" or not isinstance(payload, dict):
            self._dsa_failed("DSA 选股结果格式无效。")
            return
        worker = self.dsa_worker
        strategy_id = worker.strategy_id if worker is not None else ""
        strategy = next(
            (item for item in self.dsa_strategy_items if str(item.get("id")) == strategy_id),
            {},
        )
        strategy_name = str(strategy.get("name") or strategy.get("title") or strategy_id)
        try:
            key = self.engine.save_dsa_run(
                payload,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
            )
        except (OSError, TypeError, ValueError) as exc:
            self._dsa_failed(f"无法保存 DSA 选股结果。{exc}")
            return
        self._refresh_dsa_runs(preferred_key=key)
        self.load_dsa_run(key)

    def _dsa_failed(self, message: str) -> None:
        if self.close_after_dsa_worker:
            return
        if "管理员登录失败" in message:
            self.dsa_password = ""
        self.message = f"DSA 选股失败。{message}"
        self.apply_filter()

    def _dsa_progress(self, message: str) -> None:
        if self.close_after_dsa_worker:
            return
        self.message = message
        self.apply_filter()

    def _dsa_run_changed(self, _index: int) -> None:
        if self._is_dsa_mode():
            self.load_dsa_run(self.dsa_runs.currentData())

    def load_dsa_run(self, key: object) -> None:
        self.model.removeRows(0, self.model.rowCount())
        self.confirmed_count = 0
        self.model.setHorizontalHeaderLabels(list(DSA_COLUMNS.values()))
        if not key:
            self.message = "尚无 DSA 选股记录。连接 DSA 后选择策略并运行选股。"
            self.apply_filter()
            return

        try:
            saved = self.engine.read_dsa_run(str(key))
            response = saved["response"]
            candidates = response["candidates"]
            items = [
                [make_dsa_item(field, candidate.get(field)) for field in DSA_COLUMNS]
                for candidate in candidates
                if isinstance(candidate, dict)
            ]
        except (OSError, csv.Error, ValueError, TypeError, KeyError) as exc:
            self.message = f"无法读取 DSA 选股记录。{exc}"
            self.apply_filter()
            return

        for cells in items:
            self.model.appendRow(cells)
        strategy_name = str(saved.get("strategy_name") or saved.get("strategy_id") or "DSA")
        run_time = str(saved.get("created_at") or "")
        source = str(response.get("snapshot_source") or "未知行情源")
        ranking = str(response.get("ranking_mode") or "factor")
        warnings = response.get("warnings") or response.get("degradation") or []
        warning_text = ""
        if isinstance(warnings, list) and warnings:
            warning_text = f" · 提示 {len(warnings)} 项"
        variant_text = ""
        if response.get("result_variant_applied"):
            try:
                rotated_slots = int(response.get("result_variant_rotated_slots") or 0)
            except (TypeError, ValueError, OverflowError):
                rotated_slots = 0
            if rotated_slots:
                variant_text = f" · 近分候选轮换 {rotated_slots} 位"
        self.message = (
            f"{strategy_name} · {run_time} · 候选 {len(items)} 只 · 行情源 {source} · 排序 {ranking}"
            f"{variant_text}{warning_text}"
        )
        self.apply_filter()
        self.table.resizeColumnsToContents()
        self.table.scrollToTop()

    def start_screening(self) -> None:
        if self.screening:
            return
        if self._is_dsa_mode():
            if not self.dsa_strategies.count() or self.dsa_loaded_url != self._current_dsa_url():
                self._load_dsa_strategies()
                return
            if not self.dsa_strategies.currentData():
                self.message = "请先选择一个 DSA 策略。"
                self.apply_filter()
                return
            self._start_dsa_worker("screen")
            return

        self._start_local_screening()

    def _start_local_screening(self) -> None:
        self.screening = True
        self.screen_output = ""
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText("正在重新选股…")
        self.mode.setEnabled(False)
        self.message = "正在根据本地日线重新选股，请稍候。"
        self.apply_filter()
        self.screen_process.setWorkingDirectory(str(PROJECT_ROOT))
        self.screen_process.start(sys.executable, ["-X", "utf8", str(SCREEN_SCRIPT_PATH)])

    def _read_screen_output(self) -> None:
        output = bytes(self.screen_process.readAllStandardOutput()).decode("utf-8", errors="replace")
        errors = bytes(self.screen_process.readAllStandardError()).decode("utf-8", errors="replace")
        self.screen_output += output + errors

    def _screen_finished(self, exit_code: int, exit_status: QtCore.QProcess.ExitStatus) -> None:
        if not self.screening or self._is_dsa_mode():
            return

        self._read_screen_output()
        self._finish_local_screening()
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
        if error != QtCore.QProcess.ProcessError.FailedToStart or not self.screening or self._is_dsa_mode():
            return

        self._finish_local_screening()
        self.message = f"无法启动选股程序。{self.screen_process.errorString()}"
        self.apply_filter()

    def _finish_local_screening(self) -> None:
        self.screening = False
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText("刷新并重新选股")
        self.mode.setEnabled(True)

    def load_day(self, day: str) -> None:
        if self._is_dsa_mode():
            return
        self.model.removeRows(0, self.model.rowCount())
        self.model.setHorizontalHeaderLabels(list(COLUMNS.values()))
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
        is_dsa = self._is_dsa_mode()
        self.proxy.confirmed_only = not is_dsa and self.confirmed.isChecked()
        self.proxy.search_columns = (CODE_COLUMN, CODE_COLUMN + 1) if is_dsa else (CODE_COLUMN,)
        self.proxy.setFilterFixedString(self.search.text().strip())
        self.proxy.invalidateRowsFilter()
        total, shown = self.model.rowCount(), self.proxy.rowCount()
        if is_dsa:
            counts = f"DSA 候选 {total} 只   ·   当前显示 {shown} 只"
        else:
            counts = f"候选 {total} 只   ·   收盘确认 {self.confirmed_count} 只   ·   当前显示 {shown} 只"
        self.summary.setText(self.message or counts)
