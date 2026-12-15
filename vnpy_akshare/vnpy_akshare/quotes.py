"""Batch A-share snapshots from Sina Finance and Tencent Securities."""

from datetime import datetime
from math import isfinite
from zoneinfo import ZoneInfo

from requests import Session

from vnpy.trader.constant import Exchange
from vnpy.trader.object import SubscribeRequest, TickData


CHINA_TZ = ZoneInfo("Asia/Shanghai")
SINA = "新浪财经"
TENCENT = "腾讯证券"
PREFIXES = {Exchange.SSE: "sh", Exchange.SZSE: "sz", Exchange.BSE: "bj"}
ENDPOINTS = {
    SINA: ("https://hq.sinajs.cn/list=", "https://finance.sina.com.cn/", "var hq_str_"),
    TENCENT: ("https://qt.gtimg.cn/q=", "https://gu.qq.com/", "v_"),
}


def _number(field: str) -> float:
    """Reject invalid values instead of publishing a corrupted snapshot."""
    value = float(field)
    if not isfinite(value) or value < 0:
        raise ValueError("无效的行情数值")
    return value


def _optional(field: str) -> float:
    """A missing order book level is valid, for example at a price limit."""
    return 0.0 if field in ("", "-", "--") else _number(field)


def _parse_sina(fields: list[str], req: SubscribeRequest, gateway: str) -> TickData:
    """Sina reports volume in shares and each depth level as size then price."""
    timestamp = datetime.strptime(f"{fields[30]} {fields[31]}", "%Y-%m-%d %H:%M:%S")
    tick = TickData(
        gateway_name=gateway,
        symbol=req.symbol,
        exchange=req.exchange,
        name=fields[0].strip(),
        datetime=timestamp.replace(tzinfo=CHINA_TZ),
        open_price=_optional(fields[1]),
        pre_close=_optional(fields[2]),
        last_price=_number(fields[3]),
        high_price=_optional(fields[4]),
        low_price=_optional(fields[5]),
        volume=_number(fields[8]) / 100,
        turnover=_number(fields[9]),
    )
    for side, start in (("bid", 10), ("ask", 20)):
        for level in range(1, 6):
            offset = start + (level - 1) * 2
            setattr(tick, f"{side}_volume_{level}", _optional(fields[offset]) / 100)
            setattr(tick, f"{side}_price_{level}", _optional(fields[offset + 1]))
    return tick


def _parse_tencent(fields: list[str], req: SubscribeRequest, gateway: str) -> TickData:
    """Tencent reports volume in lots and each depth level as price then size."""
    if fields[2] != req.symbol:
        raise ValueError("返回的股票代码与请求不一致")
    timestamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S")
    # The price/volume/amount field carries yuan. The separate amount uses 10,000 yuan.
    summary = fields[35].split("/")
    turnover = _number(summary[2]) if len(summary) == 3 and summary[2] else _number(fields[37]) * 10_000
    tick = TickData(
        gateway_name=gateway,
        symbol=req.symbol,
        exchange=req.exchange,
        name=fields[1].strip(),
        datetime=timestamp.replace(tzinfo=CHINA_TZ),
        last_price=_number(fields[3]),
        pre_close=_optional(fields[4]),
        open_price=_optional(fields[5]),
        volume=_number(fields[6]),
        high_price=_optional(fields[33]),
        low_price=_optional(fields[34]),
        turnover=turnover,
        limit_up=_optional(fields[47]) if len(fields) > 47 else 0,
        limit_down=_optional(fields[48]) if len(fields) > 48 else 0,
    )
    for side, start in (("bid", 9), ("ask", 19)):
        for level in range(1, 6):
            offset = start + (level - 1) * 2
            setattr(tick, f"{side}_price_{level}", _optional(fields[offset]))
            setattr(tick, f"{side}_volume_{level}", _optional(fields[offset + 1]))
    return tick


def fetch_quotes(
    session: Session, source: str, batch: list[SubscribeRequest], gateway: str
) -> dict[str, TickData]:
    """Return valid snapshots keyed by vt_symbol, independent of response order."""
    url, referer, prefix = ENDPOINTS[source]
    codes = {PREFIXES[req.exchange] + req.symbol: req for req in batch}
    response = session.get(url + ",".join(codes), headers={"Referer": referer}, timeout=(2, 3))
    response.raise_for_status()
    received = datetime.now(CHINA_TZ)

    ticks: dict[str, TickData] = {}
    for line in response.content.decode("gb18030", errors="replace").split(";"):
        key, _, payload = line.strip().partition('="')
        if not key.startswith(prefix) or not payload.endswith('"'):
            continue
        req = codes.get(key.removeprefix(prefix))
        if not req:
            continue
        try:
            if source == SINA:
                tick = _parse_sina(payload[:-1].split(","), req, gateway)
            else:
                tick = _parse_tencent(payload[:-1].split("~"), req, gateway)
        except (IndexError, ValueError):
            # A bad row must not discard valid quotes for the rest of the batch.
            continue
        if tick.name and tick.last_price > 0 and isfinite(tick.turnover):
            tick.localtime = received
            ticks[req.vt_symbol] = tick
    return ticks
