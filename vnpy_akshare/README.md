# VeighNa AKShare 行情接口

本插件通过 AKShare 的东方财富单股行情快照接口向 VeighNa 推送 A 股行情，支持上交所、深交所和北交所股票。接口只提供行情，不支持下单、撤单、账户或持仓查询。

## 安装

在仓库根目录运行：

```powershell
python -m pip install -e .\vnpy_akshare
```

## 使用

在 VeighNa 启动脚本中注册 Gateway：

```python
from vnpy_akshare import AkshareGateway

main_engine.add_gateway(AkshareGateway)
```

连接并订阅股票行情：

```python
from vnpy.trader.constant import Exchange
from vnpy.trader.object import SubscribeRequest

main_engine.connect(
    {"poll_interval": 5},
    "AKSHARE",
)
main_engine.subscribe(
    SubscribeRequest(symbol="600519", exchange=Exchange.SSE),
    "AKSHARE",
)
```

`poll_interval` 为每轮轮询完成后的等待秒数，默认 5 秒。每个订阅代码都会请求一次 AKShare 快照，订阅数量较多时一轮请求会相应变长。行情依赖 AKShare 和上游公开接口，更新速度、可用性及字段覆盖受上游影响。

CTA 策略需要在初始化前找到合约。连接时用 `symbol_list` 预先注册策略涉及的股票，例如 `{"poll_interval": 5, "symbol_list": "600519.SSE,000001.SZSE"}`。CTA 引擎随后会按策略合约自动订阅行情。

Gateway 会发布五档买卖盘口、最新价、开高低、昨收、涨跌停价、累计成交量和成交额。成交量和盘口数量按手数表示，成交额按元表示。对于同一交易日的连续快照，`last_volume` 是根据累计成交量差值计算的近似增量。

## 运行测试

```powershell
python -m pytest .\vnpy_akshare\tests
```
