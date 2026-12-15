import sys
from datetime import datetime
from threading import Event as Signal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from requests import Response, Session, Timeout

from vnpy.trader.constant import Exchange
from vnpy.trader.event import EVENT_LOG, EVENT_TICK
from vnpy.trader.object import SubscribeRequest
from vnpy_akshare.akshare_gateway import AUTO, BATCH_SIZE, EASTMONEY, AkshareGateway
from vnpy_akshare.quotes import CHINA_TZ, SINA, TENCENT


SH = SubscribeRequest(symbol="600519", exchange=Exchange.SSE)
SZ = SubscribeRequest(symbol="000001", exchange=Exchange.SZSE)
BJ = SubscribeRequest(symbol="920002", exchange=Exchange.BSE)


def response(*lines: str, status: int = 200) -> Response:
    result = Response()
    result.status_code = status
    result._content = "\n".join(lines).encode("gb18030")
    return result


def sina(code="sh600519", volume="12523", price="11.96", date="2026-12-14") -> str:
    return (
        f'var hq_str_{code}="测试股份,12.06,12.1,{price},12.08,11.86,11.96,11.97,{volume},149812.35,'
        '283900,11.96,242400,11.95,138400,11.94,100400,11.93,279500,11.92,'
        '99400,11.97,241500,11.98,221000,11.99,229321,12.00,259400,12.01,'
        f'{date},14:55:00,00";'
    )


def tencent(code="sz000001") -> str:
    return (
        f'v_{code}="51~测试股份~{code[2:]}~11.96~12.10~12.06~125~75~50~'
        '11.96~2839~11.95~2424~11.94~1384~11.93~1004~11.92~2795~'
        '11.97~994~11.98~2415~11.99~2210~12.00~2293~12.01~2594~~'
        '20261214145500~-0.14~-1.16~12.08~11.86~11.96/125/149812~125~14.98~'
        '1.00~5.34~~12.08~11.86~1.82~2320.92~2320.95~0.49~13.31~10.89~";'
    )


def events(gateway, event_type=EVENT_TICK):
    return [
        call.args[0].data for call in gateway.event_engine.put.call_args_list
        if call.args[0].type == event_type
    ]


def test_auto_only_retries_bad_or_missing_rows_and_maps_units() -> None:
    gateway = AkshareGateway(Mock(), "AKSHARE")
    session = Mock(spec=Session)
    session.get.side_effect = [
        response(sina("bj920002"), sina(price="nan"), sina("sh600000")),
        response(tencent(), tencent("sh600519")),
    ]
    gateway.poll_batch(session, [SH, SZ, BJ], AUTO)
    urls = [call.args[0] for call in session.get.call_args_list]
    assert urls == [
        "https://hq.sinajs.cn/list=sh600519,sz000001,bj920002",
        "https://qt.gtimg.cn/q=sh600519,sz000001",
    ]
    assert all(call.kwargs["timeout"] for call in session.get.call_args_list)
    ticks = {tick.vt_symbol: tick for tick in events(gateway)}
    assert set(ticks) == {SH.vt_symbol, SZ.vt_symbol, BJ.vt_symbol}
    for tick in ticks.values():
        assert tick.name == "测试股份"
        assert tick.gateway_name == "AKSHARE"
        assert tick.datetime == datetime(2026, 12, 14, 14, 55, tzinfo=CHINA_TZ)
        assert tick.localtime.tzinfo == CHINA_TZ
        assert (tick.open_price, tick.high_price, tick.low_price) == (12.06, 12.08, 11.86)
        assert (tick.last_price, tick.pre_close) == (11.96, 12.1)
        assert (tick.bid_price_1, tick.bid_volume_1) == (11.96, 2839)
        assert (tick.ask_price_5, tick.ask_volume_5) == (12.01, 2594)
    primary = ticks[BJ.vt_symbol]
    assert primary.extra["source"] == SINA
    assert (primary.volume, primary.turnover, primary.ask_volume_4) == (125.23, 149812.35, 2293.21)
    fallback = ticks[SZ.vt_symbol]
    assert fallback.extra["source"] == TENCENT
    assert (fallback.volume, fallback.turnover, fallback.ask_volume_4) == (125, 149812, 2293)
    assert (fallback.limit_up, fallback.limit_down) == (13.31, 10.89)


