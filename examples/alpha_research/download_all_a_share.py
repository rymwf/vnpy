"""
Download A-share daily bars from TuShare into the VeighNa database.

Run the same command again to fill gaps. Use --force to refresh a date range.
SQLite stores each batch together with the number of bars received per day.
For older data without counts, market coverage is estimated from nearby dates.
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from datetime import date, datetime, time, timedelta
from time import sleep

import pandas as pd

from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.database import DB_TZ, BaseDatabase, get_database
from vnpy.trader.object import BarData
from vnpy.trader.setting import SETTINGS
from vnpy.trader.utility import get_file_path


EXCHANGE_MAP: dict[str, Exchange] = {
    "SH": Exchange.SSE,
    "SZ": Exchange.SZSE,
    "BJ": Exchange.BSE,
}

FIELDS: str = "ts_code,trade_date,open,high,low,close,vol,amount"
# Use --start 19901219 to include the early years of A-share trading.
DEFAULT_START_DATE: str = "20261201"
DEFAULT_REQUEST_INTERVAL: float = 1.25
DEFAULT_BATCH_DAYS: int = 20
MAX_ROWS_PER_REQUEST: int = 6000
LEGACY_WINDOW: timedelta = timedelta(days=7)
LEGACY_COVERAGE: float = 0.99


def read_sqlite_counts(start: date, end: date) -> tuple[dict[date, int], dict[date, int]]:
    """Count actual daily bars without creating a database or changing it on a dry run."""
    path = get_file_path(SETTINGS["database.database"] or "database.db")
    if not path.is_file():
        return {}, {}

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"dbbardata", "dbbaroverview"} <= tables:
            return {}, {}

        # Drive the lookup from the symbols so SQLite can use the driver's
        # (symbol, exchange, interval, datetime) index even for a short date range.
        rows = connection.execute(
            """
            SELECT b.datetime, COUNT(*)
            FROM dbbaroverview AS o CROSS JOIN dbbardata AS b
            WHERE o.interval = 'd' AND o.exchange IN ('SSE', 'SZSE', 'BSE')
              AND b.symbol = o.symbol AND b.exchange = o.exchange AND b.interval = o.interval
              AND b.datetime BETWEEN ? AND ?
            GROUP BY b.datetime
            """,
            (f"{start} 00:00:00", f"{end} 00:00:00"),
        )
        counts = {date.fromisoformat(dt[:10]): count for dt, count in rows if dt.endswith(" 00:00:00")}
        expected: dict[date, int] = {}
        if "a_share_daily_counts" in tables:
            rows = connection.execute(
                "SELECT trade_date, bar_count FROM a_share_daily_counts WHERE trade_date BETWEEN ? AND ?",
                (start.isoformat(), end.isoformat()),
            )
            expected = {date.fromisoformat(day): count for day, count in rows}
        return counts, expected


def read_bar_counts(database: BaseDatabase, start: date, end: date) -> Counter[date]:
    """Use the public VeighNa interface for drivers without SQLite's coverage table."""
    counts: Counter[date] = Counter()
    for overview in database.get_bar_overview():
        exchange = overview.exchange
        if overview.interval != Interval.DAILY or exchange is None or exchange not in EXCHANGE_MAP.values():
            continue
        bars = database.load_bar_data(
            overview.symbol, exchange, Interval.DAILY,
            datetime.combine(start, time.min, DB_TZ), datetime.combine(end, time.min, DB_TZ),
        )
        counts.update(bar.datetime.date() for bar in bars)
    return counts


