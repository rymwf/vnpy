"""用本地 A 股日线筛选 3～5 日持股的观察名单和独立买入确认信号。"""

import argparse
import csv
import math
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

import numpy as np
import talib

from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.database import BarOverview, get_database


# 供练习的示例参数，可通过命令行调整资金、单笔额度和风险预算。
CAPITAL = 50_000.0
POSITION_LIMIT = 7_500.0
RISK_LIMIT = 250.0
STOP_PERCENT = 3.0
MIN_AVERAGE_TURNOVER = 100_000_000.0
MAX_SHARE_PRICE = POSITION_LIMIT / 100
COMMISSION_RATE = 0.00025
MIN_COMMISSION = 5.0
TRANSFER_RATE = 0.00001
STAMP_TAX_RATE = 0.0005
SLIPPAGE_RATE = 0.0005
MAIN_BOARD_PREFIXES = {
    Exchange.SSE: ("600", "601", "603", "605"),
    Exchange.SZSE: ("000", "001", "002", "003"),
}
CSV_FIELDS = (
    "rank", "code", "date", "close", "MA5", "MA20", "MA60",
    "MA20_5d_change_pct", "gap_to_MA20_pct", "RSI14", "volume_vs_prior_5",
    "average_turnover_20d_CNY", "shares_under_example_risk_and_limit",
    "planned_loss_at_3pct_plus_estimated_cost_CNY",
    "confirmed_at_latest_close_only",
)


@dataclass(frozen=True)
class ScreenResult:
    """One daily observation and whether it passes the stated sample rules."""

    row: dict[str, object]
    passes_base: bool
    passes_trend: bool
    passes_distance: bool
    passes_rsi: bool
    passes_volume: bool
    has_confirmed_entry: bool


