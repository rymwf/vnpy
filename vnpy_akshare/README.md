# VeighNa AKShare 行情接口

本插件为 VeighNa 提供上交所、深交所和北交所 A 股行情快照。网关名仍为 `AKSHARE`。新浪财经和腾讯证券通过各自的公开接口批量查询，东方财富通过 AKShare 查询。网关只提供行情，不支持下单、撤单、账户或持仓查询。

## 安装

在仓库根目录用启动 VeighNa 的 Python 环境安装插件。

```powershell
.\.venv\Scripts\python.exe -m pip install -e .\vnpy_akshare
```

## 在界面中查看行情

仓库根目录的 `run.py` 和 `examples/veighna_trader/run.py` 都会注册已安装的网关，启动时不会主动连接。需要使用数据管理时，运行以下命令。

```powershell
.\.venv\Scripts\python.exe .\examples\veighna_trader\run.py
```

1. 选择 **系统 → 连接AKSHARE**，将 `source` 设为 **自动**。没有 `source` 的旧配置也使用自动模式。
2. 将 `symbol_list` 填为 `600519.SSE,000001.SZSE,920002.BSE`，多个代码用英文逗号分隔。
3. 将 `poll_interval` 设为每轮请求后的等待秒数，默认值为 `5`。实际刷新间隔还包括网络请求耗时。
4. 点击 **连接**。收到快照后，**行情** 窗口会显示对应股票。双击股票可在左侧查看五档盘口。

| source 选项 | Python 参数 | 取数方式 |
| --- | --- | --- |
| 自动 | `auto` | 每轮先查询新浪，针对请求失败、缺失、无效或时间倒退的报价用腾讯补查 |
| 新浪财经 | `sina` | 仅使用新浪，每批最多 50 只股票 |
| 腾讯证券 | `tencent` | 仅使用腾讯，每批最多 50 只股票 |
| 东方财富 | `eastmoney` | 仅使用 AKShare 的 `stock_bid_ask_em`，逐只请求 |

切换行情源时，重新打开连接窗口，选好来源后再点 **连接**。待当前请求结束后配置生效，已有订阅保留，新增股票会加入订阅。自动模式每批最多 50 只股票，不请求东方财富。若东方财富提示限流，可切回自动模式。

行情获取失败时，**日志** 会显示错误，已有报价会留在表格中。自动切换和恢复也会记入日志。收盘后通常只能看到最后一条快照。新浪和腾讯使用上游报价时间，东方财富使用本机接收时间。公共接口可能出现延迟、限流或字段变化。

## 在自定义启动脚本中使用

在创建主窗口前注册 Gateway。

```python
from vnpy_akshare import AkshareGateway

main_engine.add_gateway(AkshareGateway)
```

连接并订阅股票行情。

```python
from vnpy.trader.constant import Exchange
from vnpy.trader.object import SubscribeRequest

main_engine.connect(
    {"source": "auto", "poll_interval": 5},
    "AKSHARE",
)
main_engine.subscribe(
    SubscribeRequest(symbol="600519", exchange=Exchange.SSE),
    "AKSHARE",
)
```

CTA 策略需要在初始化前找到合约。连接时用 `symbol_list` 预先注册策略涉及的股票，例如 `{"poll_interval": 5, "symbol_list": "600519.SSE,000001.SZSE"}`。CTA 引擎随后会按策略合约自动订阅行情。

网关发布五档买卖盘口、最新价、开高低、昨收、累计成交量和成交额。腾讯和东方财富还可提供涨跌停价，新浪缺少该字段时为 0。通过 `tick.extra["source"]` 可查看该条报价的实际来源。

成交量和盘口数量按手表示，成交额按元表示。新浪保留不足一手的数量，腾讯按整手返回。同一来源、同一交易日内，报价和成交数据都未变化时跳过推送。`last_volume` 按累计成交量差值估算，首次收到报价、切换来源及跨日时为 0。

## 运行测试

```powershell
python -m pytest .\vnpy_akshare\tests
```