def get_downloaded_dates(start: date, end: date) -> set[date]:
    """Prefer committed counts. A missing day or a short batch must be fetched again."""
    first, last = start - LEGACY_WINDOW, end + LEGACY_WINDOW
    if SETTINGS["database.name"] == "sqlite":
        counts, expected = read_sqlite_counts(first, last)
    else:
        counts, expected = read_bar_counts(get_database(), first, last), {}

    downloaded: set[date] = set()
    for day, count in counts.items():
        if not start <= day <= end:
            continue
        if day in expected:
            if count >= expected[day]:
                downloaded.add(day)
            continue

        # Legacy imports have no source total. Compare against other days only:
        # a partial import in an otherwise empty database cannot validate itself.
        peak = max(
            counts.get(day + timedelta(days=i), 0)
            for i in range(-LEGACY_WINDOW.days, LEGACY_WINDOW.days + 1)
            if i
        )
        if peak > 1 and count >= peak * LEGACY_COVERAGE:
            downloaded.add(day)
    return downloaded


def parse_date(value: str) -> date:
    """Parse a date in TuShare's YYYYMMDD format."""
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"日期必须使用 YYYYMMDD 格式：{value}"
        ) from exc


def to_number(value: object) -> float:
    """Convert a nullable pandas value to a float."""
    if value is None or pd.isna(value):
        return 0.0
    return float(value)


def fetch_daily_data(pro: object, trade_date: str) -> pd.DataFrame:
    """Fetch all A-share daily bars for one trading day."""
    frames: list[pd.DataFrame] = []
    offset: int = 0

    while True:
        frame: pd.DataFrame = pro.daily(  # type: ignore[attr-defined]
            trade_date=trade_date,
            offset=offset,
            limit=MAX_ROWS_PER_REQUEST,
            fields=FIELDS,
        )

        if frame.empty:
            break

        frames.append(frame)

        if len(frame) < MAX_ROWS_PER_REQUEST:
            break

        offset += len(frame)

    if not frames:
        return pd.DataFrame(columns=FIELDS.split(","))

    result = pd.concat(frames, ignore_index=True)
    if not result["trade_date"].astype(str).eq(trade_date).all() or result["ts_code"].duplicated().any():
        raise ValueError(f"{trade_date} 返回日期不一致或股票代码重复，请重试")
    return result


def append_daily_bars(
    pending: dict[tuple[str, Exchange], list[BarData]], day: date, frame: pd.DataFrame
) -> None:
    """Group one market snapshot by symbol for the database driver."""
    bar_datetime = datetime.combine(day, time.min, DB_TZ)
    for row in frame.itertuples(index=False):
        symbol, market = row.ts_code.split(".", 1)
        exchange = EXCHANGE_MAP.get(market)
        if exchange is None:
            continue

        pending[(symbol, exchange)].append(
            BarData(
                gateway_name="TS",
                symbol=symbol,
                exchange=exchange,
                datetime=bar_datetime,
                interval=Interval.DAILY,
                open_price=to_number(row.open),
                high_price=to_number(row.high),
                low_price=to_number(row.low),
                close_price=to_number(row.close),
                volume=to_number(row.vol),
                turnover=to_number(row.amount),
            )
        )


def save_pending(
    database: BaseDatabase,
    pending: dict[tuple[str, Exchange], list[BarData]],
) -> None:
    """Commit SQLite bars, symbol overviews and received counts as one batch."""
    if not pending:
        return

    # The SQLite driver writes one symbol at a time and mutates each BarData.
    # Capture dates first, then wrap those writes in one outer transaction.
    db = getattr(database, "db", None) if SETTINGS["database.name"] == "sqlite" else None
    with db.atomic() if db is not None else nullcontext():
        counts: Counter[str] = Counter()
        for (symbol, exchange), bars in pending.items():
            bars.sort(key=lambda bar: bar.datetime)
            counts.update(bar.datetime.date().isoformat() for bar in bars)
            if not database.save_bar_data(bars):
                raise RuntimeError(f"{symbol}.{exchange.value} 日线写入失败")

        if db is not None:
            db.execute_sql(
                "CREATE TABLE IF NOT EXISTS a_share_daily_counts "
                "(trade_date TEXT PRIMARY KEY, bar_count INTEGER NOT NULL)"
            )
            db.connection().executemany(
                "INSERT OR REPLACE INTO a_share_daily_counts (trade_date, bar_count) VALUES (?, ?)",
                counts.items(),
            )

    pending.clear()


