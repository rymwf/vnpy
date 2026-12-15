import sys
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd

from vnpy.event import Event
from vnpy.trader.constant import Exchange
from vnpy.trader.event import EVENT_TICK
from vnpy.trader.object import ContractData, SubscribeRequest
from vnpy_akshare.akshare_gateway import AkshareGateway, _create_tick, _to_snapshot_values


class EventSink:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def put(self, event: Event) -> None:
        self.events.append(event)


def make_frame(volume: int = 125, price: float = 156.5) -> pd.DataFrame:
    return pd.DataFrame(
        [
            ("最新", price),
            ("总手", volume),
            ("金额", 1_234_500),
            ("今开", 155.0),
            ("最高", 157.0),
            ("最低", 154.0),
            ("昨收", 153.0),
            ("涨停", 168.3),
            ("跌停", 137.7),
            ("buy_1", 156.4),
            ("buy_1_vol", 25_000),
            ("sell_1", 156.5),
            ("sell_1_vol", 31_000),
        ],
        columns=["item", "value"],
    )


def test_snapshot_is_mapped_to_tick_with_lot_volume() -> None:
    values = _to_snapshot_values(make_frame())
    timestamp = datetime(2026, 12, 10, 10, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    tick = _create_tick(
        gateway_name="AKSHARE",
        symbol="600519",
        exchange=Exchange.SSE,
        values=values,
        tick_datetime=timestamp,
        last_volume=12,
    )

    assert tick.vt_symbol == "600519.SSE"
    assert tick.datetime == timestamp
    assert tick.volume == 125
    assert tick.last_volume == 12
    assert tick.turnover == 1_234_500
    assert tick.bid_price_1 == 156.4
    assert tick.ask_price_1 == 156.5
    assert tick.bid_volume_1 == 250
    assert tick.ask_volume_1 == 310


def test_subscribe_publishes_contract_once() -> None:
    event_sink = EventSink()
    gateway = AkshareGateway(event_sink, "AKSHARE")  # type: ignore[arg-type]
    request = SubscribeRequest(symbol="600519", exchange=Exchange.SSE)

    gateway.subscribe(request)
    gateway.subscribe(request)

    contracts = [event.data for event in event_sink.events if isinstance(event.data, ContractData)]
    assert len(contracts) == 1
    assert contracts[0].vt_symbol == "600519.SSE"


def test_poll_suppresses_unchanged_snapshot_and_estimates_volume_delta() -> None:
    event_sink = EventSink()
    gateway = AkshareGateway(event_sink, "AKSHARE")  # type: ignore[arg-type]
    gateway.api = type(
        "Api",
        (),
        {"stock_bid_ask_em": staticmethod(lambda symbol: make_frame())},
    )()
    request = SubscribeRequest(symbol="600519", exchange=Exchange.SSE)

    gateway.poll_symbol(request)
    gateway.poll_symbol(request)
    gateway.api = type(
        "Api",
        (),
        {"stock_bid_ask_em": staticmethod(lambda symbol: make_frame(volume=130))},
    )()
    gateway.poll_symbol(request)

    ticks = [event.data for event in event_sink.events if event.type == EVENT_TICK]
    assert len(ticks) == 2
    assert ticks[-1].volume == 130
    assert ticks[-1].last_volume == 5


def test_subscribe_rejects_exchange_mismatch() -> None:
    event_sink = EventSink()
    gateway = AkshareGateway(event_sink, "AKSHARE")  # type: ignore[arg-type]

    gateway.subscribe(SubscribeRequest(symbol="600519", exchange=Exchange.SZSE))

    assert gateway.subscriptions == {}
    assert not any(isinstance(event.data, ContractData) for event in event_sink.events)


def test_poll_does_not_publish_after_close() -> None:
    event_sink = EventSink()
    gateway = AkshareGateway(event_sink, "AKSHARE")  # type: ignore[arg-type]
    gateway.api = type(
        "Api",
        (),
        {"stock_bid_ask_em": staticmethod(lambda symbol: make_frame())},
    )()
    gateway.stop_event.set()

    gateway.poll_symbol(SubscribeRequest(symbol="600519", exchange=Exchange.SSE))

    assert not any(event.type == EVENT_TICK for event in event_sink.events)


def test_connect_registers_configured_strategy_contracts(monkeypatch) -> None:
    event_sink = EventSink()
    gateway = AkshareGateway(event_sink, "AKSHARE")  # type: ignore[arg-type]
    fake_akshare = SimpleNamespace(stock_bid_ask_em=lambda symbol: make_frame())
    monkeypatch.setitem(sys.modules, "akshare", fake_akshare)

    gateway.connect({"source": "东方财富", "symbol_list": "600519.SSE, 000001.SZSE", "poll_interval": 60})
    gateway.close()

    contracts = [event.data for event in event_sink.events if isinstance(event.data, ContractData)]
    assert {contract.vt_symbol for contract in contracts} == {"600519.SSE", "000001.SZSE"}