def test_failover_recovery_deduplication_and_volume_baselines() -> None:
    gateway = AkshareGateway(Mock(), "AKSHARE")
    session = Mock(spec=Session)
    session.get.side_effect = [
        Timeout(), response(tencent("sh600519")),
        response(sina()),
        response(sina()),
        response(sina(volume="12743")),
        response(sina(volume="12743", date="2026-12-15")),
    ]
    for _ in range(5):
        gateway.poll_batch(session, [SH], AUTO)
    assert session.get.call_count == 6
    ticks = events(gateway)
    assert [t.extra["source"] for t in ticks] == [TENCENT, SINA, SINA, SINA]
    assert [t.last_volume for t in ticks] == [0, 0, 2.2, 0]
    assert len(events(gateway, EVENT_LOG)) == 2


def test_bad_responses_keep_last_tick_and_recover_without_log_spam() -> None:
    gateway = AkshareGateway(Mock(), "AKSHARE")
    session = Mock(spec=Session)
    session.get.side_effect = [
        response(sina()),
        response(status=429), response(tencent("sh600519").replace("~600519~", "~600000~")),
        response(sina(date="2026-12-13")), response('v_sh600519="";'),
        response(sina()),
    ]
    for _ in range(4):
        gateway.poll_batch(session, [SH], AUTO)
    assert len(events(gateway)) == 1
    logs = events(gateway, EVENT_LOG)
    assert len(logs) == 2
    assert "失败" in logs[0].msg and "429" in logs[0].msg
    assert "恢复" in logs[1].msg


@pytest.mark.parametrize("source", [SINA, TENCENT])
def test_fixed_source_never_switches(source) -> None:
    gateway = AkshareGateway(Mock(), "AKSHARE")
    session = Mock(spec=Session)
    session.get.return_value = response("<html>unavailable</html>")
    gateway.poll_batch(session, [SH], source)
    assert session.get.call_count == 1
    assert not events(gateway)
    assert source in events(gateway, EVENT_LOG)[0].msg


def test_default_source_batches_and_deduplicates_subscriptions(monkeypatch) -> None:
    gateway = AkshareGateway(Mock(), "AKSHARE")
    assert gateway.get_default_setting()["source"] == [AUTO, SINA, TENCENT, EASTMONEY]
    complete = Signal()
    batches = []

    def get(session, url, **kwargs):
        assert "sinajs" in url
        codes = url.split("=")[1].split(",")
        batches.append(codes)
        if len(batches) == 2:
            complete.set()
        return response(*(sina(code) for code in codes))

    monkeypatch.setattr(Session, "get", get)
    codes = [str(600000 + i) for i in range(BATCH_SIZE + 1)]
    try:
        gateway.connect({"symbol_list": ",".join(c + ".SSE" for c in [*codes, codes[0]])})
        assert complete.wait(2)
    finally:
        gateway.close()
    assert [len(batch) for batch in batches] == [BATCH_SIZE, 1]
    assert batches[-1] == ["sh" + codes[-1]]


def test_switch_drops_inflight_response_and_keeps_one_worker(monkeypatch) -> None:
    gateway = AkshareGateway(Mock(), "AKSHARE")
    started, release, published = Signal(), Signal(), Signal()
    gateway.event_engine.put.side_effect = lambda event: published.set() if event.type == EVENT_TICK else None

    def get(session, url, **kwargs):
        if "sinajs" in url:
            started.set()
            release.wait(3)
            return response(sina())
        return response(tencent("sh600519"))

    monkeypatch.setattr(Session, "get", get)
    try:
        gateway.connect({"symbol_list": "600519.SSE", "poll_interval": 60})
        assert started.wait(2)
        worker = gateway.thread
        gateway.connect({"source": "tencent"})
        assert gateway.thread is worker
        release.set()
        assert published.wait(2)
    finally:
        release.set()
        gateway.close()
    assert [tick.extra["source"] for tick in events(gateway)] == [TENCENT]
    assert not worker.is_alive()


def test_switch_from_eastmoney_receipt_time_to_older_exchange_time(monkeypatch) -> None:
    gateway = AkshareGateway(Mock(), "AKSHARE")
    published = Signal()
    gateway.event_engine.put.side_effect = lambda event: published.set() if event.type == EVENT_TICK else None
    akshare = SimpleNamespace(stock_bid_ask_em=lambda symbol: {"item": ["最新"], "value": [10]})
    monkeypatch.setitem(sys.modules, "akshare", akshare)
    monkeypatch.setattr(Session, "get", Mock(return_value=response(sina(date="2020-01-02"))))
    try:
        gateway.connect({"source": "eastmoney", "symbol_list": "600519.SSE", "poll_interval": 60})
        assert published.wait(2)
        published.clear()
        gateway.connect({"source": "auto"})
        assert published.wait(2)
    finally:
        gateway.close()
    assert [tick.extra["source"] for tick in events(gateway)] == [EASTMONEY, SINA]