def create_parser() -> argparse.ArgumentParser:
    """Create the command-line parser."""
    parser = argparse.ArgumentParser(
        description="增量下载全市场 A 股日线。中断后重跑原命令即可补齐未入库的日期。",
        epilog=(
            "SQLite 按上次入库的每日条数检查缺失。无条数记录的旧数据，"
            f"按前后 {LEGACY_WINDOW.days} 天内其他日期最高条数的 {LEGACY_COVERAGE:.0%} 估算是否齐全。"
            "如需核实旧数据，请用 --force 重下指定日期。空结果不会标记完成。"
        ),
    )
    parser.add_argument(
        "--start",
        type=parse_date,
        help=f"开始日期，格式 YYYYMMDD，默认 {DEFAULT_START_DATE}",
    )
    parser.add_argument(
        "--end",
        type=parse_date,
        help="结束日期，格式 YYYYMMDD，默认今天",
    )
    parser.add_argument(
        "--newest-first",
        action="store_true",
        help="从结束日期向前下载，直到开始日期",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略已有行情，重新下载指定范围内的所有工作日",
    )
    parser.add_argument(
        "--request-interval",
        type=float,
        default=DEFAULT_REQUEST_INTERVAL,
        help="请求之间的间隔秒数，120积分账号建议保持默认值",
    )
    parser.add_argument(
        "--batch-days",
        type=int,
        default=DEFAULT_BATCH_DAYS,
        help="累计多少个交易日后写入数据库，默认 20",
    )
    parser.add_argument(
        "--max-days",
        type=int,
        default=None,
        help="只请求前 N 个待下载的工作日，用于测试",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只请求并统计数据，不写入数据库",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Download and save A-share daily bars."""
    parser = create_parser()
    args = parser.parse_args(argv)

    if args.request_interval < 0:
        parser.error("请求间隔不能小于 0")
    if args.batch_days < 1:
        parser.error("batch-days 必须大于 0")
    if args.max_days is not None and args.max_days < 1:
        parser.error("max-days 必须大于 0")

    start = args.start or parse_date(DEFAULT_START_DATE)
    end = args.end or date.today()
    if end < start:
        parser.error("结束日期必须晚于或等于开始日期")

    trade_dates = [day.date() for day in pd.bdate_range(start, end)]
    if not trade_dates:
        print("日期范围内没有工作日")
        return
    if not args.force:
        downloaded = get_downloaded_dates(start, end)
        total_days = len(trade_dates)
        trade_dates = [day for day in trade_dates if day not in downloaded]
        print(f"已跳过 {total_days - len(trade_dates)} 个已有行情的工作日，待下载 {len(trade_dates)} 天")
        if not trade_dates:
            return
    if args.newest_first:
        trade_dates.reverse()
    if args.max_days is not None:
        trade_dates = trade_dates[:args.max_days]

    token: str = SETTINGS["datafeed.password"]
    if not token:
        raise RuntimeError(
            "未找到 TuShare Token，请先配置 datafeed.password"
        )

    import tushare as ts

    pro = ts.pro_api(token)
    database = None if args.dry_run else get_database()

    pending: dict[tuple[str, Exchange], list[BarData]] = defaultdict(list)
    total_rows: int = 0

    for index, current_date in enumerate(trade_dates, start=1):
        trade_date: str = current_date.strftime("%Y%m%d")
        frame: pd.DataFrame = fetch_daily_data(pro, trade_date)
        total_rows += len(frame)

        if database is not None:
            append_daily_bars(pending, current_date, frame)
            if index % args.batch_days == 0 or index == len(trade_dates):
                save_pending(database, pending)

        print(
            f"[{index}/{len(trade_dates)}] {trade_date} "
            f"获取 {len(frame)} 条，累计 {total_rows} 条"
        )

        if index < len(trade_dates) and args.request_interval:
            sleep(args.request_interval)

    mode: str = "统计完成，未写入数据库" if args.dry_run else "全部写入数据库"
    print(f"{mode}，共处理 {total_rows} 条日线")


if __name__ == "__main__":
    main()
