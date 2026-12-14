from datetime import datetime

import pandas as pd
from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.database import get_database

bars = get_database().load_bar_data(
    "600000", Exchange.SSE, Interval.DAILY,
    datetime(2023, 12, 11), datetime.now(),
)
close = pd.Series(
    [bar.close_price for bar in bars],
    index=[bar.datetime.date() for bar in bars],
    name="close",
)
print(close.to_frame().assign(MA20=close.rolling(20).mean()).tail().round(3))
