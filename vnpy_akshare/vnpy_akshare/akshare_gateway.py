"""Polling A-share market data from Sina, Tencent and AKShare."""

from collections.abc import Mapping
from datetime import datetime
from math import isfinite
from threading import Event, Lock, Thread
from typing import Any

from requests import RequestException, Session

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

from .quotes import CHINA_TZ, SINA, TENCENT, fetch_quotes


AUTO = "自动"
EASTMONEY = "东方财富"
SOURCES = {"auto": AUTO, "sina": SINA, "tencent": TENCENT, "eastmoney": EASTMONEY}
BATCH_SIZE = 50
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
    default_setting: dict[str, Any] = {
        "source": list(SOURCES.values()),
        "poll_interval": 5,
        "symbol_list": "",
    }
    exchanges: list[Exchange] = list(SUPPORTED_EXCHANGES)

    def __init__(self, event_engine: EventEngine, gateway_name: str) -> None:
        super().__init__(event_engine, gateway_name)

        self.poll_interval: float = DEFAULT_POLL_INTERVAL
        self.source: str = AUTO
        self.api: Any = None
        self.subscriptions: dict[tuple[str, Exchange], SubscribeRequest] = {}
        self.subscriptions_lock: Lock = Lock()
        self.lifecycle_lock: Lock = Lock()
        self.stop_event: Event = Event()
        self.wake_event: Event = Event()
        self.thread: Thread | None = None
        self.last_ticks: dict[str, TickData] = {}
        self.failed_symbols: set[str] = set()

    def connect(self, setting: dict[str, Any]) -> None:
        """Start polling or switch the running worker to a new configuration."""
        source = str(setting.get("source", AUTO)).strip()
        source = SOURCES.get(source.lower(), source)
        if source not in SOURCES.values():
            self.write_log(f"不支持的行情源：{source}")
            return

        try:
            poll_interval: float = float(setting.get("poll_interval", DEFAULT_POLL_INTERVAL))
        except (TypeError, ValueError):
            poll_interval = 0

        if not isfinite(poll_interval) or poll_interval <= 0:
            self.write_log("轮询间隔必须是大于 0 的秒数")
            return

        if source == EASTMONEY:
            try:
                import akshare
            except ImportError as exc:
                self.write_log(f"无法导入 AKShare，请运行 pip install akshare：{exc}")
                return
            if not callable(getattr(akshare, "stock_bid_ask_em", None)):
                self.write_log("当前 AKShare 未提供 stock_bid_ask_em 行情接口")
                return
            self.api = akshare

        with self.lifecycle_lock:
            running = self.thread is not None and self.thread.is_alive()
            if running and self.stop_event.is_set():
                self.write_log("行情轮询线程正在关闭，请稍后再连接")
                return
            if not running or source != self.source:
                # An explicit mode switch may cross from receipt time to exchange time.
                self.last_ticks.clear()
                self.failed_symbols.clear()
            self.source = source
            self.poll_interval = poll_interval
            self.register_symbols(str(setting.get("symbol_list", "")))
            if running:
                # Discard in-flight responses from the old configuration.
                self.wake_event.set()
            else:
                self.stop_event.clear()
                self.thread = Thread(target=self.run, name="AKShareQuotePolling", daemon=True)
                self.thread.start()
        label = "自动（新浪优先，腾讯备用）" if source == AUTO else source
        self.write_log(f"AKShare 行情源：{label}，轮询间隔 {poll_interval:g} 秒")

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
            self.wake_event.set()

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
        """Reuse HTTP connections across batches and wake promptly on reconfiguration."""
        with Session() as session:
            while True:
                with self.lifecycle_lock:
                    if self.stop_event.is_set():
                        return
                    self.wake_event.clear()
                    source = self.source
                with self.subscriptions_lock:
                    subscriptions = list(self.subscriptions.values())

                if source == EASTMONEY:
                    for req in subscriptions:
                        if self.wake_event.is_set():
                            break
                        self.poll_symbol(req)
                else:
                    for start in range(0, len(subscriptions), BATCH_SIZE):
                        if self.wake_event.is_set():
                            break
                        self.poll_batch(session, subscriptions[start:start + BATCH_SIZE], source)

                self.wake_event.wait(self.poll_interval)

    def poll_batch(self, session: Session, batch: list[SubscribeRequest], source: str) -> None:
        """In automatic mode, send only missing or invalid Sina quotes to Tencent."""
        pending = batch
        errors: list[str] = []
        providers = (SINA, TENCENT) if source == AUTO else (source,)
        for provider in providers:
            if not pending or self.wake_event.is_set():
                return
            try:
                ticks = fetch_quotes(session, provider, pending, self.gateway_name)
            except RequestException as exc:
                errors.append(f"{provider} 请求失败（{exc}）")
                continue

            missing = []
            for req in pending:
                tick = ticks.get(req.vt_symbol)
                if not tick or not self._publish(tick, provider):
                    missing.append(req)
            pending = missing
            if pending:
                errors.append(f"{provider} 未返回有效行情")

        for req in pending:
            self._report_failure(req, "，".join(errors))

    def poll_symbol(self, req: SubscribeRequest) -> None:
        """Fetch one Eastmoney snapshot using AKShare's single-symbol interface."""
        try:
            frame = self.api.stock_bid_ask_em(symbol=req.symbol)
            values = _to_snapshot_values(frame)
            tick = _create_tick(
                self.gateway_name, req.symbol, req.exchange, values, datetime.now(CHINA_TZ), 0
            )
        except Exception as exc:
            self._report_failure(req, f"{EASTMONEY} {exc}")
            return
        if tick.last_price <= 0:
            self._report_failure(req, f"{EASTMONEY} 未返回有效最新价")
            return
        self._publish(tick, EASTMONEY)

    def _report_failure(self, req: SubscribeRequest, reason: str) -> None:
        """Report an outage once per symbol until the feed recovers."""
        with self.lifecycle_lock:
            if self.wake_event.is_set() or self.stop_event.is_set():
                return
            if req.vt_symbol not in self.failed_symbols:
                self.write_log(f"获取 {req.vt_symbol} 行情失败：{reason}")
                self.failed_symbols.add(req.vt_symbol)

    def _publish(self, tick: TickData, provider: str) -> bool:
        """Return whether the snapshot was usable, including unchanged quotes."""
        with self.lifecycle_lock:
            if self.stop_event.is_set() or self.wake_event.is_set():
                return False

            symbol = tick.vt_symbol
            previous = self.last_ticks.get(symbol)
            if previous and tick.datetime < previous.datetime:
                return False
            previous_source = previous.extra.get("source") if previous and previous.extra else None

            if symbol in self.failed_symbols:
                self.failed_symbols.remove(symbol)
                self.write_log(f"{symbol} 行情已恢复，来源为{provider}")
            elif self.source == AUTO and previous_source != provider and provider != EASTMONEY:
                if provider == TENCENT:
                    self.write_log(f"{symbol} 新浪行情不可用，切换到{TENCENT}")
                elif previous_source:
                    self.write_log(f"{symbol} 恢复使用{SINA}")

            # Tencent rounds volume to whole lots. Never count rounding or a new day as a trade.
            if previous and previous_source == provider and previous.datetime.date() == tick.datetime.date():
                if _tick_signature(previous) == _tick_signature(tick):
                    return True
                tick.last_volume = max(round(tick.volume - previous.volume, 2), 0)

            tick.extra = {"source": provider}
            self.last_ticks[symbol] = tick
            self.on_tick(tick)
            return True
