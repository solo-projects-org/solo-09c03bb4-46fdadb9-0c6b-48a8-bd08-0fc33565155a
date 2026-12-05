"""SQLite 存储层: 建表、连接管理、增量重算。

设计要点
--------
* ``orders`` / ``order_entries`` 只保存住宿单事实, 不按天展开。
* ``passenger_trips`` 保存按旅客重算出的连续旅程(可查、可核对)。
* ``passenger_monthly_stats`` 是预聚合的供数结果, 月报只读它,
  绝不回读住宿单逐日重算。
* 所有写操作在单个事务里完成: 住宿单落库与统计结果同生共死,
  任一步失败整体回滚, 旧结果保持可查。
"""
from __future__ import annotations

import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Iterator

from .logic import (
    Interval,
    Segment,
    build_trips,
    find_conflict_intervals,
    iter_month_buckets,
    merge_intervals,
    subtract_intervals,
)

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS orders (
    order_no      TEXT PRIMARY KEY,
    status        TEXT NOT NULL CHECK (status IN ('active', 'withdrawn')),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS order_entries (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no       TEXT NOT NULL REFERENCES orders(order_no) ON DELETE CASCADE,
    passenger_code TEXT NOT NULL,
    city           TEXT NOT NULL,
    check_in       TEXT NOT NULL,   -- 入住日(含)
    check_out      TEXT NOT NULL,   -- 离店日(不含), 即半开区间右端
    CHECK (check_out > check_in)
);

CREATE INDEX IF NOT EXISTS idx_entries_passenger
    ON order_entries(passenger_code);
CREATE INDEX IF NOT EXISTS idx_entries_order
    ON order_entries(order_no);

CREATE TABLE IF NOT EXISTS passenger_trips (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    passenger_code TEXT NOT NULL,
    trip_seq       INTEGER NOT NULL,
    trip_type      TEXT NOT NULL CHECK (trip_type IN ('single', 'multi')),
    start_date     TEXT NOT NULL,
    end_date       TEXT NOT NULL,
    cities         TEXT NOT NULL,
    UNIQUE (passenger_code, trip_seq)
);
CREATE INDEX IF NOT EXISTS idx_trips_passenger
    ON passenger_trips(passenger_code);

CREATE TABLE IF NOT EXISTS passenger_monthly_stats (
    passenger_code TEXT NOT NULL,
    city           TEXT NOT NULL,
    year           INTEGER NOT NULL,
    month          INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    trip_type      TEXT NOT NULL CHECK (trip_type IN ('single', 'multi')),
    nights         INTEGER NOT NULL CHECK (nights >= 0),
    PRIMARY KEY (passenger_code, city, year, month, trip_type)
);
CREATE INDEX IF NOT EXISTS idx_stats_city_month
    ON passenger_monthly_stats(city, year, month);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    # check_same_thread=False: 配合 BEGIN IMMEDIATE + busy_timeout,
    # 允许 uvicorn 线程池共享同一连接(本服务写入均为短事务)。
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


# 进程内写锁: 单连接 + 手工事务必须串行写入, 避免多线程交错 BEGIN/COMMIT。
# WAL 模式下读操作不持有此锁, 重算期间月报查询照常进行。
_write_lock = threading.RLock()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式立即事务: 写锁在事务开始时获取, 避免写-写死锁。

    with 块内任何异常都会回滚, 保证"住宿单与供数一同生效, 失败照旧"。
    进程内通过 _write_lock 串行化; SQLite 层 BEGIN IMMEDIATE + busy_timeout
    再负责跨进程(如多容器挂载同一卷)的锁等待。
    """
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# --------------------------------------------------------------------------- #
# 读取活跃住宿单
# --------------------------------------------------------------------------- #
def _load_active_intervals(
    conn: sqlite3.Connection, passenger_code: str
) -> dict[str, list[Interval]]:
    rows = conn.execute(
        """
        SELECT e.city, e.check_in, e.check_out
        FROM order_entries AS e
        JOIN orders AS o ON o.order_no = e.order_no
        WHERE e.passenger_code = ? AND o.status = 'active'
        """,
        (passenger_code,),
    ).fetchall()
    by_city: dict[str, list[Interval]] = defaultdict(list)
    for row in rows:
        by_city[row["city"]].append(
            Interval(
                date.fromisoformat(row["check_in"]),
                date.fromisoformat(row["check_out"]),
            )
        )
    return {city: merge_intervals(ivs) for city, ivs in by_city.items()}


# --------------------------------------------------------------------------- #
# 旅客级全量重算(增量范围仅限受影响旅客)
# --------------------------------------------------------------------------- #
def recompute_passenger(conn: sqlite3.Connection, passenger_code: str) -> None:
    """删除并重建某旅客的全部旅程与月度统计。

    只处理传入旅客, 不触碰其他旅客; 长住区间全程按区间运算, 不逐日展开。
    """
    city_intervals = _load_active_intervals(conn, passenger_code)

    # 1. 多城冲突夜: 同夜被两个城市申报, 该夜全部不计。
    conflicts = find_conflict_intervals(city_intervals)

    # 2. 各城合并区间扣除冲突夜, 得到有效分段。
    valid_segments: list[Segment] = []
    for city, intervals in sorted(city_intervals.items()):
        for iv in subtract_intervals(intervals, conflicts):
            valid_segments.append(Segment(city, iv.start, iv.end))

    # 3. 相邻分段拼接成连续旅程, 缺报/冲突空档断开。
    trips = build_trips(valid_segments)

    # 4. 旧结果整体清除后重建。
    conn.execute(
        "DELETE FROM passenger_trips WHERE passenger_code = ?",
        (passenger_code,),
    )
    conn.execute(
        "DELETE FROM passenger_monthly_stats WHERE passenger_code = ?",
        (passenger_code,),
    )

    for seq, trip in enumerate(trips, start=1):
        conn.execute(
            """
            INSERT INTO passenger_trips
                (passenger_code, trip_seq, trip_type, start_date, end_date, cities)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                passenger_code,
                seq,
                trip.trip_type,
                trip.start_date.isoformat(),
                trip.end_date.isoformat(),
                ",".join(trip.cities),
            ),
        )
        for seg in trip.segments:
            for year, month, nights in iter_month_buckets(seg.start, seg.end):
                # 同一旅程跨月时同一(城市,月,类型)可能多次出现, 用 upsert 累加。
                conn.execute(
                    """
                    INSERT INTO passenger_monthly_stats
                        (passenger_code, city, year, month, trip_type, nights)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (passenger_code, city, year, month, trip_type)
                    DO UPDATE SET nights = nights + excluded.nights
                    """,
                    (
                        passenger_code,
                        seg.city,
                        year,
                        month,
                        trip.trip_type,
                        nights,
                    ),
                )


def affected_passengers_of_order(
    conn: sqlite3.Connection, order_no: str
) -> list[str]:
    """订单新旧条目涉及的全部旅客(去重), 用于确定增量重算范围。"""
    rows = conn.execute(
        "SELECT DISTINCT passenger_code FROM order_entries WHERE order_no = ?",
        (order_no,),
    ).fetchall()
    return [r["passenger_code"] for r in rows]
