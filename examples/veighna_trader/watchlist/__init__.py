"""Read saved short-hold screening results in VeighNa Trader."""

import csv
import json
import re
import uuid
from datetime import date, datetime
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

    @property
    def dsa_directory(self) -> Path:
        """Return the directory used for DSA screening run snapshots."""
        return self.directory / "dsa_screening_runs"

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

    def save_dsa_run(
        self,
        response: dict[str, object],
        *,
        strategy_id: str,
        strategy_name: str,
    ) -> str:
        """Persist the complete DSA response so its context remains reviewable."""
        if not isinstance(response.get("candidates"), list):
            raise ValueError("DSA 返回结果缺少 candidates 列表")

        self.dsa_directory.mkdir(parents=True, exist_ok=True)
        created_at = datetime.now().astimezone().isoformat(timespec="seconds")
        safe_strategy = re.sub(r"[^A-Za-z0-9_-]+", "_", strategy_id).strip("_") or "strategy"
        suffix = uuid.uuid4().hex[:8]
        timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
        filename = f"dsa_screening_{timestamp}_{safe_strategy}_{suffix}.json"
        payload = {
            "created_at": created_at,
            "strategy_id": strategy_id,
            "strategy_name": strategy_name,
            "response": response,
        }
        target = self.dsa_directory / filename
        temporary = target.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
        temporary.replace(target)
        return filename

    def dsa_runs(self) -> list[dict[str, str]]:
        """List saved DSA screening runs, newest first."""
        if not self.dsa_directory.is_dir():
            return []

        runs: list[dict[str, str]] = []
        for path in self.dsa_directory.glob("dsa_screening_*.json"):
            try:
                with path.open(encoding="utf-8") as stream:
                    payload = json.load(stream)
                response = payload.get("response") if isinstance(payload, dict) else None
                if not isinstance(response, dict) or not isinstance(response.get("candidates"), list):
                    continue
                created_at = str(payload.get("created_at") or "")
                strategy_name = str(payload.get("strategy_name") or payload.get("strategy_id") or "DSA")
                candidates = response["candidates"]
                runs.append({
                    "key": path.name,
                    "created_at": created_at,
                    "strategy_name": strategy_name,
                    "strategy_id": str(payload.get("strategy_id") or ""),
                    "candidate_count": str(len(candidates)),
                    "label": f"{created_at} · {strategy_name} · {len(candidates)} 只",
                })
            except (OSError, json.JSONDecodeError, TypeError, AttributeError):
                continue
        return sorted(runs, key=lambda item: item["created_at"], reverse=True)

    def read_dsa_run(self, key: str) -> dict[str, object]:
        """Load a saved DSA run by its basename, rejecting path traversal."""
        if Path(key).name != key or not key.startswith("dsa_screening_") or not key.endswith(".json"):
            raise ValueError("DSA 选股记录名称无效")
        path = self.dsa_directory / key
        with path.open(encoding="utf-8") as stream:
            payload = json.load(stream)
        if not isinstance(payload, dict) or not isinstance(payload.get("response"), dict):
            raise ValueError("DSA 选股记录格式无效")
        response = payload["response"]
        if not isinstance(response.get("candidates"), list):
            raise ValueError("DSA 选股记录缺少候选列表")
        return payload


class WatchlistApp(BaseApp):
    app_name = APP_NAME
    app_module = __module__
    app_path = Path(__file__).parent
    display_name = "选股结果"
    engine_class = WatchlistEngine
    widget_name = "WatchlistWidget"
    icon_name = get_icon_path(trader_ui.__file__, "contract.ico")
