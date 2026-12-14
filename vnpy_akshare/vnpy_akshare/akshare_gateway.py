"""Polling market data gateway backed by AKShare."""

from collections.abc import Mapping
from datetime import date, datetime
from math import isfinite
from threading import Event, Lock, Thread
from typing import Any
from zoneinfo import ZoneInfo

from vnpy.event import EventEngine
from vnpy.trader.constant import Exchange, Product
from vnpy.trader.gateway import BaseGateway
from vnpy.trader.object import (
    CancelRequest,
    ContractData,
    OrderRequest,
    SubscribeRequest,
    TickData,
)


CHINA_TZ: ZoneInfo = ZoneInfo("Asia/Shanghai")
DEFAULT_POLL_INTERVAL: float = 5.0
SUPPORTED_EXCHANGES: tuple[Exchange, ...] = (Exchange.SSE, Exchange.SZSE, Exchange.BSE)


def _number(values: Mapping[str, Any], key: str) -> float:
    """Convert an AKShare quote field to a finite float."""
    try:
        value: float = float(values.get(key, 0) or 0)
    except (TypeError, ValueError):
        return 0

    return value if isfinite(value) else 0


def _to_snapshot_values(frame: Any) -> dict[str, Any]:
    """Convert AKShare's item/value dataframe to a field mapping."""
    if "item" not in frame or "value" not in frame:
        raise ValueError("AKShare 行情响应缺少 item/value 列")

    values: dict[str, Any] = dict(zip(frame["item"], frame["value"], strict=True))
    if "最新" not in values:
        raise ValueError("AKShare 行情响应缺少最新价")

    return values


def _create_tick(
    gateway_name: str,
    symbol: str,
    exchange: Exchange,
    values: Mapping[str, Any],
    tick_datetime: datetime,
    last_volume: float,
) -> TickData:
    """Map an AKShare snapshot into a VeighNa tick."""
    tick: TickData = TickData(
        gateway_name=gateway_name,
        symbol=symbol,
        exchange=exchange,
        datetime=tick_datetime,
        localtime=tick_datetime,
        name=symbol,
        volume=_number(values, "总手"),
        turnover=_number(values, "金额"),
        last_price=_number(values, "最新"),
        last_volume=last_volume,
        open_price=_number(values, "今开"),
        high_price=_number(values, "最高"),
        low_price=_number(values, "最低"),
        pre_close=_number(values, "昨收"),
        limit_up=_number(values, "涨停"),
        limit_down=_number(values, "跌停"),
    )

    for level in range(1, 6):
        setattr(tick, f"bid_price_{level}", _number(values, f"buy_{level}"))
        setattr(tick, f"ask_price_{level}", _number(values, f"sell_{level}"))
        # AKShare exposes order-book sizes in shares while the quote volume is in lots.
        setattr(tick, f"bid_volume_{level}", _number(values, f"buy_{level}_vol") / 100)
        setattr(tick, f"ask_volume_{level}", _number(values, f"sell_{level}_vol") / 100)

    return tick


def _tick_signature(tick: TickData) -> tuple[float, ...]:
    """Return quote fields used to suppress unchanged polling snapshots."""
    fields: list[float] = [
        tick.volume,
        tick.turnover,
        tick.last_price,
        tick.open_price,
        tick.high_price,
        tick.low_price,
        tick.pre_close,
        tick.limit_up,
        tick.limit_down,
    ]

    for level in range(1, 6):
        fields.extend(
            [
                getattr(tick, f"bid_price_{level}"),
                getattr(tick, f"ask_price_{level}"),
                getattr(tick, f"bid_volume_{level}"),
                getattr(tick, f"ask_volume_{level}"),
            ]
        )

    return tuple(fields)


