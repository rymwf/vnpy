"""用 VeighNa 本地 A 股日线计算技术指标，可选生成离线交互图。"""

import argparse
from datetime import date, datetime, time
from pathlib import Path

import pandas as pd
import talib

from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.database import DB_TZ, get_database
from vnpy.trader.utility import extract_vt_symbol


def calculate_indicators(close: pd.Series, volume: pd.Series) -> pd.DataFrame:
    """保留预热期的空值，先在完整历史上计算，再选取展示区间。"""
    df = close.to_frame("close")
    for window in (5, 20, 60):
        df[f"MA{window}"] = close.rolling(window).mean()

    prices = close.to_numpy(dtype=float)
    df["DIF"], df["DEA"], df["hist"] = talib.MACD(prices, 12, 26, 9)
    df["RSI14"] = talib.RSI(prices, 14)

    # 比较基准只用之前五根日线，避免当天放量同时抬高基准。
    previous_volume = volume.shift(1).rolling(5).mean()
    df["vol_x5"] = volume / previous_volume.where(previous_volume > 0)
    return df


def load_daily(vt_symbol: str, end: date) -> pd.DataFrame:
    """读取截止日及以前的日线，按交易日期升序排列。"""
    hint = "请使用六位股票代码和交易所后缀，如 600000.SSE 或 000001.SZSE"
    try:
        symbol, exchange = extract_vt_symbol(vt_symbol)
    except ValueError as exc:
        raise ValueError(hint) from exc
    valid_symbol = symbol.isascii() and symbol.isdigit() and len(symbol) == 6
    if not valid_symbol or exchange not in (Exchange.SSE, Exchange.SZSE, Exchange.BSE):
        raise ValueError(hint)

    bars = get_database().load_bar_data(
        symbol, exchange, Interval.DAILY, datetime(1990, 1, 1), datetime.combine(end, time.max)
    )
    if not bars:
        raise ValueError(f"{vt_symbol} 截至 {end} 没有本地日线，请检查代码、日期及数据管理中的记录。")

    data = pd.DataFrame(
        [(bar.datetime.date(), bar.close_price, bar.volume) for bar in bars],
        columns=["date", "close", "volume"],
    ).set_index("date").sort_index()
    return calculate_indicators(data["close"], data["volume"])


def save_chart(vt_symbol: str, df: pd.DataFrame) -> Path:
    """生成内嵌 Plotly 的独立 HTML 图，横轴仅包含实际交易日。"""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    view = df.tail(120)
    dates = [day.isoformat() for day in view.index]
    fig = make_subplots(
        rows=4, cols=1, shared_xaxes=True, vertical_spacing=0.055,
        row_heights=[0.43, 0.15, 0.24, 0.18],
        subplot_titles=("收盘价与均线（元）", "成交量 / 前 5 日均量（倍）", "MACD（12, 26, 9）", "RSI（14）"),
    )

    def line(row: int, key: str, color: str, name: str = "") -> None:
        fig.add_trace(go.Scatter(
            x=dates, y=view[key], name=name or key, mode="lines",
            line=dict(color=color, width=2.2 if key == "close" else 1.7),
        ), row=row, col=1)

    line(1, "close", "#142e46", "收盘")
    line(1, "MA5", "#de8019")
    line(1, "MA20", "#2766ca")
    line(1, "MA60", "#8b50bb")
    fig.add_trace(go.Bar(x=dates, y=view["vol_x5"], name="成交量倍数", marker_color="#6396bc"), row=2, col=1)
    fig.add_hline(y=1, row=2, col=1, line_dash="dot", line_color="#64748b")

    colors = ["#de5454" if v >= 0 else "#169683" for v in view["hist"]]
    fig.add_trace(go.Bar(x=dates, y=view["hist"], name="DIF − DEA", marker_color=colors), row=3, col=1)
    line(3, "DIF", "#2766ca")
    line(3, "DEA", "#de8019")
    line(4, "RSI14", "#7945ba")
    for level in (30, 50, 70):
        fig.add_hline(y=level, row=4, col=1, line_dash="dot", line_color="#94a3b8")
    fig.update_yaxes(range=[0, 100], tickvals=[0, 30, 50, 70, 100], row=4, col=1)

    # 所有曲线共用底部的日期轴，悬停时可以对照同一天的四组指标。
    fig.update_traces(xaxis="x4")
    fig.update_xaxes(type="category", tickvals=dates[::max(1, len(dates) // 8)], showgrid=False)
    fig.update_yaxes(gridcolor="#e6edf3", zerolinecolor="#b3bfcc")
    for row, precision in enumerate((".4f", ".2f", ".4f", ".2f"), start=1):
        fig.update_yaxes(hoverformat=precision, row=row, col=1)
    fig.update_layout(
        title=f"{vt_symbol}　日线技术指标　{dates[0]} 至 {dates[-1]}",
        template="plotly_white", height=900, hovermode="x unified", hoversubplots="axis",
        font=dict(family="Microsoft YaHei, sans-serif", color="#233c52"),
        legend=dict(orientation="h", y=1.06, yanchor="bottom"),
        margin=dict(l=65, r=30, t=150, b=55),
    )
    output = Path("lab") / f"{vt_symbol}-{dates[-1]}.html"
    output.parent.mkdir(exist_ok=True)
    fig.write_html(output, config={"displaylogo": False, "responsive": True})
    return output.resolve()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol", nargs="?", default="600000.SSE", help="本地代码，默认 600000.SSE")
    parser.add_argument(
        "--end", type=date.fromisoformat, default=datetime.now(DB_TZ).date(),
        help="截止日期 YYYY-MM-DD，默认今天",
    )
    parser.add_argument("--html", action="store_true", help="在 lab 目录保存最近 120 根日线的交互图")
    args = parser.parse_args()
    vt_symbol = args.symbol.upper()
    try:
        df = load_daily(vt_symbol, args.end)
    except ValueError as exc:
        parser.error(str(exc))

    print(f"{vt_symbol}  本地日线截至 {df.index[-1]}，共 {len(df)} 根")
    print(df.tail().round(4).to_string(na_rep="--"))
    print("hist = DIF - DEA，vol_x5 = 当日成交量 / 前 5 日均量，-- 表示数据不足或基准为零。")
    last_two = df["hist"].tail(2)
    if last_two.count() == 2:
        previous, current = last_two
        if previous <= 0 < current:
            print("MACD 金叉，DIF 从下方上穿 DEA。")
        elif previous >= 0 > current:
            print("MACD 死叉，DIF 从上方下穿 DEA。")
        else:
            print("最近一根日线未发生 MACD 交叉。")
    if args.html:
        print(f"交互图已保存到 {save_chart(vt_symbol, df)}")


if __name__ == "__main__":
    main()