def _position_size(price: float, capital: float, position_limit: float, risk_limit: float) -> tuple[int, float]:
    """Solve for a board-lot position whose estimated loss plus round-trip costs fit the risk limit."""
    if not math.isfinite(price) or price <= 0:
        return 0, 0.0

    def fee(amount: float, selling: bool) -> float:
        commission = max(MIN_COMMISSION, amount * COMMISSION_RATE)
        transfer_fee = amount * TRANSFER_RATE
        slippage = amount * SLIPPAGE_RATE
        stamp_duty = amount * STAMP_TAX_RATE if selling else 0.0
        return commission + transfer_fee + slippage + stamp_duty

    position_budget = min(position_limit, capital)
    max_lots = int(position_budget // (price * 100))
    for lots in range(max_lots, 0, -1):
        shares = lots * 100
        buy_amount = shares * price
        if buy_amount + fee(buy_amount, selling=False) > capital:
            continue

        exit_amount = shares * price * (1 - STOP_PERCENT / 100)
        loss = buy_amount - exit_amount
        loss += fee(buy_amount, selling=False) + fee(exit_amount, selling=True)
        if loss <= risk_limit:
            return shares, loss

    return 0, 0.0


def _screen_bars(
    symbol: str,
    exchange: Exchange,
    bars: list,
    as_of: date,
    capital: float,
    position_limit: float,
    risk_limit: float,
) -> ScreenResult | None:
    """Score one symbol through an as-of date, without including later bars."""
    if len(bars) < 250 or bars[-1].datetime.date() > as_of:
        return None

    open_prices = np.asarray([bar.open_price for bar in bars], dtype=np.float64)
    close = np.asarray([bar.close_price for bar in bars], dtype=np.float64)
    volume = np.asarray([bar.volume for bar in bars], dtype=np.float64)
    turnover = np.asarray([bar.turnover for bar in bars], dtype=np.float64)
    ma5 = talib.SMA(close, timeperiod=5)
    ma20 = talib.SMA(close, timeperiod=20)
    ma60 = talib.SMA(close, timeperiod=60)
    rsi = talib.RSI(close, timeperiod=14)
    average_amount = talib.SMA(turnover, timeperiod=20) * 1_000
    index = len(close) - 1
    prior = index - 1
    denominator = float(np.mean(volume[index - 5:index]))
    volume_ratio = float(volume[index] / denominator) if denominator > 0 else math.inf
    previous_volume_baseline = float(np.mean(volume[prior - 5:prior]))
    previous_pullback = (
        close[prior] < close[prior - 1]
        and previous_volume_baseline > 0
        and volume[prior] < previous_volume_baseline
        and abs(close[prior] / ma20[prior] - 1) <= 0.03
        and 40 <= rsi[prior] <= 60
    )
    entry_confirmation = (
        previous_pullback
        and close[prior] <= ma5[prior]
        and close[index] > ma5[index]
        and denominator > 0
        and volume[index] > denominator
    )

    close_price = float(close[index])
    current_ma20 = float(ma20[index])
    current_ma60 = float(ma60[index])
    current_rsi = float(rsi[index])
    mean_turnover = float(average_amount[index])
    ma20_slope = float(current_ma20 / ma20[index - 5] - 1)
    gap = float(close_price / current_ma20 - 1)
    passes_base = (
        mean_turnover >= MIN_AVERAGE_TURNOVER
        and close_price <= min(MAX_SHARE_PRICE, position_limit / 100, capital / 100)
    )
    passes_trend = (
        current_ma20 > current_ma60
        and current_ma20 > ma20[index - 5]
        and close_price > current_ma60
    )
    passes_distance = -0.03 <= gap <= 0.05
    passes_rsi = 40 <= current_rsi <= 65
    passes_volume = 0 < volume_ratio <= 1.5
    shares, planned_loss = _position_size(close_price, capital, position_limit, risk_limit)
    latest_date = bars[index].datetime.date().isoformat()
    row: dict[str, object] = {
        "rank": 0,
        "code": f"{symbol}.{exchange.value}",
        "date": latest_date,
        "close": round(close_price, 3),
        "MA5": round(float(ma5[index]), 3),
        "MA20": round(current_ma20, 3),
        "MA60": round(current_ma60, 3),
        "MA20_5d_change_pct": round(ma20_slope * 100, 2),
        "gap_to_MA20_pct": round(gap * 100, 2),
        "RSI14": round(current_rsi, 1),
        "volume_vs_prior_5": round(volume_ratio, 2) if math.isfinite(volume_ratio) else "",
        "average_turnover_20d_CNY": round(mean_turnover),
        "shares_under_example_risk_and_limit": shares,
        "planned_loss_at_3pct_plus_estimated_cost_CNY": round(planned_loss, 2),
        "confirmed_at_latest_close_only": entry_confirmation,
    }
    return ScreenResult(
        row=row,
        passes_base=passes_base,
        passes_trend=passes_base and passes_trend,
        passes_distance=passes_base and passes_trend and passes_distance,
        passes_rsi=passes_base and passes_trend and passes_distance and passes_rsi,
        passes_volume=passes_base and passes_trend and passes_distance and passes_rsi and passes_volume,
        has_confirmed_entry=(
            passes_base and passes_trend and passes_distance and passes_rsi
            and passes_volume and entry_confirmation
        ),
    )


def _main_board_overviews(overviews: list[BarOverview]) -> list[BarOverview]:
    return [
        overview for overview in overviews
        if overview.interval is Interval.DAILY
        and overview.exchange in MAIN_BOARD_PREFIXES
        and any(overview.symbol.startswith(prefix) for prefix in MAIN_BOARD_PREFIXES[overview.exchange])
        and overview.end is not None
    ]


def screen(
    as_of: date | None,
    capital: float,
    position_limit: float,
    risk_limit: float,
) -> tuple[date, list[ScreenResult], dict[str, int], int]:
    """Scan main-board candidates through the latest local session or an earlier date."""
    database = get_database()
    overviews = _main_board_overviews(database.get_bar_overview())
    if not overviews:
        raise RuntimeError("数据库中没有沪深主板日线，请先导入日线数据。")

    latest_local_date = max(overview.end.date() for overview in overviews if overview.end is not None)
    target_date = as_of or latest_local_date
    if target_date > latest_local_date:
        raise ValueError(
            f"请求日期 {target_date} 晚于本地最新日线 {latest_local_date}。"
            "请更新数据后重试，或指定已有交易日。"
        )

    stage_counts = {
        "overview_codes": len(overviews),
        "enough_history": 0,
        "base": 0,
        "trend": 0,
        "near_ma20": 0,
        "rsi": 0,
        "volume": 0,
    }
    results: list[ScreenResult] = []
    symbols_with_session = 0
    # Exclude listings that have ended before the requested date. The daily bar
    # check below also excludes halted or missing rows on the final session.
    overviews = [overview for overview in overviews if overview.end.date() >= target_date]
    stage_counts["overview_codes"] = len(overviews)
    data_start = datetime(max(1990, target_date.year - 2), 1, 1)
    data_end = datetime.combine(target_date, time.max)

    for overview in overviews:
        bars = database.load_bar_data(
            overview.symbol,
            overview.exchange,
            Interval.DAILY,
            data_start,
            data_end,
        )
        screened = _screen_bars(
            overview.symbol,
            overview.exchange,
            bars,
            target_date,
            capital,
            position_limit,
            risk_limit,
        )
        if screened is None:
            continue
        if screened.row["date"] != target_date.isoformat():
            continue
        symbols_with_session += 1

        stage_counts["enough_history"] += 1
        if not screened.passes_base:
            continue
        stage_counts["base"] += 1
        if not screened.passes_trend:
            continue
        stage_counts["trend"] += 1
        if not screened.passes_distance:
            continue
        stage_counts["near_ma20"] += 1
        if not screened.passes_rsi:
            continue
        stage_counts["rsi"] += 1
        if not screened.passes_volume:
            continue
        stage_counts["volume"] += 1
        results.append(screened)

    if not symbols_with_session:
        raise ValueError(
            f"在 {target_date} 没有沪深主板日线。这天可能不是交易日，"
            "也可能早于数据库中的历史数据。"
        )

    # Rank nearest to the 20-day average first, then by five-day MA20 slope and turnover.
    results.sort(
        key=lambda result: (
            abs(float(result.row["gap_to_MA20_pct"])),
            -float(result.row["MA20_5d_change_pct"]),
            -float(result.row["average_turnover_20d_CNY"]),
        )
    )
    for rank, result in enumerate(results, start=1):
        result.row["rank"] = rank

    confirmed = sum(result.has_confirmed_entry for result in results)
    return target_date, results, stage_counts, confirmed


def _write_csv(results: list[ScreenResult], output_path: Path) -> None:
    """Write all candidates for spreadsheet review."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8-sig") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(result.row for result in results)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        help="筛选截止日期 YYYY-MM-DD，默认使用本地最近一个交易日。",
    )
    parser.add_argument("--capital", type=float, default=CAPITAL, help="本金，默认 50000 元。")
    parser.add_argument("--position-limit", type=float, default=POSITION_LIMIT,
                        help="单只股票买入金额上限，默认 7500 元。")
    parser.add_argument("--risk-limit", type=float, default=RISK_LIMIT,
                        help="3%%计划止损加估算费用的单笔风险上限，默认 250 元。")
    parser.add_argument("--show", type=int, default=20, help="终端显示候选数量，默认 20。")
    parser.add_argument("--no-csv", action="store_true", help="只显示结果，不在 lab 目录保存 CSV。")
    args = parser.parse_args()
    if (not math.isfinite(args.capital) or not math.isfinite(args.position_limit)
            or not math.isfinite(args.risk_limit) or args.capital <= 0
            or args.position_limit <= 0 or args.risk_limit <= 0 or args.show < 0):
        parser.error("资金、单股上限和单笔风险必须大于零，--show 不能为负数。")

    try:
        target, results, stages, confirmed = screen(
            args.date, args.capital, args.position_limit, args.risk_limit,
        )
    except ValueError as exc:
        parser.error(str(exc))
    except RuntimeError as exc:
        parser.error(str(exc))

    print(f"本地日线筛选日期：{target}。这是一份历史观察名单，不是实时信号或买入建议。")
    print(f"沪深主板范围：{stages['overview_codes']} 个代码，满足至少 250 根日线：{stages['enough_history']} 个。")
    print(
        "依次筛选成交额和一手预算、均线趋势、均线位置、RSI、成交量后："
        f"{stages['base']} → {stages['trend']} → {stages['near_ma20']} "
        f"→ {stages['rsi']} → {stages['volume']} 个。"
    )
    print(f"同时符合前一日缩量回调和当日站回 MA5 并放量的收盘确认：{confirmed} 个。")
    print("提示：确认使用最后一根本地日线，必须等新交易日数据更新后重新筛选。")
    print("代码范围没有读取公司名称或历史 ST 状态；下单前请核对公司资料、停复牌、公告和券商实时行情。")

    columns = (
        ("rank", "序号"), ("code", "代码"), ("close", "收盘"), ("MA20", "MA20"),
        ("gap_to_MA20_pct", "距MA20%"), ("RSI14", "RSI14"),
        ("volume_vs_prior_5", "量/前5日"), ("shares_under_example_risk_and_limit", "可买股数"),
        ("planned_loss_at_3pct_plus_estimated_cost_CNY", "3%计划亏损(元)"),
        ("confirmed_at_latest_close_only", "收盘确认"),
    )
    if results:
        display = results[:args.show]
        header = "  ".join(label for _, label in columns)
        print(header)
        for result in display:
            row = result.row
            cells = []
            for key, _ in columns:
                value = row[key]
                if key == "confirmed_at_latest_close_only":
                    value = "是" if value else ""
                elif key == "planned_loss_at_3pct_plus_estimated_cost_CNY":
                    value = f"{value:.2f}"
                cells.append(str(value))
            print("  ".join(cells))
    else:
        print("当前没有符合全部筛选条件的股票。")

    if not args.no_csv:
        output = Path("lab") / f"short_hold_watchlist_{target.isoformat()}.csv"
        _write_csv(results, output)
        print(f"全部候选 ({len(results)} 个) 已保存到 {output.resolve()}")


if __name__ == "__main__":
    main()
