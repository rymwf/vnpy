"""Read saved short-hold screening results in VeighNa Trader."""

import csv
from datetime import date
from pathlib import Path

from vnpy.event import EventEngine
from vnpy.trader import ui as trader_ui
from vnpy.trader.app import BaseApp
from vnpy.trader.engine import BaseEngine, MainEngine
from vnpy.trader.utility import get_icon_path


APP_NAME = "ShortHoldWatchlist"
PREFIX = "short_hold_watchlist_"
# MainEngine changes the working directory to TRADER_DIR during startup.
LAB_DIR = Path(__file__).resolve().parents[3] / "lab"


class WatchlistEngine(BaseEngine):
    """Locate dated exports independently of the trading session."""

    def __init__(self, main_engine: MainEngine, event_engine: EventEngine) -> None:
        super().__init__(main_engine, event_engine, APP_NAME)
        self.directory = LAB_DIR

    def dates(self) -> list[str]:
        days = []
        for path in self.directory.glob(f"{PREFIX}????-??-??.csv"):
            day = path.stem.removeprefix(PREFIX)
            try:
                if date.fromisoformat(day).isoformat() == day and path.is_file():
                    days.append(day)
            except ValueError:
                continue
        return sorted(days, reverse=True)

    def read(self, day: str, columns: list[str]) -> list[dict[str, str]]:
        path = self.directory / f"{PREFIX}{day}.csv"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            missing = [key for key in ["date", *columns] if key not in (reader.fieldnames or [])]
            if missing:
                raise ValueError(f"名单缺少字段 {'、'.join(missing)}")
            rows = []
            for row in reader:
                if row["date"] != day:
                    raise ValueError(f"第 {reader.line_num} 行的筛选日期与文件名不一致")
                if None in row or None in row.values():
                    raise ValueError(f"第 {reader.line_num} 行的字段数量有误")
                rows.append(row)
            return rows


class WatchlistApp(BaseApp):
    app_name = APP_NAME
    app_module = __module__
    app_path = Path(__file__).parent
    display_name = "选股结果"
    engine_class = WatchlistEngine
    widget_name = "WatchlistWidget"
    icon_name = get_icon_path(trader_ui.__file__, "contract.ico")