class AkshareGateway(BaseGateway):
    """A-share quote polling gateway with no trading capabilities."""

    default_name: str = "AKSHARE"
    default_setting: dict[str, str | int | float | bool] = {
        "poll_interval": 5,
        "symbol_list": "",
    }
    exchanges: list[Exchange] = list(SUPPORTED_EXCHANGES)

    def __init__(self, event_engine: EventEngine, gateway_name: str) -> None:
        super().__init__(event_engine, gateway_name)

        self.poll_interval: float = DEFAULT_POLL_INTERVAL
        self.api: Any = None
        self.subscriptions: dict[tuple[str, Exchange], SubscribeRequest] = {}
        self.subscriptions_lock: Lock = Lock()
        self.lifecycle_lock: Lock = Lock()
        self.stop_event: Event = Event()
        self.thread: Thread | None = None
        self.last_volumes: dict[tuple[str, Exchange], tuple[date, float]] = {}
        self.last_signatures: dict[tuple[str, Exchange], tuple[float, ...]] = {}
        self.failed_symbols: set[tuple[str, Exchange]] = set()

    def connect(self, setting: dict[str, Any]) -> None:
        """Load AKShare and start the quote polling worker."""
        thread: Thread | None = self.thread
        if thread and thread.is_alive():
            self.write_log("AKShare 行情轮询线程仍在运行")
            return

        try:
            poll_interval: float = float(setting.get("poll_interval", DEFAULT_POLL_INTERVAL))
        except (TypeError, ValueError):
            poll_interval = 0

        if not isfinite(poll_interval) or poll_interval <= 0:
            self.write_log("轮询间隔必须是大于 0 的秒数")
            return

        try:
            import akshare
        except ModuleNotFoundError as exc:
            self.write_log(f"无法导入 AKShare，请运行 pip install akshare：{exc}")
            return

        if not callable(getattr(akshare, "stock_bid_ask_em", None)):
            self.write_log("当前 AKShare 未提供 stock_bid_ask_em 行情接口")
            return

        self.api = akshare
        self.poll_interval = poll_interval
        self.register_symbols(str(setting.get("symbol_list", "")))
        self.stop_event.clear()
        self.thread = Thread(target=self.run, name="AKShareQuotePolling", daemon=True)
        self.thread.start()
        self.write_log(f"AKShare 行情连接成功，轮询间隔 {poll_interval:g} 秒")

    def register_symbols(self, symbol_list: str) -> None:
        """Publish contract metadata for configured strategy symbols."""
        for vt_symbol in symbol_list.split(","):
            value: str = vt_symbol.strip()
            if not value:
                continue

            symbol, separator, exchange_name = value.partition(".")
            if not separator:
                self.write_log(f"股票代码格式应为代码.交易所：{value}")
                continue

            try:
                exchange: Exchange = Exchange(exchange_name.upper())
            except ValueError:
                self.write_log(f"无法识别股票交易所：{exchange_name}")
                continue

            self.subscribe(SubscribeRequest(symbol=symbol, exchange=exchange))

    def close(self) -> None:
        """Stop the polling worker and prevent new quote events."""
        with self.lifecycle_lock:
            self.stop_event.set()

        thread: Thread | None = self.thread
        if thread and thread.is_alive():
            thread.join(timeout=5)

    def subscribe(self, req: SubscribeRequest) -> None:
        """Register one A-share symbol for quote polling."""
        if req.exchange not in SUPPORTED_EXCHANGES:
            self.write_log(f"不支持的行情交易所：{req.exchange.value}")
            return

        if len(req.symbol) != 6 or not req.symbol.isdecimal():
            self.write_log(f"A 股代码必须是 6 位数字：{req.symbol}")
            return

        exchange_by_prefix: Exchange
        if req.symbol.startswith("6"):
            exchange_by_prefix = Exchange.SSE
        elif req.symbol.startswith(("0", "3")):
            exchange_by_prefix = Exchange.SZSE
        elif req.symbol.startswith(("4", "8", "92")):
            exchange_by_prefix = Exchange.BSE
        else:
            self.write_log(f"不支持的 A 股代码前缀：{req.symbol}")
            return

        if req.exchange != exchange_by_prefix:
            self.write_log(f"股票代码与交易所不匹配：{req.vt_symbol}")
            return

        key: tuple[str, Exchange] = (req.symbol, req.exchange)
        with self.subscriptions_lock:
            is_new: bool = key not in self.subscriptions
            self.subscriptions[key] = req

        if is_new:
            contract: ContractData = ContractData(
                gateway_name=self.gateway_name,
                symbol=req.symbol,
                exchange=req.exchange,
                name=req.symbol,
                product=Product.EQUITY,
                size=1,
                pricetick=0.01,
            )
            self.on_contract(contract)
            self.write_log(f"已订阅 AKShare 行情：{req.vt_symbol}")

    def send_order(self, req: OrderRequest) -> str:
        """Reject order requests because AKShare is a data-only source."""
        self.write_log("AKShare 行情接口不支持下单")
        return ""

    def cancel_order(self, req: CancelRequest) -> None:
        """Reject cancel requests because AKShare is a data-only source."""
        self.write_log("AKShare 行情接口不支持撤单")

    def query_account(self) -> None:
        """AKShare does not provide a trading account through this gateway."""
        return

    def query_position(self) -> None:
        """AKShare does not provide trading positions through this gateway."""
        return

    def run(self) -> None:
        """Poll each subscribed symbol and publish changed snapshots."""
        while not self.stop_event.is_set():
            with self.subscriptions_lock:
                subscriptions: list[SubscribeRequest] = list(self.subscriptions.values())

            for req in subscriptions:
                if self.stop_event.is_set():
                    break
                self.poll_symbol(req)

            self.stop_event.wait(self.poll_interval)

    def poll_symbol(self, req: SubscribeRequest) -> None:
        """Fetch, normalize and publish a single subscribed symbol snapshot."""
        key: tuple[str, Exchange] = (req.symbol, req.exchange)

        try:
            frame: Any = self.api.stock_bid_ask_em(symbol=req.symbol)
            values: dict[str, Any] = _to_snapshot_values(frame)
        except Exception as exc:
            if self.stop_event.is_set():
                return
            if key not in self.failed_symbols:
                self.write_log(f"获取 {req.vt_symbol} 行情失败：{exc}")
                self.failed_symbols.add(key)
            return

        if self.stop_event.is_set():
            return

        self.failed_symbols.discard(key)
        tick_datetime: datetime = datetime.now(CHINA_TZ)
        volume: float = _number(values, "总手")
        previous: tuple[date, float] | None = self.last_volumes.get(key)

        # AKShare returns cumulative daily volume, so estimate the interval volume from snapshots.
        if previous and previous[0] == tick_datetime.date():
            last_volume: float = max(volume - previous[1], 0)
        else:
            last_volume = 0
        self.last_volumes[key] = (tick_datetime.date(), volume)

        tick: TickData = _create_tick(
            gateway_name=self.gateway_name,
            symbol=req.symbol,
            exchange=req.exchange,
            values=values,
            tick_datetime=tick_datetime,
            last_volume=last_volume,
        )
        signature: tuple[float, ...] = _tick_signature(tick)
        with self.lifecycle_lock:
            if self.stop_event.is_set():
                return
            if self.last_signatures.get(key) != signature:
                self.last_signatures[key] = signature
                self.on_tick(tick)
