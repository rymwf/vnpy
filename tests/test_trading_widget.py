from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock

from vnpy.event import Event
from vnpy.trader.constant import Exchange, Product
from vnpy.trader.event import EVENT_TICK
from vnpy.trader.object import ContractData, TickData


def test_cached_snapshot_shows_depth_without_setting_order_price(monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from vnpy.trader.ui import QtWidgets
    from vnpy.trader.ui.widget import TradingWidget

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    engine = Mock()
    engine.get_all_exchanges.return_value = [Exchange.SSE]
    engine.get_all_gateway_names.return_value = ["TEST"]
    engine.get_contract.return_value = ContractData(
        gateway_name="TEST", symbol="600519", exchange=Exchange.SSE, name="600519",
        product=Product.EQUITY, size=1, pricetick=0.01,
    )
    tick = TickData(
        gateway_name="TEST", symbol="600519", exchange=Exchange.SSE, name="测试股份",
        datetime=datetime(2026, 12, 14, 15), last_price=10.25, pre_close=10,
        ask_price_2=10.27, ask_price_5=10.30, ask_volume_5=123,
    )
    engine.get_tick.return_value = tick
    widget = TradingWidget(engine, Mock())
    widget.price_check.setChecked(True)
    widget.symbol_line.setText("600519")
    widget.set_vt_symbol()
    assert widget.name_line.text() == "测试股份"
    assert widget.lp_label.text() == "10.25"
    assert widget.ap5_label.text() == "10.30"
    assert widget.av5_label.text() == "123"
    assert widget.price_line.text() == ""

    live = replace(tick, last_price=10.26, ask_price_2=0, ask_price_5=0, ask_volume_5=0)
    widget.process_tick_event(Event(EVENT_TICK, live))
    assert widget.price_line.text() == "10.26"
    assert widget.ap5_label.text() == ""
    assert widget.av5_label.text() == ""
    widget.close()
    app.processEvents()
